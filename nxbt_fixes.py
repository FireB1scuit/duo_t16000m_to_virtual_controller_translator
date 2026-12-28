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

And one BlueZ default: a Switch pairs anew each time it is on the Change
Grip/Order screen, and BlueZ refuses that from a device it still has an
older pairing with. While NXBT runs, bluetoothd gets a config that asks the
pairing agent (switch_bridge.start_pairing_agent) instead.
"""

import multiprocessing
import queue
import re
import signal
import sys
import time
import traceback
from pathlib import Path

import dbus
import nxbt.nxbt as core
from nxbt.bluez import ADAPTER_INTERFACE, DEVICE_INTERFACE, SERVICE_NAME, _run_command
from nxbt.controller.server import ControllerServer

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


def _known_devices(bus):
    """(D-Bus path, properties) of everything calling itself a Switch."""
    root = dbus.Interface(bus.get_object(SERVICE_NAME, "/"), "org.freedesktop.DBus.ObjectManager")
    return [
        (path, ifaces[DEVICE_INTERFACE]) for path, ifaces in root.GetManagedObjects().items()
        if str(ifaces.get(DEVICE_INTERFACE, {}).get("Alias")).upper() == "NINTENDO SWITCH"
    ]


def _set_blocked(bus, path, blocked):
    properties = dbus.Interface(bus.get_object(SERVICE_NAME, path), "org.freedesktop.DBus.Properties")
    properties.Set(DEVICE_INTERFACE, "Blocked", dbus.Boolean(blocked))


def forget_switch(address):
    """Deletes the pairing with a Switch; it has to pair again to come back."""
    bus = dbus.SystemBus(private=True)
    try:
        for path, device in _known_devices(bus):
            if str(device["Address"]).upper() == address:
                if device.get("Blocked"):
                    _set_blocked(bus, path, False)  # or it could never pair again
                adapter = dbus.Interface(bus.get_object(SERVICE_NAME, device["Adapter"]), ADAPTER_INTERFACE)
                adapter.RemoveDevice(path)
    finally:
        bus.close()


def refuse_switches(addresses):
    """Has BlueZ turn away exactly these known Switches and let the others
    in. Other devices can pose as a Switch (controller adapters do) and call
    so eagerly that the real one never gets a turn. Pairings are kept."""
    bus = dbus.SystemBus(private=True)
    try:
        for path, device in _known_devices(bus):
            refuse = str(device["Address"]).upper() in addresses
            if bool(device.get("Blocked")) != refuse:
                _set_blocked(bus, path, refuse)
    finally:
        bus.close()


def switch_is_connected():
    """Whether a paired Switch has a Bluetooth connection to this machine,
    even if it isn't accepting input yet (still connecting)."""
    bus = dbus.SystemBus(private=True)
    try:
        return any(device.get("Connected") and device.get("Paired") for _path, device in _known_devices(bus))
    finally:
        bus.close()


class FixedControllerServer(ControllerServer):
    _peer = None
    _pairing = True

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
            return super().reconnect(reconnect_address)
        for address in reconnect_address:
            try:
                return super().reconnect(address)
            except OSError:
                # A Switch that is calling us (Change Grip/Order screen) can't
                # get through until connect() listens: don't keep it waiting.
                if switch_is_connected():
                    break
        raise OSError("None of the known Switches answered", reconnect_address)

    def connection_reset_watchdog(self):
        if self._pairing:
            super().connection_reset_watchdog()

    def _on_exit(self):
        pass  # NXBT calls a method here that doesn't exist


def _run_controller(state, reconnect_address, kwargs):
    # Undo the command process's handler, so terminate() really ends this.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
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
                          colour_body=None, colour_buttons=None, reconnect_address=None):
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
            # Its own lock: one shared between controllers would stay locked
            # forever when a controller is ended while connecting. Only one
            # controller exists at a time here, so nothing else needs it.
            "lock": multiprocessing.Lock(),
            "task_queue": controller_queue,
            "colour_body": colour_body,
            "colour_buttons": colour_buttons,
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


class FixedNxbt(core.Nxbt):
    def is_alive(self):
        """False once NXBT's command process is gone; only a restart of the
        whole program brings it back."""
        return self.controllers.is_alive()

    def get_switch_addresses(self):
        """Paired Switches only; NXBT's version also lists ones that merely
        tried to connect."""
        bus = dbus.SystemBus(private=True)
        try:
            return [str(device["Address"]).upper() for _path, device in _known_devices(bus) if device.get("Paired")]
        finally:
            bus.close()

    def _command_manager(self, task_queue, state):
        manager = FixedControllerManager(state, self._bluetooth_lock)
        signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))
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
                          colour_buttons=None, reconnect_address=None):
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
                  reconnect_address=reconnect_address)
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
