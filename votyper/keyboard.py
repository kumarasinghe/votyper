"""Typing and key listening through /dev/uinput and /dev/input (X11 and Wayland).

Needs read access to /dev/input/event* and write access to /dev/uinput
(usually: be in the `input` group).

Limits: typed keys are *keycodes*, so characters follow a US layout; keys are
observed, not grabbed, so the focused app also sees the hotkey.
"""

import ctypes
import fcntl
import os
import selectors
import struct
import threading
import time

from .logs import log
from .keys import CHAR_KEYS, NAMES

EV_SYN, EV_KEY = 0, 1
KEY_BACKSPACE, KEY_LEFTSHIFT = 14, 42
DEVICE_NAME = b"votyper virtual keyboard"
INPUT_DIR = "/dev/input"
IN_CREATE, IN_ATTRIB = 0x100, 0x4     # inotify: a file appeared / its permissions changed

# ioctl numbers (linux/uinput.h, linux/input.h)
UI_SET_EVBIT, UI_SET_KEYBIT = 0x40045564, 0x40045565
UI_DEV_SETUP, UI_DEV_CREATE, UI_DEV_DESTROY = 0x405C5503, 0x5501, 0x5502
EVIOCGNAME = 0x80FF4506  # read device name (up to 255 bytes)

EVENT = struct.Struct("llHHi")  # struct input_event: time(sec, usec), type, code, value
# Typographic characters speech models like to emit -> typeable ASCII.
ASCII_FALLBACK = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"',
                                "–": "-", "—": "-", "…": "..."})


class Keyboard:
    """Types through a virtual keyboard created with /dev/uinput."""

    def __init__(self):
        try:
            self._fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except PermissionError as e:
            raise RuntimeError("cannot open /dev/uinput: add your user to the "
                               "'input' group (then log in again)") from e
        fcntl.ioctl(self._fd, UI_SET_EVBIT, EV_KEY)
        for code in {c for c, _ in CHAR_KEYS.values()} | {KEY_BACKSPACE, KEY_LEFTSHIFT}:
            fcntl.ioctl(self._fd, UI_SET_KEYBIT, code)
        # struct uinput_setup: bustype, vendor, product, version, name[80], ff_effects_max
        fcntl.ioctl(self._fd, UI_DEV_SETUP,
                    struct.pack("HHHH80sI", 0x06, 0x1, 0x1, 1, DEVICE_NAME, 0))
        fcntl.ioctl(self._fd, UI_DEV_CREATE)
        time.sleep(0.3)  # let the desktop notice the new device

    def _emit(self, etype: int, code: int, value: int) -> None:
        os.write(self._fd, EVENT.pack(0, 0, etype, code, value))

    def _tap(self, code: int, shift: bool = False) -> None:
        for key, value in ([(KEY_LEFTSHIFT, 1)] * shift + [(code, 1), (code, 0)]
                           + [(KEY_LEFTSHIFT, 0)] * shift):
            self._emit(EV_KEY, key, value)

    def type_text(self, text: str) -> None:
        for ch in text.translate(ASCII_FALLBACK):
            if ch in CHAR_KEYS:         # skip characters we can't type
                self._tap(*CHAR_KEYS[ch])
        self._emit(EV_SYN, 0, 0)

    def backspace(self, count: int) -> None:
        for _ in range(count):
            self._tap(KEY_BACKSPACE)
        self._emit(EV_SYN, 0, 0)

    def close(self) -> None:
        fcntl.ioctl(self._fd, UI_DEV_DESTROY)
        os.close(self._fd)


class KeyListener:
    """Reads every keyboard-like /dev/input device and reports key up/down.

    Bluetooth keyboards vanish and come back as *new* device files (after idle or
    suspend), so the folder is watched with inotify: the kernel tells us the moment
    a device appears, and we start listening to it. No polling.
    """

    def __init__(self):
        self._sel = selectors.DefaultSelector()
        self._stop = threading.Event()
        self._thread = None
        self._devices = {}              # file name -> fd
        self._watch = None              # inotify fd

    def start(self, feed) -> None:
        self._watch = _inotify_watch(INPUT_DIR)     # watch first, then scan: no gap
        if self._watch is not None:
            self._sel.register(self._watch, selectors.EVENT_READ, "inotify")
        for name in sorted(os.listdir(INPUT_DIR)):
            self._add(name)
        if not self._devices:
            raise RuntimeError("cannot read /dev/input: add your user to the "
                               "'input' group (then log in again)")
        self._thread = threading.Thread(target=self._loop, args=(feed,), daemon=True)
        self._thread.start()

    def _add(self, name: str) -> None:
        if not name.startswith("event") or name in self._devices:
            return
        try:
            fd = os.open(f"{INPUT_DIR}/{name}", os.O_RDONLY | os.O_NONBLOCK)
        except OSError:                 # no permission (yet) or already gone
            return
        try:
            dev_name = fcntl.ioctl(fd, EVIOCGNAME, b"\0" * 256).split(b"\0")[0]
        except OSError:
            os.close(fd)
            return
        if DEVICE_NAME in dev_name:     # never listen to our own typing (or a passthrough copy)
            os.close(fd)
            return
        self._devices[name] = fd
        self._sel.register(fd, selectors.EVENT_READ, name)
        log.info("listening to %s (%s)", name, dev_name.decode(errors="replace"))

    def _remove(self, name: str) -> None:
        fd = self._devices.pop(name, None)
        if fd is not None:
            self._sel.unregister(fd)
            os.close(fd)
            log.info("stopped listening to %s (device gone)", name)

    def _loop(self, feed) -> None:
        while not self._stop.is_set():
            try:
                for key, _ in self._sel.select(timeout=0.5):
                    if key.data == "inotify":
                        self._on_folder_change()
                    else:
                        self._on_device_data(key, feed)
            except Exception:           # one bad event must never end hotkey listening
                log.exception("key listener error")

    def _on_folder_change(self) -> None:
        try:
            data = os.read(self._watch, 4096)
        except BlockingIOError:
            return
        for name in _inotify_names(data):
            self._add(name)             # permissions may arrive later: IN_ATTRIB fires again

    def _on_device_data(self, key, feed) -> None:
        try:
            data = os.read(key.fd, EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:                 # device unplugged
            self._remove(key.data)
            return
        for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _, _, etype, code, value = EVENT.unpack_from(data, off)
            if etype == EV_KEY and code in NAMES:
                feed(NAMES[code], value != 0)

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        for name in list(self._devices):
            self._remove(name)
        if self._watch is not None:
            os.close(self._watch)
        self._sel.close()


INOTIFY_EVENT = struct.Struct("iIII")   # struct inotify_event header: wd, mask, cookie, len


def _inotify_watch(folder: str):
    """An inotify fd that reports files created in (or changed in) folder, or None."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0 or libc.inotify_add_watch(fd, folder.encode(), IN_CREATE | IN_ATTRIB) < 0:
            raise OSError(ctypes.get_errno(), "inotify failed")
        return fd
    except (OSError, AttributeError) as e:
        log.warning("cannot watch %s for new keyboards (%s)", folder, e)
        return None


def _inotify_names(data: bytes):
    """File names inside a block of inotify events."""
    off = 0
    while off + INOTIFY_EVENT.size <= len(data):
        _, _, _, length = INOTIFY_EVENT.unpack_from(data, off)
        off += INOTIFY_EVENT.size
        yield data[off:off + length].split(b"\0")[0].decode(errors="replace")
        off += length
