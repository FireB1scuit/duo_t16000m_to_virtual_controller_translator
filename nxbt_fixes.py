"""
Linux-only: NXBT 0.1.4 with the bugs that made the Switch link unreliable
fixed. Use FixedNxbt in place of nxbt.Nxbt; NXBT itself stays unmodified, so
reinstalling the venv doesn't lose anything.

What goes wrong in NXBT, and what is done about it here:

- Any error while setting up a controller silently ends NXBT's command
  process. The next access fails with "[Errno 2] No such file or directory"
  (that process's socket is gone) and every later one with "No adapters
  available" (the adapter is never released). Here the setup runs in the
  controller's own process, where an error is just a "crashed" state to
  retry from, and a failed create always releases the adapter.
- Removed controllers kept running: they inherit a SIGTERM handler that
  raises instead of exiting. The leftovers kept using the D-Bus connection
  shared with the command process (which can trigger the error above) and
  could unpair the Switch. Here each controller has its own connection, and
  is really gone before the next one starts.
- Reconnecting to a list of Switches kept trying the rest of the list after
  one had answered, leaving that one without a reply for several seconds.
- After pairing again mid-session, NXBT remembered this machine's own
  address as the Switch's, so later reconnects could not work.
- A Switch that dropped the link twice while connecting was unpaired. That
  only makes sense when pairing.
- The machine stopped being discoverable after 3 minutes of pairing mode.

And what got in the way of two controllers at once (two-player mode). A
Switch tells controllers apart by Bluetooth address, so on the same Switch
they take a Bluetooth adapter each; with one adapter, the second controller
has to go to some other device, like a controller adapter in the Switch's dock:

- Reconnecting went out over whichever adapter the kernel picked, not the
  controller's own.
- While one controller waited for its Switch, the other could not even start.
- The controllers' Bluetooth service record belonged to whichever controller
  was started first, and disappeared along with it. Here it belongs to the
  command process, which outlives them all.
- Which adapter came first could change between boots. Pairings are per
  adapter, so that would have swapped or lost them.
- On a shared adapter, any device that called got whichever controller was
  listening, and pairing one could unpair the other's Switch. Here each
  controller is told which devices are the other's, and leaves them alone.

And one BlueZ default: a Switch pairs anew each time it is on the Change
Grip/Order screen, and BlueZ refuses that from a device it still has an
older pairing with. While NXBT runs, bluetoothd gets a config that asks the
pairing agent (switch_bridge.start_pairing_agent) instead.
"""

import errno
import fcntl
import multiprocessing
import os
import queue
import re
import signal
import socket
import sys
import threading
import time
import traceback
import types
from pathlib import Path

import dbus
import nxbt.controller.server as nxbt_server
import nxbt.nxbt as core
from nxbt.bluez import (
    ADAPTER_INTERFACE, BLUEZ_OBJECT_PATH, DEVICE_INTERFACE, PROFILEMANAGER_INTERFACE, SERVICE_NAME, _run_command,
)
from nxbt.controller.controller import Controller

CREATE_TIMEOUT_SECONDS = 40  # longer than D-Bus's own 25 s call timeout

# All under /run: gone after a reboot, and nothing in /etc is touched.
SERVICE_PATH = Path("/lib/systemd/system/bluetooth.service")
OVERRIDE_PATH = Path("/run/systemd/system/bluetooth.service.d/nxbt.conf")
SYSTEM_CONFIG_PATH = Path("/etc/bluetooth/main.conf")
CONFIG_PATH = Path("/run/nxbt-bluetooth-main.conf")


def bluetoothd_config(system_config):
    """The system's bluetoothd config, but with re-pairing left to the agent."""
    setting = "JustWorksRepairing = confirm"
    kept = re.sub(r"(?m)^[ \t]*JustWorksRepairing[ \t]*=.*\n?", "", system_config)
    config, found = re.subn(r"(?m)^\[General\][ \t]*$", f"[General]\n{setting}", kept, count=1)
    return config if found else f"[General]\n{setting}\n{kept}"


def toggle_clean_bluez(enable):
    """Replaces NXBT's function of the same name: also passes the config
    above, and restarts Bluetooth when the override is there but outdated."""
    if enable:
        exec_start = next(line for line in SERVICE_PATH.read_text().splitlines() if line.startswith("ExecStart="))
        wanted = {
            CONFIG_PATH: bluetoothd_config(SYSTEM_CONFIG_PATH.read_text() if SYSTEM_CONFIG_PATH.exists() else ""),
            OVERRIDE_PATH: f"[Service]\nExecStart=\n{exec_start} --compat --noplugin=* --configfile={CONFIG_PATH}\n",
        }
        if all(path.is_file() and path.read_text() == text for path, text in wanted.items()):
            return
        for path, text in wanted.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    else:
        if not OVERRIDE_PATH.exists():
            return
        OVERRIDE_PATH.unlink()
        CONFIG_PATH.unlink(missing_ok=True)
    _run_command(["systemctl", "daemon-reload"])
    _run_command(["systemctl", "restart", "bluetooth"])
    time.sleep(0.5)  # let bluetoothd get going


core.toggle_clean_bluez = toggle_clean_bluez


def _bluez_objects(bus):
    root = dbus.Interface(bus.get_object(SERVICE_NAME, "/"), "org.freedesktop.DBus.ObjectManager")
    return root.GetManagedObjects().items()


# Adapters are given by D-Bus path ("/org/bluez/hci0") everywhere below. Each
# has pairings of its own: a Switch paired with two of them is two devices.
def _known_devices(bus, adapter):
    """(D-Bus path, properties) of everything on an adapter calling itself a Switch."""
    return [
        (path, ifaces[DEVICE_INTERFACE]) for path, ifaces in _bluez_objects(bus)
        if str(ifaces.get(DEVICE_INTERFACE, {}).get("Alias")).upper() == "NINTENDO SWITCH"
        and str(ifaces[DEVICE_INTERFACE]["Adapter"]) == adapter
    ]


def _is_usb(adapter):
    return "/usb" in os.path.realpath("/sys/class/bluetooth/" + adapter.rsplit("/", 1)[-1])


def _set_blocked(bus, path, blocked):
    properties = dbus.Interface(bus.get_object(SERVICE_NAME, path), "org.freedesktop.DBus.Properties")
    properties.Set(DEVICE_INTERFACE, "Blocked", dbus.Boolean(blocked))


def power_off(adapter):
    """Turns an adapter off until the next controller on it is created. An
    idle one can still look like a controller to a Switch that is pairing."""
    bus = dbus.SystemBus(private=True)
    try:
        properties = dbus.Interface(bus.get_object(SERVICE_NAME, adapter), "org.freedesktop.DBus.Properties")
        properties.Set(ADAPTER_INTERFACE, "Powered", dbus.Boolean(False))
    finally:
        bus.close()


def forget_switch(address, adapter):
    """Deletes the pairing with a Switch; it has to pair again to come back."""
    bus = dbus.SystemBus(private=True)
    try:
        for path, device in _known_devices(bus, adapter):
            if str(device["Address"]).upper() == address:
                if device.get("Blocked"):
                    _set_blocked(bus, path, False)  # or it could never pair again
                dbus.Interface(bus.get_object(SERVICE_NAME, adapter), ADAPTER_INTERFACE).RemoveDevice(path)
    finally:
        bus.close()


def refuse_switches(addresses, adapter, among):
    """Has BlueZ turn away these known Switches and let in the rest of those
    in among; any other devices stay as they are. Other devices can pose as a Switch (controller adapters do) and call
    so eagerly that the real one never gets a turn. Pairings are kept."""
    bus = dbus.SystemBus(private=True)
    try:
        for path, device in _known_devices(bus, adapter):
            address = str(device["Address"]).upper()
            refuse = address in addresses
            if address in among and bool(device.get("Blocked")) != refuse:
                _set_blocked(bus, path, refuse)
    finally:
        bus.close()


def switch_is_connected(adapter, addresses):
    """Whether one of these paired Switches has a Bluetooth connection to this
    adapter, even if it isn't accepting input yet (still connecting)."""
    bus = dbus.SystemBus(private=True)
    try:
        return any(
            device.get("Connected") and device.get("Paired") and str(device["Address"]).upper() in addresses
            for _path, device in _known_devices(bus, adapter)
        )
    finally:
        bus.close()


class _ControllerSocket(socket.socket):
    """What NXBT's connect() listens with, see _run_controller()."""
    refused = ()

    def bind(self, address):
        while True:
            try:
                return super().bind(address)
            except OSError as exc:
                # Another controller on this adapter is listening: wait for
                # our turn. (NXBT would listen on all adapters instead, but
                # then every call still goes to the other one.)
                if exc.errno != errno.EADDRINUSE:
                    raise
            time.sleep(0.25)

    def accept(self):
        while True:
            connection, address = super().accept()
            if address[0].upper() not in self.refused:
                return connection, address
            connection.close()


class FixedControllerServer(nxbt_server.ControllerServer):
    _peer = None
    _pairing = True

    def __init__(self, refused=(), **kwargs):
        super().__init__(**kwargs)
        # The watchdog below may only judge (and unpair) devices that are
        # this controller's: on its own adapter, and not another player's.
        find_connected, own = self.bt.find_connected_devices, self.bt.device_path + "/"
        others = tuple("dev_" + address.replace(":", "_") for address in refused)
        self.bt.find_connected_devices = lambda **options: [
            path for path in find_connected(**options) if path.startswith(own) and not path.endswith(others)
        ]

    def run(self, reconnect_address=None):
        self._pairing = not reconnect_address
        return super().run(reconnect_address)

    def connect(self):
        self.bt.set_discoverable_timeout(0)  # no limit
        itr, ctrl = super().connect()
        self._peer = itr.getpeername()[0]
        return itr, ctrl

    def reconnect(self, reconnect_address):
        if isinstance(reconnect_address, str):
            if self._peer and reconnect_address.upper() == self.bt.address:
                reconnect_address = self._peer
            return self._call(reconnect_address)
        for address in reconnect_address:
            try:
                return self._call(address)
            except OSError:
                # A Switch that is calling us (Change Grip/Order screen) can't
                # get through until connect() listens: don't keep it waiting.
                if switch_is_connected(self.bt.device_path, reconnect_address):
                    break
        raise OSError("None of the known Switches answered", reconnect_address)

    def _call(self, address):
        """NXBT's reconnect(), but from this controller's own adapter."""
        self.state["state"] = "reconnecting"
        sockets = []
        try:
            for port in (17, 19):  # HID control, HID interrupt
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
                sockets.append(sock)
                sock.bind((self.bt.address, 0))
                sock.connect((address, port))
            ctrl, itr = sockets
            fcntl.fcntl(itr, fcntl.F_SETFL, os.O_NONBLOCK)
            # An empty input report prompts the Switch to reply.
            self.protocol.process_commands(None)
            itr.sendall(self.protocol.get_report())
        except OSError:
            for sock in sockets:
                sock.close()
            raise
        return itr, ctrl

    def connection_reset_watchdog(self):
        if self._pairing:
            super().connection_reset_watchdog()

    def _on_exit(self):
        pass  # NXBT calls a method here that doesn't exist


def _run_controller(state, reconnect_address, kwargs):
    # Undo the command process's handler, so terminate() really ends this.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    # This process is only this controller's, so NXBT can be patched for it alone.
    _ControllerSocket.refused = tuple(kwargs["refused"])
    nxbt_server.socket = types.SimpleNamespace(**{**vars(socket), "socket": _ControllerSocket})
    try:
        server = FixedControllerServer(state=state, **kwargs)
    except Exception:
        # "errors" first: whoever sees "crashed" reads it right away.
        state["errors"] = traceback.format_exc()
        state["state"] = "crashed"
        return
    server.run(reconnect_address)


class FixedControllerManager(core._ControllerManager):
    def create_controller(self, index, controller_type, adapter_path,
                          colour_body=None, colour_buttons=None, reconnect_address=None, refused=()):
        controller_queue = multiprocessing.Queue()
        state = self.controller_resources.dict()
        state.update({
            "state": "initializing",
            "finished_macros": [],
            "errors": False,
            "direct_input": core.json.loads(core.json.dumps(core.DIRECT_INPUT_PACKET)),
            "colour_body": colour_body,
            "colour_buttons": colour_buttons,
            "type": str(controller_type),
            "adapter_path": adapter_path,
            "last_connection": None,
        })
        self._controller_queues[index] = controller_queue
        self.state[index] = state
        process = multiprocessing.Process(target=_run_controller, daemon=True, args=(state, reconnect_address, {
            "controller_type": controller_type,
            "adapter_path": adapter_path,
            # Its own lock: NXBT holds it for as long as the controller waits
            # for its Switch, so sharing one would keep the other player's
            # from starting - forever, if this one is ended meanwhile.
            # FixedNxbt.create_controller sees to it that they don't set up
            # at the same time, which is what the lock is for.
            "lock": multiprocessing.Lock(),
            "task_queue": controller_queue,
            "colour_body": colour_body,
            "colour_buttons": colour_buttons,
            "refused": refused,
        }))
        self._children[index] = process
        process.start()

    def remove_controller(self, index):
        process = self._children.pop(index, None)
        if process is not None:
            process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)
        self._controller_queues.pop(index, None)
        self.state.pop(index, None)


def _register_service_record():
    """Registers the record that makes this machine a controller (the one
    NXBT's controllers would register) on all adapters. It lasts as long as
    the returned connection is open."""
    bus = dbus.SystemBus(private=True)
    manager = dbus.Interface(bus.get_object(SERVICE_NAME, BLUEZ_OBJECT_PATH), PROFILEMANAGER_INTERFACE)
    manager.RegisterProfile(Controller.SDP_RECORD_PATH, Controller.SDP_UUID, {
        "ServiceRecord": (Path(core.__file__).parent / "controller" / "sdp" / "switch-controller.xml").read_text(),
        "Role": "server",
        "RequireAuthentication": False,
        "RequireAuthorization": False,
        "AutoConnect": True,
    })
    return bus


class FixedNxbt(core.Nxbt):
    _setup_lock = threading.Lock()

    def is_alive(self):
        """False once NXBT's command process is gone; only a restart of the
        whole program brings it back."""
        return self.controllers.is_alive()

    def get_available_adapters(self):
        """All adapters, always in the same order: built-in ones first, then
        by address. (The numbers in hci0, hci1 can change between boots.)"""
        bus = dbus.SystemBus(private=True)
        try:
            found = [
                (_is_usb(path), str(ifaces[ADAPTER_INTERFACE]["Address"]), str(path))
                for path, ifaces in _bluez_objects(bus) if ADAPTER_INTERFACE in ifaces
            ]
            return [path for _usb, _address, path in sorted(found)]
        finally:
            bus.close()

    def get_switch_addresses(self, adapter):
        """Switches paired with an adapter; NXBT's version also lists ones
        that merely tried to connect."""
        bus = dbus.SystemBus(private=True)
        try:
            return [
                str(device["Address"]).upper() for _path, device in _known_devices(bus, adapter) if device.get("Paired")
            ]
        finally:
            bus.close()

    def _command_manager(self, task_queue, state):
        manager = FixedControllerManager(state, self._bluetooth_lock)
        signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))
        try:
            service_record = _register_service_record()  # noqa: F841 - lasts while this is referenced
        except dbus.DBusException as exc:
            # Not fatal: the first controller then registers it, as in plain NXBT.
            print(f"Could not register the controller service record: {exc}", flush=True)
        commands = {
            core.NxbtCommands.CREATE_CONTROLLER: manager.create_controller,
            core.NxbtCommands.INPUT_MACRO: manager.input_macro,
            core.NxbtCommands.STOP_MACRO: manager.stop_macro,
            core.NxbtCommands.CLEAR_MACROS: manager.clear_macros,
            core.NxbtCommands.REMOVE_CONTROLLER: manager.remove_controller,
        }
        try:
            while True:
                try:
                    msg = task_queue.get(timeout=5)
                except queue.Empty:
                    continue
                try:
                    arguments = dict(msg["arguments"])
                    commands[msg["command"]](arguments.pop("controller_index"), **arguments)
                except Exception:
                    traceback.print_exc()  # one failed command must not take the rest down
        finally:
            manager.shutdown()

    def create_controller(self, controller_type, adapter_path=None, colour_body=None,
                          colour_buttons=None, reconnect_address=None, refused=()):
        """refused: addresses of devices that are another controller's."""
        with self._setup_lock:  # one at a time, or they could overload Bluetooth
            return self._create_controller(
                controller_type, adapter_path, colour_body, colour_buttons, reconnect_address, refused)

    def _create_controller(self, controller_type, adapter_path, colour_body, colour_buttons, reconnect_address,
                           refused):
        if adapter_path is None:
            free = [path for path in self.get_available_adapters() if path not in self._adapters_in_use]
            if not free:
                raise ValueError("No Bluetooth adapter found" if not self._adapters_in_use else "Bluetooth adapter in use")
            adapter_path = free[0]
        with self._controller_lock:
            index = self._controller_counter
            self._controller_counter += 1
            self._adapters_in_use[adapter_path] = index
            self._controller_adapter_lookup[index] = adapter_path
        self._put(core.NxbtCommands.CREATE_CONTROLLER, controller_index=index, controller_type=controller_type,
                  adapter_path=adapter_path, colour_body=colour_body, colour_buttons=colour_buttons,
                  reconnect_address=reconnect_address, refused=list(refused))
        try:
            deadline = time.monotonic() + CREATE_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if not self.is_alive():
                    raise RuntimeError("NXBT's command process stopped")
                if index in self.manager_state and self.manager_state[index]["state"] != "initializing":
                    return index
                time.sleep(1 / 30)
            raise TimeoutError("Bluetooth did not respond")
        except BaseException:
            self.remove_controller(index)
            raise

    def remove_controller(self, controller_index):
        with self._controller_lock:
            adapter_path = self._controller_adapter_lookup.pop(controller_index, None)
            self._adapters_in_use.pop(adapter_path, None)
        self._put(core.NxbtCommands.REMOVE_CONTROLLER, controller_index=controller_index)

    def _put(self, command, **arguments):
        self.task_queue.put({"command": command, "arguments": arguments})
