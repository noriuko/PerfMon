"""Global Windows hotkey listener for starting/stopping benchmark recordings in-game.

Uses user32.RegisterHotKey (with MOD_NOREPEAT) on a dedicated Win32 GetMessageW
message-loop thread so anti-cheat systems (e.g. Riot Vanguard) don't block it and
process shutdown cleanly posts WM_QUIT via PostThreadMessageW.
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication


WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
PM_NOREMOVE = 0x0000

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

_MODIFIER_MAP: Dict[str, Tuple[int, str]] = {
    "ctrl": (MOD_CONTROL, "Ctrl"),
    "control": (MOD_CONTROL, "Ctrl"),
    "alt": (MOD_ALT, "Alt"),
    "shift": (MOD_SHIFT, "Shift"),
    "win": (MOD_WIN, "Win"),
    "super": (MOD_WIN, "Win"),
}

_MOD_ORDER = (
    (MOD_CONTROL, "Ctrl"),
    (MOD_ALT, "Alt"),
    (MOD_SHIFT, "Shift"),
    (MOD_WIN, "Win"),
)

# Standalone keys allowed without a modifier (function & special keys)
_STANDALONE_VK: Dict[str, Tuple[int, str]] = {
    **{f"f{i}": (0x6F + i, f"F{i}") for i in range(1, 13)},
    "insert": (0x2D, "Insert"),
    "ins": (0x2D, "Insert"),
    "pause": (0x13, "Pause"),
    "scrolllock": (0x91, "ScrollLock"),
    "scroll": (0x91, "ScrollLock"),
}

_KEY_MAP: Dict[str, Tuple[int, str]] = {
    **_STANDALONE_VK,
    **{chr(c).lower(): (c, chr(c)) for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): (0x30 + d, str(d)) for d in range(0, 10)},
    **{f"num{d}": (0x60 + d, f"Num{d}") for d in range(0, 10)},
    "delete": (0x2E, "Delete"),
    "del": (0x2E, "Delete"),
    "home": (0x24, "Home"),
    "end": (0x23, "End"),
    "pageup": (0x21, "PageUp"),
    "pgup": (0x21, "PageUp"),
    "pagedown": (0x22, "PageDown"),
    "pgdn": (0x22, "PageDown"),
}

_NEXT_HOTKEY_ID = 0x504D


def _alloc_hotkey_id() -> int:
    global _NEXT_HOTKEY_ID
    hid = _NEXT_HOTKEY_ID
    _NEXT_HOTKEY_ID += 1
    return hid


def play_recording_audio_cue(started: bool) -> None:
    """Play a short, non-blocking audio cue on recording start or stop."""
    if os.name != "nt":
        return

    def _worker() -> None:
        try:
            import winsound

            try:
                if started:
                    winsound.Beep(880, 65)
                    winsound.Beep(1175, 80)
                else:
                    winsound.Beep(740, 65)
                    winsound.Beep(523, 95)
            except Exception:
                alias = "SystemAsterisk" if started else "SystemExclamation"
                winsound.PlaySound(alias, winsound.SND_ALIAS | winsound.SND_ASYNC)
        except Exception:
            pass

    threading.Thread(target=_worker, name="PerfMonAudioCue", daemon=True).start()


def parse_hotkey_string(hotkey: str) -> Optional[Tuple[int, int, str]]:
    """Parse a hotkey string (e.g. 'Ctrl+Alt+F10') into (mods_mask, vk_code, canonical).

    Returns None when disabled ('', 'Off', 'None', 'Disabled').
    Raises ValueError on invalid syntax or bare typing keys.
    """
    raw = (hotkey or "").strip()
    if not raw or raw.lower() in ("off", "none", "disabled"):
        return None

    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return None

    mods = 0
    key_info: Optional[Tuple[int, str, bool]] = None  # (vk, canonical_key, is_standalone_ok)

    for tok in parts:
        low = tok.lower()
        if low in _MODIFIER_MAP:
            mod_bit, _ = _MODIFIER_MAP[low]
            mods |= mod_bit
        elif low in _KEY_MAP:
            if key_info is not None:
                raise ValueError(
                    f"Multiple main keys in hotkey '{raw}' — use one key with modifiers (e.g. Ctrl+Alt+F10)."
                )
            vk, canon_key = _KEY_MAP[low]
            key_info = (vk, canon_key, low in _STANDALONE_VK)
        else:
            raise ValueError(
                f"Unknown key '{tok}' in hotkey '{raw}'. Try combos like Ctrl+Alt+F10, Ctrl+Shift+F9, F9, or Off."
            )

    if key_info is None:
        raise ValueError(f"Hotkey '{raw}' is missing a main key (e.g. Ctrl+Alt+F10 or F9).")

    vk, canon_key, standalone_ok = key_info
    if mods == 0 and not standalone_ok:
        raise ValueError(
            f"Key '{canon_key}' needs a modifier (e.g. Ctrl+{canon_key} or Alt+{canon_key}) so normal typing isn't blocked."
        )

    canon_parts: List[str] = [label for bit, label in _MOD_ORDER if mods & bit]
    canon_parts.append(canon_key)
    return mods, vk, "+".join(canon_parts)


class _HotkeySignalBridge(QObject):
    triggered = Signal()


def _create_win32_libs() -> Tuple[Optional[Any], Optional[Any]]:
    if os.name != "nt":
        return None, None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    return user32, kernel32


class GlobalHotkeyManager:
    """Registers a global Win32 hotkey on a dedicated GetMessageW loop thread."""

    def __init__(self, app: QApplication, on_triggered: Callable[[], None]) -> None:
        self._app = app
        self._bridge = _HotkeySignalBridge(app)
        self._bridge.triggered.connect(on_triggered, Qt.ConnectionType.QueuedConnection)
        self._hotkey_id = _alloc_hotkey_id()
        self.active: bool = False
        self.registered_hotkey: str = ""
        self.status_text: str = "Hotkey disabled"
        self.status_is_warn: bool = False
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._user32, self._kernel32 = _create_win32_libs()

    def register(self, hotkey_str: str) -> Tuple[bool, str]:
        self.unregister()

        try:
            parsed = parse_hotkey_string(hotkey_str)
        except ValueError as exc:
            self.status_text = str(exc)
            self.status_is_warn = True
            return False, self.status_text

        if parsed is None:
            self.active = False
            self.registered_hotkey = ""
            self.status_text = "Hotkey disabled"
            self.status_is_warn = False
            return True, self.status_text

        mods, vk, canonical = parsed
        if self._user32 is None or self._kernel32 is None:
            self.status_text = "Global hotkeys are only supported on Windows"
            self.status_is_warn = True
            return False, self.status_text

        ready_ev = threading.Event()
        cancel_ev = threading.Event()
        reg_state: Dict[str, Any] = {"ok": False, "err": 0, "tid": 0}

        t = threading.Thread(
            target=self._message_loop,
            args=(mods, vk, ready_ev, cancel_ev, reg_state),
            name="PerfMonHotkeyLoop",
            daemon=True,
        )
        t.start()
        ready_ev.wait(timeout=2.0)

        if reg_state["ok"]:
            self._thread = t
            self._thread_id = int(reg_state["tid"])
            self.active = True
            self.registered_hotkey = canonical
            self.status_text = f"Global hotkey active: {canonical}"
            self.status_is_warn = False
            return True, self.status_text

        cancel_ev.set()
        if reg_state["tid"] and self._user32 is not None:
            try:
                self._user32.PostThreadMessageW(int(reg_state["tid"]), WM_QUIT, 0, 0)
            except Exception:
                pass
        t.join(timeout=1.0)
        err = int(reg_state["err"])
        if err == ERROR_HOTKEY_ALREADY_REGISTERED:
            self.status_text = f"{canonical} is already in use by another app — choose another combo"
        else:
            self.status_text = f"Could not register {canonical} (Win32 error {err})"
        self.status_is_warn = True
        return False, self.status_text

    def _message_loop(
        self,
        mods: int,
        vk: int,
        ready_ev: threading.Event,
        cancel_ev: threading.Event,
        reg_state: Dict[str, Any],
    ) -> None:
        user32 = self._user32
        kernel32 = self._kernel32
        if user32 is None or kernel32 is None:
            ready_ev.set()
            return

        if cancel_ev.is_set():
            ready_ev.set()
            return

        msg = wintypes.MSG()
        tid = int(kernel32.GetCurrentThreadId())
        # Ensure this thread has a Win32 message queue before RegisterHotKey or PostThreadMessageW
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

        if cancel_ev.is_set():
            ready_ev.set()
            return

        ctypes.set_last_error(0)
        ok = bool(user32.RegisterHotKey(None, self._hotkey_id, mods | MOD_NOREPEAT, vk))
        reg_state["tid"] = tid
        reg_state["ok"] = ok and not cancel_ev.is_set()
        reg_state["err"] = 0 if ok else ctypes.get_last_error()
        ready_ev.set()

        if not ok or cancel_ev.is_set():
            if ok:
                try:
                    user32.UnregisterHotKey(None, self._hotkey_id)
                except Exception:
                    pass
            return

        try:
            while True:
                ret = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret <= 0:  # 0 = WM_QUIT, -1 = Win32 error
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) == self._hotkey_id:
                    self._bridge.triggered.emit()
        finally:
            try:
                user32.UnregisterHotKey(None, self._hotkey_id)
            except Exception:
                pass

    def unregister(self) -> None:
        thread = self._thread
        tid = self._thread_id
        self._thread = None
        self._thread_id = 0
        self.active = False
        self.registered_hotkey = ""

        if thread is not None:
            if tid and self._user32 is not None:
                try:
                    self._user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
                except Exception:
                    pass
            thread.join(timeout=2.0)
