"""
Linux-only: a small web page for running the Switch bridge from a phone.

Serves portal.html on the local network and does what switch_bridge.py
does, but controllable while it runs: connect/disconnect the emulated Pro
Controller, put it in pairing mode, choose which USB port is the left
stick, switch two sticks between standard, podracing and two-player mode,
see a diagram of the mapping in use, and edit the button mappings. With one
stick plugged in it switches to single-stick mode by itself, and back when
the second one returns. In two-player mode each stick is a controller of its
own, which connects and pairs separately (see SwitchLink).
Everything is saved under ~/.config/HOSAS_Translator/ (the same files the
GUI uses), so it comes back the way it was left - including reconnecting to
the Switch on start.

Must run as root, like switch_bridge.py (NXBT reconfigures BlueZ):

    sudo env HOME=$HOME .venv/bin/python web_portal.py [--port 8080] [--no-switch]

--no-switch skips Bluetooth entirely (no root needed): the page still shows
the sticks and edits mappings, which is enough to set things up or test.

There is no login: anyone on the network can reach the page. Use --host to
bind it to one address if that matters.
"""

import json
import os
import re
import signal
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")  # no display when run under sudo/systemd

import pygame

import config_store
import diagram
from stick_engine import StickManager, list_stick_ports, throttle_sensitivity
from switch_bridge import (
    DEFAULT_COLORS, XBOX_TO_SWITCH, adapter_number, build_packet, color_arguments, start_pairing_agent,
)

PAGE_PATH = Path(__file__).with_name("portal.html")
MAX_BODY_BYTES = 64 * 1024
IDENTIFY_SECONDS = 15
# The sticks report over USB every 10 ms; reading them much more often than
# the mapping configs' 125 Hz keeps the wait for the next read short.
STICK_POLL_HZ = 500
IDENTIFY_THRESHOLD = 0.5
MAX_SWITCH_NAME = 40
# NXBT tries the known Switches once and from then on only waits for one to
# call, which a Switch doesn't do by itself: start over this often.
RECONNECT_SECONDS = 20
# How long a Switch that did make contact gets to finish connecting.
HANDSHAKE_SECONDS = 45
# On a shared adapter, calling an absent device takes radio time from the
# player who is connected. Controller adapters call by themselves anyway.
SHARED_RECONNECT_SECONDS = 120
NEUTRAL_STATE = {"lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0, "active_buttons": set()}

BUTTON_KEY = re.compile(r"\d{1,2}")
HAT_KEY = re.compile(r"-?[01],-?[01]")
COLOR = re.compile(r"#[0-9a-f]{6}")


def clean_config(raw):
    """Rebuilds a config sent by the page from known keys only, with the
    types the engine expects, so a bad request can't leave a profile on disk
    that breaks the polling loop."""
    if not isinstance(raw, dict):
        raise ValueError("Config must be an object.")
    config = {}
    for key, default in config_store.DEFAULT_CONFIG.items():
        value = raw.get(key, default)
        if isinstance(default, dict):
            pattern = HAT_KEY if key.endswith("_hat") else BUTTON_KEY
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and pattern.fullmatch(k) and isinstance(v, str) for k, v in value.items()
            ):
                raise ValueError(f"Bad mapping in {key}.")
            value = dict(value)
        elif isinstance(default, bool):
            value = bool(value)
        elif isinstance(default, int):
            value = int(value)
        else:
            value = float(value)
        config[key] = value
    if not 0 <= config["stick_deadzone"] <= 0.9:
        raise ValueError("Deadzone must be between 0 and 0.9.")
    if not 10 <= config["poll_hz"] <= 1000:
        raise ValueError("Poll rate must be between 10 and 1000 Hz.")
    config_store.validate_config(config)
    return config


def config_names():
    # Not config_store.list_config_names(): that rewrites Default.json on
    # every call, and the page asks for this several times a second.
    names = sorted(p.stem for p in config_store.configs_dir().glob("*.json") if not config_store.is_protected(p.stem))
    return [config_store.DEFAULT_CONFIG_NAME] + names


def fix_ownership():
    """As root, files created here would be root-owned and the GUI (run as
    the normal user) could no longer write them - hand them back to whoever
    owns the folder above."""
    if os.geteuid() != 0:
        return
    root = config_store.app_data_dir()
    owner = root.parent.stat()
    for path in [root, *root.rglob("*")]:
        try:
            os.chown(path, owner.st_uid, owner.st_gid)
        except OSError:
            pass


class SwitchLink:
    """One emulated Pro Controller and its connection to a Switch. Player 1's
    is the only one in use, except in two-player mode.

    To a Switch a controller is a Bluetooth address. So for both players to
    be on the same Switch, player 2 needs either a second Bluetooth adapter in
    this machine, or a controller adapter plugged into the Switch (such as a
    GuliKit Hyperlink 2), which is a device of its own to connect to and poses
    as a Switch. A second adapter is used when there is one. Otherwise the
    players share the first one: every device paired with it belongs to one
    of them (_split), and only one can listen for calls at a time.

    Each player has a thread for all NXBT calls (the HTTP threads only change
    what is wanted): starting a controller can take seconds, which must not
    hold up the other player's input."""

    _agent_lock = threading.Lock()

    def __init__(self, player, nx, agent, manager, read_state):
        self.player = player
        self.nx = nx
        self.agent = agent  # see switch_bridge.start_pairing_agent
        self.manager = manager
        self.read_state = read_state  # () -> what to send, as a compute_virtual_state() result
        self.others = []  # the other players' links
        self._lock = threading.Lock()
        self._running = True
        self._thread = None

        # "off", "connect" (reconnect to a known Switch) or "pair"
        self.wanted = "connect" if nx and self._setting("autoconnect", False) else "off"
        self.link_state = "off"
        self.link_error = None
        self.link_address = None
        self.adapter = None  # D-Bus path
        self.shared = False  # whether that is the other player's adapter too
        self.known_switches = []
        self._not_ours = []  # devices on the adapter that are the other player's
        self._accepts_new = False
        self._parked = False
        self._known_at = None
        self._index = None
        self._restart_link = False
        self._retry_at = 0.0
        self._waiting_since = None
        self._last_packet = None

    @property
    def active(self):
        return self.player == 1 or self.manager.duo_style == config_store.DUO_TWO_PLAYER

    def _key(self, name):
        return f"switch_{name}" if self.player == 1 else f"switch{self.player}_{name}"

    def _setting(self, name, default=None):
        return config_store.get_setting(self._key(name), default)

    def _save_setting(self, name, value):
        config_store.set_setting(self._key(name), value)

    # -- its own thread -------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    def shutdown(self):
        if self._thread is not None:
            self._thread.join(timeout=3)
        if self._index is not None:
            try:
                self.nx.remove_controller(self._index)
            except Exception:
                pass
        self._refuse([])

    def _run(self):
        changed = self.manager.watch_changes()
        next_check = 0.0
        while self._running:
            if self.link_state == "connected":
                # Wake the moment the poll thread sees the sticks change,
                # rather than sampling its result on a second timer; the
                # timeout only keeps the check below running while nothing moves.
                changed.wait(timeout=0.02)
                changed.clear()
            else:
                time.sleep(0.05)
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.25
                try:
                    self._check(now)
                except Exception as exc:
                    self.link_error = str(exc)
                    self._forget_controller()
                    self._retry_at = now + 2
            try:
                self._send_input()
            except Exception as exc:
                self.link_error = str(exc)

    def _forget_controller(self):
        index, self._index = self._index, None
        self._last_packet = None
        self.link_address = None
        if index is not None:
            try:
                self.nx.remove_controller(index)
            except Exception:
                pass

    def _refresh_known(self, now):
        # A failed lookup (a device vanishing halfway, bluetoothd busy) must
        # not disturb a working link: keep what we had, try again later.
        try:
            adapters = self.nx.get_available_adapters()
            if self._index is not None and self.adapter in adapters:
                adapter = self.adapter  # not while it's in use
            else:
                adapter = adapters[min(self.player, len(adapters)) - 1] if adapters else None
            shared = self.player != 1 and adapter is not None and adapter == adapters[0]
            known, not_ours = self._split(self.nx.get_switch_addresses(adapter) if adapter else [], shared)
        except Exception as exc:
            print(f"Player {self.player}: could not list the paired Switches: {exc}", flush=True)
        else:
            self.adapter, self.shared, self.known_switches, self._not_ours = adapter, shared, known, not_ours
        self._known_at = now  # last: until then status() doesn't call the adapter missing

    def _split(self, paired, shared):
        """(this player's, the other player's) of the devices paired with the
        adapter. On the first adapter they are player 1's, except the ones
        that player 2 paired there."""
        second = config_store.get_setting("switch2_shared", []) if self.player == 1 or shared else []
        ours = [address for address in paired if (address in second) == shared]
        return ours, [address for address in paired if address not in ours]

    def _sharing(self):
        """The other players' links that use the same adapter right now."""
        return [other for other in self.others if other.active and other.adapter == self.adapter]

    def _accept_new(self, accept):
        """Whether devices that aren't paired yet may pair for this player."""
        with self._agent_lock:
            self._accepts_new = accept
            if self.agent is not None and self.adapter is not None:
                self.agent.accept_new[adapter_number(self.adapter)] = accept or any(
                    other._accepts_new for other in self._sharing())

    def _refuse(self, addresses):
        from nxbt_fixes import refuse_switches

        if self.adapter is None:
            return
        try:
            refuse_switches(addresses, self.adapter, self.known_switches)
        except Exception as exc:
            print(f"Player {self.player}: could not set which Switches to refuse: {exc}", flush=True)

    def _power_off(self):
        from nxbt_fixes import power_off

        try:
            power_off(self.adapter)
        except Exception as exc:
            print(f"Player {self.player}: could not turn the Bluetooth adapter off: {exc}", flush=True)

    def _stuck_waiting(self, now):
        """True when it's time to call the known Switches again."""
        if self._waiting_since is None:
            self._waiting_since = now
        from nxbt_fixes import switch_is_connected  # only on Linux, with Bluetooth in use

        disturbs = self.shared and any(other.link_state == "connected" for other in self._sharing())
        interval = SHARED_RECONNECT_SECONDS if disturbs else RECONNECT_SECONDS
        waited = now - self._waiting_since
        if not self.known_switches or waited < interval:
            return False
        return waited >= interval + HANDSHAKE_SECONDS - RECONNECT_SECONDS or not switch_is_connected(self.adapter, self.known_switches)

    def _check(self, now):
        import nxbt

        with self._lock:
            wanted = self.wanted if self.active else "off"
            restart, self._restart_link = self._restart_link, False
        lookup_age = float("inf") if self._known_at is None else now - self._known_at
        if (self.adapter is None and lookup_age > 2) or (self.active and lookup_age > (10 if self.known_switches else 2)):
            # Kept fresh even while off, so the page can offer the choice
            # of Switch before connecting.
            self._refresh_known(now)
        if wanted == "off":
            self._forget_controller()
            if self.player != 1 and self.adapter and not self._parked:
                # Player 2's device would otherwise keep calling, or the idle
                # adapter still look like a controller to a pairing Switch.
                if self.shared:
                    self._refuse(self.known_switches)
                elif self.link_state != "off":
                    self._power_off()
                self._parked = True
            if self._accepts_new:
                self._accept_new(False)
            self.link_state = "off"
            return
        self._parked = False
        if self.adapter is None:  # not plugged in (any more)
            self._forget_controller()
            self.link_state = "starting"
            return
        if restart and self._index is not None:
            # Let NXBT tear the old controller down before the next one
            # claims the adapter.
            self._forget_controller()
            self._retry_at = now + 1
            self.link_state = "starting"
            return

        if self.link_state != "connected" and any(other.is_pairing for other in self._sharing()):
            # Only one can listen, and it has to be the one that is pairing.
            self._forget_controller()
            self._accept_new(False)
            self.link_state = "paused"
            return
        if self.shared and wanted == "connect" and not self.known_switches:
            # Player 2's own adapter is unplugged, or not up yet after a boot.
            # Don't let just anything pair with the shared one meanwhile.
            self._forget_controller()
            self.link_state = "unpaired"
            return

        if self._index is None:
            if now < self._retry_at:
                return
            addresses = None
            selected = self._setting("address")
            # A Switch that was picked is the only known one let in. One this
            # machine doesn't know yet can only pair in pairing mode - or a
            # device deleted from the list would be back moments later.
            self._accept_new(wanted == "pair" or not self.known_switches)
            self._refuse([a for a in self.known_switches if a != selected] if selected in self.known_switches else [])
            if wanted == "connect":
                last = self._setting("last_address")
                # The one used last goes first: each absent Switch takes seconds to give up on.
                addresses = [selected] if selected in self.known_switches else sorted(
                    self.known_switches, key=lambda address: address != last)
            self.link_state = "starting"
            self._waiting_since = None
            self._index = self.nx.create_controller(
                nxbt.PRO_CONTROLLER, adapter_path=self.adapter, reconnect_address=addresses or None,
                refused=self._not_ours, **color_arguments(self._setting("colors", DEFAULT_COLORS)))
            self.link_error = None
            return

        info = self.nx.state[self._index]
        state = info["state"]
        if state == "crashed":
            print(f"Player {self.player}: Switch link crashed:\n{info.get('errors')}", flush=True)
            self.link_error = str(info.get("errors")).strip().splitlines()[-1]
            self._forget_controller()
            self._retry_at = now + 2
            self.link_state = "starting"
            return
        if state == "connected" and self.link_state != "connected":
            self.link_error = None
            self.link_address = info.get("last_connection")
            self._accept_new(False)
            if self.shared:
                self._claim(self.link_address)
            self._refresh_known(now)
            self._save_setting("last_address", self.link_address)
            with self._lock:
                if self.wanted == "pair":
                    # Paired: from here on this is the Switch to come back to.
                    self.wanted = "connect"
                    self._save_setting("address", self.link_address)
                    self._save_setting("autoconnect", True)
            fix_ownership()
        self.link_state = state
        if state != "connecting":
            self._waiting_since = None
        elif wanted == "connect" and self._stuck_waiting(now):
            self._forget_controller()
            self._retry_at = now + 1
            self.link_state = "starting"

    def _claim(self, address):
        """Makes a device on the shared adapter player 2's."""
        second = config_store.get_setting("switch2_shared", [])
        if address not in second:
            config_store.set_setting("switch2_shared", [*second, address])
            for other in self.others:
                other._known_at = None  # look again, now without this one

    def _send_input(self):
        if self._index is None or self.link_state != "connected":
            return
        packet = build_packet(self.nx, self.read_state())
        if packet != self._last_packet:
            self.nx.set_controller_input(self._index, packet)
            self._last_packet = packet

    # -- called from HTTP threads ---------------------------------------
    @property
    def is_pairing(self):
        return self.wanted == "pair" and self.link_state != "connected"

    def status(self):
        return {
            "available": self.nx is not None,
            "adapter": self.adapter is not None or self._known_at is None,  # not known yet: don't call it missing
            "shared": self.shared,
            "wanted": self.wanted,
            "state": self.link_state,
            "error": self.link_error,
            "address": self.link_address,
            "known": self.known_switches,
            "selected": self._setting("address"),
            "names": config_store.get_setting("switch_names", {}),
            "colors": self._setting("colors", DEFAULT_COLORS),
        }

    def post(self, data):
        if self.nx is None:
            raise ValueError("Started with --no-switch: Bluetooth is off.")
        if not self.active:
            raise ValueError("There is only a second player in two-player mode.")
        action = data.get("action")
        if action == "connect" and self.shared and not self.known_switches:
            action = "pair"  # there is nothing to connect to yet
        if action in ("rename", "forget"):
            address = data.get("address")
            if address not in self.known_switches:
                raise ValueError("That Switch is not paired with this machine.")
            if action == "rename":
                self._rename_switch(address, data.get("name"))
            else:
                self._forget_switch(address)
            return
        with self._lock:
            if action in ("connect", "pair"):
                if action != self.wanted or self.link_state != "connected":
                    self._restart_link = True
                self.wanted = action
                self.link_error = None
                if action == "pair":
                    for other in self._sharing():
                        if other.is_pairing:  # one at a time: the last one asked for
                            other.wanted = "connect" if other.known_switches else "off"
                if action == "connect":
                    self._save_setting("autoconnect", True)
            elif action == "disconnect":
                self.wanted = "off"
                self._save_setting("autoconnect", False)
            elif action == "select":
                address = data.get("address") or None
                if address is not None and address not in self.known_switches:
                    raise ValueError("That Switch is not paired with this machine.")
                self._save_setting("address", address)
                # Also while pairing: it decides which Switches are let in.
                if self.wanted != "off" and address not in (None, self.link_address):
                    self._restart_link = True
            elif action == "colors":
                colors = {part: data.get(part) for part in DEFAULT_COLORS}
                if not all(isinstance(color, str) and COLOR.fullmatch(color) for color in colors.values()):
                    raise ValueError("A color has to look like #faa005.")
                self._save_setting("colors", colors)
                if self.is_pairing:
                    self._restart_link = True  # the Switch asks for them while connecting: wait for it with these
            else:
                raise ValueError("Unknown action.")

    def _rename_switch(self, address, name):
        """The name is only used on this page: NXBT finds Switches by their
        own Bluetooth name, so that one has to stay as it is."""
        if not isinstance(name, str) or len(name.strip()) > MAX_SWITCH_NAME:
            raise ValueError(f"A name can be at most {MAX_SWITCH_NAME} characters.")
        names = dict(config_store.get_setting("switch_names", {}))
        names.pop(address, None)
        if name.strip():
            names[address] = name.strip()
        config_store.set_setting("switch_names", names)

    def _forget_switch(self, address):
        from nxbt_fixes import forget_switch

        picked = self._setting("address") == address
        if picked or address == self.link_address:
            # Stop instead of moving on to some other Switch by itself.
            with self._lock:
                self.wanted = "off"
                self._save_setting("autoconnect", False)
            deadline = time.monotonic() + 5
            while self.link_state != "off" and time.monotonic() < deadline:
                time.sleep(0.05)  # the link's own thread is closing it
        try:
            forget_switch(address, self.adapter)
        except Exception as exc:
            raise ValueError(f"Could not delete it: {exc}")
        if picked:
            self._save_setting("address", None)
        if self.shared:
            second = config_store.get_setting("switch2_shared", [])
            config_store.set_setting("switch2_shared", [other for other in second if other != address])
        self.known_switches = [known for known in self.known_switches if known != address]
        if not any(address in other.known_switches for other in self.others):
            self._rename_switch(address, "")
        with self._lock:
            if self.wanted != "off" and self.link_state != "connected":
                self._restart_link = True  # it may be trying the deleted one right now


class Portal:
    """Owns the sticks and each player's Switch link. One worker thread does
    all the pygame discovery; the HTTP threads only change what is wanted and
    read back the status."""

    def __init__(self, nx, agent=None):
        self.nx = nx
        self.manager = StickManager()
        self._running = True

        self.active_name = config_store.get_last_active_config()
        self.manager.set_config(config_store.load_config(self.active_name))
        style = config_store.get_setting("duo_style", config_store.DUO_STANDARD)
        self.manager.duo_style = style if style in config_store.DUO_STYLES else config_store.DUO_STANDARD

        self._stick_ports = None  # (port, device) of each stick when connected
        self.sticks_message = "Looking for the sticks..."
        self._rescan = False
        self._identify_until = None
        self._player_2_port = None  # where the right stick was last seen

        self.links = {
            player: SwitchLink(player, nx, agent, self.manager, lambda player=player: self._player_state(player))
            for player in (1, 2)
        }
        for link in self.links.values():
            link.others = [other for other in self.links.values() if other is not link]

    # -- worker -------------------------------------------------------
    def run(self):
        if self.nx is not None:
            for link in self.links.values():
                link.start()
        next_check = 0.0
        while self._running:
            time.sleep(0.02)
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.25
                if self.nx is not None and not self.nx.is_alive():
                    # Not recoverable from here: main() exits, systemd restarts.
                    raise RuntimeError("NXBT's command process stopped")
                self._check_sticks()
            self._check_identify(now)

    def stop(self):
        self._running = False
        for link in self.links.values():
            link.stop()

    def shutdown(self):
        self.manager.stop_polling()
        if self.nx is not None:
            for link in self.links.values():
                link.shutdown()

    def _player_state(self, player):
        """What a player's controller should be sending right now."""
        # No input while a stick is being wiggled for identification, and
        # none from the stale last read after a stick is unplugged.
        if self.manager.is_connected() and self._identify_until is None:
            return self.manager.virtual_state(player) or NEUTRAL_STATE
        return NEUTRAL_STATE

    def _check_sticks(self):
        ports = list_stick_ports()
        if self.manager.left is not None:
            if ports == self._stick_ports and not self._rescan:
                return
            # Unplugged or moved: the pygame handles are dead either way.
            if self.manager.right is not None:
                self._player_2_port = self.manager.stick_ports()[1]
            self.manager.stop_polling()
            self.manager.left = self.manager.right = None
            self._identify_until = None
        self._rescan = False
        if len(ports) not in (1, 2):
            self.sticks_message = (
                f"Found {len(ports)} T.16000M sticks - plug in one or two." if ports
                else "No T.16000M stick found - plug in one or two."
            )
            return
        try:
            sticks, _ = self.manager.find_sticks()
            if len(sticks) != len(ports):
                self.sticks_message = f"Could not open the sticks (got {len(sticks)} of {len(ports)})."
                return
            # Never block on the wiggle test here: with nothing saved yet,
            # take the ports in order and let the page swap them.
            self.manager.assign(sticks, should_abort=lambda: True)
            # In two-player mode, unplugging one stick must not hand the
            # other player's stick that player's controller.
            self.manager.lone_player = 2 if len(ports) == 1 and ports[0][0] == self._player_2_port else 1
            fix_ownership()
            self.manager.start_polling(poll_hz=STICK_POLL_HZ)
        except Exception as exc:
            self.sticks_message = f"Could not open the sticks: {exc}"
            return
        self._stick_ports = ports
        if len(ports) == 2:
            self.sticks_message = "Both sticks connected."
        else:
            self.sticks_message = "One stick connected."

    def _check_identify(self, now):
        if self._identify_until is None:
            return
        if now >= self._identify_until or not self.manager.is_connected():
            self._identify_until = None
            return
        snap = self.manager.get_snapshot()
        for side in ("left", "right"):
            state = snap.get(side)
            if state and any(abs(value) > IDENTIFY_THRESHOLD for value in state["axes"][:2]):
                if side == "right":
                    self.manager.swap_sticks()
                    fix_ownership()
                self._identify_until = None
                self.sticks_message = (
                    "Player 1's stick set - that port is saved."
                    if self.manager.duo_style == config_store.DUO_TWO_PLAYER
                    else "Left stick set - that port is saved as left."
                )
                return

    # -- called from HTTP threads ---------------------------------------
    def status(self):
        connected = self.manager.is_connected()
        sticks = {
            "connected": connected,
            "message": self.sticks_message,
            # With nothing plugged in there is no mode yet; the page shows the two-stick layout.
            "mode": self.manager.mode if connected else config_store.MODE_DUO,
            "lone_player": self.manager.lone_player,
        }
        if connected:
            snap = self.manager.get_snapshot()
            config = self.manager.config
            ports = dict(zip(("left", "right"), self.manager.stick_ports()))
            for side in ("left", "right"):
                state = snap.get(side)
                if state is None:
                    continue
                sticks[side] = {
                    "port": ports[side],
                    "x": round(state["axes"][0], 3) if state["axes"] else 0,
                    "y": round(state["axes"][1], 3) if len(state["axes"]) > 1 else 0,
                    "buttons": [i for i, pressed in enumerate(state["buttons"]) if pressed],
                    "hat": list(state["hat"]),
                    "sensitivity": round(throttle_sensitivity(state, config), 2),
                }
        if connected and self.manager.mode == config_store.MODE_DUO and self.manager.duo_style == config_store.DUO_PODRACER:
            vs = self.manager.virtual_state()
            if vs is not None:
                sticks["pod"] = {
                    **{key: round(value, 2) if isinstance(value, float) else value for key, value in vs["pod"].items()},
                    "accelerating": vs["rt"] > 0.5,
                    "braking": "A" in vs["active_buttons"],
                }
        identify_until = self._identify_until
        return {
            "sticks": sticks,
            "identify": max(0, round(identify_until - time.monotonic())) if identify_until else 0,
            "switch": self.links[1].status(),
            "switch2": self.links[2].status() if self.links[2].active else None,
            "active_config": self.active_name,
            "configs": config_names(),
            "duo_style": self.manager.duo_style,
        }

    def diagram(self):
        connected = self.manager.is_connected()
        mode = self.manager.mode if connected else config_store.MODE_DUO
        ports = self.manager.stick_ports() if connected else (None, None)
        return diagram.render(self.manager.config, self.active_name, mode, self.manager.duo_style, ports)

    def get_config(self, name):
        self._require_existing(name)
        return {
            "name": name,
            "read_only": config_store.is_protected(name),
            "config": config_store.load_config(name),
        }

    def _require_existing(self, name):
        if name not in config_names():
            raise ValueError(f"No mapping named {name!r}.")

    def post(self, path, data):
        handler = {
            "/api/switch": self._post_switch,
            "/api/sticks": self._post_sticks,
            "/api/active": self._post_active,
            "/api/duo_style": self._post_duo_style,
            "/api/config": self._post_config,
            "/api/config/delete": self._post_delete,
        }.get(path)
        if handler is None:
            raise LookupError(path)
        try:
            handler(data)
        finally:
            fix_ownership()
        return self.status()

    def _post_switch(self, data):
        player = data.get("player", 1)
        if player not in (1, 2):
            raise ValueError("Unknown player.")
        self.links[player].post(data)

    def _post_sticks(self, data):
        action = data.get("action")
        if action == "rescan":
            self._rescan = True
            return
        if not self.manager.is_connected():
            raise ValueError("The sticks are not connected.")
        if action in ("swap", "identify") and self.manager.right is None:
            raise ValueError("Only one stick is plugged in.")
        if action == "swap":
            self.manager.swap_sticks()
            self._identify_until = None
            self.sticks_message = "Swapped - saved for next time."
        elif action == "identify":
            self._identify_until = time.monotonic() + IDENTIFY_SECONDS
        elif action == "cancel":
            self._identify_until = None
        else:
            raise ValueError("Unknown action.")

    def _post_active(self, data):
        name = data.get("name")
        self._require_existing(name)
        self.manager.set_config(config_store.load_config(name))
        self.active_name = name
        config_store.set_last_active_config(name)

    def _post_duo_style(self, data):
        style = data.get("style")
        if style not in config_store.DUO_STYLES:
            raise ValueError("Unknown two-stick mode.")
        self.manager.duo_style = style
        config_store.set_setting("duo_style", style)

    def _post_config(self, data):
        """Saves a custom mapping; with "activate" it also becomes the one in use."""
        name = data.get("name")
        if not isinstance(name, str):
            raise ValueError("Missing mapping name.")
        name = name.strip()
        if data.get("create") and name in config_names():
            raise ValueError(f"A mapping named {name!r} already exists.")
        config_store.save_custom_config(name, clean_config(data.get("config")))
        if data.get("activate") or name == self.active_name:
            self._post_active({"name": name})

    def _post_delete(self, data):
        name = data.get("name")
        self._require_existing(name)
        config_store.delete_custom_config(name)
        if name == self.active_name:
            self._post_active({"name": config_store.DEFAULT_CONFIG_NAME})


class Handler(BaseHTTPRequestHandler):
    portal = None

    def log_message(self, format, *args):
        pass  # the page polls constantly; the default per-request log is noise

    def _send(self, code, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        try:
            if url.path == "/":
                self._send(200, PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/status":
                self._send(200, self.portal.status())
            elif url.path == "/diagram.svg":
                self._send(200, self.portal.diagram().encode(), "image/svg+xml; charset=utf-8")
            elif url.path == "/api/meta":
                self._send(200, {
                    "targets": list(config_store.BUTTON_NAME_MAP),
                    "switch_names": {**XBOX_TO_SWITCH, "LEFT_TRIGGER": "ZL", "RIGHT_TRIGGER": "ZR"},
                    "buttons": config_store.MAPPABLE_BUTTON_INDICES,
                    "podracer_buttons": config_store.PODRACER_STICK_BUTTONS,
                    "hat_directions": [[x, y, label] for x, y, label in config_store.HAT_DIRECTIONS],
                })
            elif url.path == "/api/config":
                name = parse_qs(url.query).get("name", [""])[0]
                self._send(200, self.portal.get_config(name))
            else:
                self._send(404, {"error": "Not found."})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})

    def do_POST(self):
        # Only the page itself may change things: a JSON body can't be sent
        # cross-site without a preflight, and a foreign Origin is refused.
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            return self._send(403, {"error": "Cross-site request refused."})
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._send(415, {"error": "Expected application/json."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError("Bad request size.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            self._send(200, self.portal.post(urlsplit(self.path).path, data))
        except LookupError:
            self._send(404, {"error": "Not found."})
        except (ValueError, OSError) as exc:
            self._send(400, {"error": str(exc)})


def local_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
            return probe.getsockname()[0]
    except OSError:
        return socket.gethostname()


def option(argv, flag, default):
    if flag not in argv:
        return default
    try:
        return argv[argv.index(flag) + 1]
    except IndexError:
        sys.exit(f"{flag} requires a value")


def main():
    argv = sys.argv[1:]
    host = option(argv, "--host", "0.0.0.0")
    port = int(option(argv, "--port", "8080"))
    use_switch = "--no-switch" not in argv
    if use_switch and os.geteuid() != 0:
        sys.exit("Run as root: sudo env HOME=$HOME .venv/bin/python web_portal.py   (or add --no-switch)")

    nx = agent = None
    if use_switch:
        # NXBT forks its worker processes; that has to happen before pygame
        # and any thread exist (see switch_bridge.py).
        from nxbt_fixes import FixedNxbt

        nx = FixedNxbt()
        agent = start_pairing_agent()

    pygame.init()
    portal = Portal(nx, agent)
    Handler.portal = portal
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True

    def run_worker():
        try:
            portal.run()
        except Exception:
            # Without the worker the page would stay up but nothing would
            # reach the Switch: stop cleanly and let systemd start us again.
            traceback.print_exc()
            os.kill(os.getpid(), signal.SIGTERM)

    worker = threading.Thread(target=run_worker, daemon=True)
    worker.start()

    def on_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_sigterm)  # systemd stop: take the same clean path as Ctrl+C
    shown_host = local_address() if host == "0.0.0.0" else host
    print(f"Portal running: http://{shown_host}:{port}  (or http://{socket.gethostname()}.local:{port})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        portal.stop()
        worker.join(timeout=3)
        portal.shutdown()
        if agent is not None:
            agent.terminate()


if __name__ == "__main__":
    main()
