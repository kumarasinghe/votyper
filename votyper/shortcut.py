"""The hotkey through the desktop's GlobalShortcuts portal (KDE, GNOME and others).

The desktop owns the keyboard and tells us "your shortcut was pressed", so it does not
matter which keyboard it came from. Bluetooth keyboards that sleep and reconnect,
suspend and hot-plugging cannot break it, and no access to /dev/input is needed.

If the desktop has no such portal, start() returns False and the app falls back to
reading /dev/input.
"""

import threading

from .dbus import F_MEMBER, F_PATH, SIGNAL, Bus
from .hotkey import Hotkey
from .logs import log

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SHORTCUTS = "org.freedesktop.portal.GlobalShortcuts"
REQUEST = "org.freedesktop.portal.Request"
SHORTCUT_ID = "toggle"
SETUP_TIMEOUT = 10          # seconds to wait for the desktop to answer
_PORTAL_NAMES = {"ctrl": "CTRL", "alt": "ALT", "shift": "SHIFT", "meta": "LOGO"}


def portal_trigger(hotkey: Hotkey) -> str:
    """The hotkey in the portal's spelling: ctrl+space -> "CTRL+space"."""
    return "+".join([*(_PORTAL_NAMES[m] for m in ("ctrl", "alt", "shift", "meta")
                       if m in hotkey.modifiers), hotkey.key])


def bound_keys(results: dict) -> str:
    """The key the desktop assigned to our shortcut, e.g. "Ctrl+Space"; "" if it has none."""
    for shortcut_id, properties in results.get("shortcuts", []):
        if shortcut_id == SHORTCUT_ID:
            return dict(properties).get("trigger_description", "")
    return ""


class GlobalShortcut:
    def __init__(self):
        self._bus = None
        self._session = None
        self._on_press = lambda: None
        self._closed = False
        self._counter = 0
        self._responses = {}        # request path -> (code, results)
        self._rebind = False

    def start(self, on_press, hotkey: Hotkey) -> bool:
        """Ask the desktop for the shortcut. True once it is bound; False if unavailable."""
        self._on_press = on_press
        outcome = {}
        ready = threading.Event()
        threading.Thread(target=self._run, args=(hotkey, outcome, ready), daemon=True).start()
        ready.wait(SETUP_TIMEOUT)
        return bool(outcome.get("ok"))

    def configure(self) -> None:
        """Open the desktop's own page where the user changes the shortcut."""
        bus = None
        try:
            bus = Bus(lambda m: ("", ()))
            bus.call(PORTAL, PORTAL_PATH, SHORTCUTS, "ConfigureShortcuts", "osa{sv}",
                     (self._session, "", []))
        except Exception as e:
            log.warning("could not open the shortcut settings (%s)", e)
        finally:
            if bus:
                bus.close()

    def close(self) -> None:
        self._closed = True
        if self._bus:
            self._bus.close()

    # -- the connection thread ----------------------------------------------------
    def _run(self, hotkey, outcome, ready) -> None:
        try:
            self._bus = bus = Bus(lambda m: ("", ()), self._on_signal)
            for match in (f"type='signal',interface='{REQUEST}'",
                          f"type='signal',interface='{SHORTCUTS}'",
                          f"type='signal',member='NameOwnerChanged',arg0='{PORTAL}'"):
                bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                         "org.freedesktop.DBus", "AddMatch", "s", (match,))
            self._bind(bus, hotkey)
            outcome["ok"] = True
        except Exception as e:
            log.info("no desktop shortcut portal (%s); reading the keyboard directly", e)
            return
        finally:
            ready.set()
        try:
            while not self._closed:
                bus.dispatch(bus.read_message())
                if self._rebind:            # the portal restarted: its session is gone
                    self._rebind = False
                    self._bind(bus, hotkey)
        except Exception:
            if not self._closed:
                log.exception("lost the connection to the desktop shortcut portal")

    def _bind(self, bus, hotkey) -> None:
        results = self._request(bus, "CreateSession", "a{sv}", (), [
            ("session_handle_token", ("s", f"votyper{self._counter}"))])
        self._session = results["session_handle"]
        results = self._request(bus, "BindShortcuts", "oa(sa{sv})sa{sv}", (self._session, [(SHORTCUT_ID, [
            ("description", ("s", "Start or stop Votyper dictation")),
            ("preferred_trigger", ("s", portal_trigger(hotkey)))])], ""), [])
        keys = bound_keys(results)
        if keys:
            log.info("hotkey %s is handled by the desktop", keys)
        else:       # e.g. the key is taken by another shortcut, or the user cleared it
            log.warning("the desktop has no key for Votyper; opening its shortcut settings")
            self.configure()

    def _request(self, bus, method, sig, args, options) -> dict:
        """Call a portal method and wait for its answer, which arrives as a signal."""
        self._counter += 1
        token = f"votyper_req{self._counter}"
        path = f"{PORTAL_PATH}/request/{bus.name[1:].replace('.', '_')}/{token}"
        bus.call(PORTAL, PORTAL_PATH, SHORTCUTS, method, sig,
                 (*args, [("handle_token", ("s", token)), *options]))
        while path not in self._responses:
            bus.dispatch(bus.read_message())
        code, results = self._responses.pop(path)
        if code != 0:
            raise RuntimeError(f"{method} was refused (code {code})")
        return dict(results)

    def _on_signal(self, msg) -> None:
        member, body = msg["fields"].get(F_MEMBER), msg["body"]
        if member == "Response":
            self._responses[msg["fields"][F_PATH]] = body
        elif member == "Activated" and body[1] == SHORTCUT_ID:
            threading.Thread(target=self._on_press, daemon=True).start()
        elif member == "NameOwnerChanged" and body[2]:      # the portal came back
            self._rebind = True
