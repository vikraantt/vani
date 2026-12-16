"""वाणी desktop sidebar: an always-on-top window docked to the right edge of the
screen, excluded from screen capture so Teams screen share / recordings don't
show it (Windows 10 2004+ WDA_EXCLUDEFROMCAPTURE).

Run:  python -m app.overlay   (starts the server too if it isn't running)
"""
import ctypes
import json
import sys
import threading
import time

import httpx
import uvicorn
import webview

from .config import DATA_DIR, PORT

TITLE = "वाणी - A SEO Call Assistant"
WIDTH = 440
WDA_NONE, WDA_EXCLUDEFROMCAPTURE = 0x00, 0x11
user32 = ctypes.windll.user32
user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
user32.GetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]


def server_up() -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{PORT}/api/state", timeout=1).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def start_server():
    from .server import app
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(300):
        if server.started:
            return server
        time.sleep(0.1)
    raise RuntimeError("server did not start")


class _Win:
    """Native window state. Kept OUT of the js_api object: pywebview walks every public
    attribute of js_api, and following the WinForms window freezes the UI."""
    window = None
    hwnd: int | None = None
    hidden = True
    on_top = True
    supported = True


def _hwnd() -> ctypes.c_void_p:
    return ctypes.c_void_p(_Win.hwnd)


def _apply_affinity():
    try:
        h = _hwnd()
        ok = bool(user32.SetWindowDisplayAffinity(h, WDA_EXCLUDEFROMCAPTURE if _Win.hidden else WDA_NONE))
        val = ctypes.c_uint()
        user32.GetWindowDisplayAffinity(h, ctypes.byref(val))
        _Win.supported = ok
        print(f"[overlay] display affinity set={ok} now=0x{val.value:02x}", flush=True)
    except Exception as e:  # noqa: BLE001
        _Win.supported = False
        print(f"[overlay] affinity error: {e}", flush=True)


ICON_FILE = DATA_DIR.parent / "app" / "static" / "favicon.ico"
user32.LoadImageW.restype = ctypes.c_void_p
user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]


def _set_icon(hwnd: int):
    """Vani logo in the title bar and taskbar (pywebview otherwise shows Python's icon)."""
    try:
        if not ICON_FILE.exists():
            return
        for which, size in ((0, user32.GetSystemMetrics(49)), (1, user32.GetSystemMetrics(11))):  # small, big
            h = user32.LoadImageW(None, str(ICON_FILE), 1, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                user32.SendMessageW(ctypes.c_void_p(hwnd), 0x80, ctypes.c_void_p(which), ctypes.c_void_p(h))  # WM_SETICON
    except Exception as e:  # noqa: BLE001
        print(f"[overlay] icon error: {e}", flush=True)


def _on_shown():
    _Win.hwnd = _Win.window.native.Handle.ToInt64()  # read once, on pywebview's own event
    _apply_affinity()
    _set_icon(_Win.hwnd)


class _Mini:
    """Mini Vani: a small always-on-top window with only suggested questions + answers.
    While it is open the main sidebar is hidden; closing Mini brings the sidebar back."""
    window = None
    hwnd: int | None = None
    lock = threading.Lock()


MINI_W, MINI_H = 340, 460
MINI_POS = DATA_DIR / "mini_window.json"


def _mini_geometry() -> dict:
    screen = webview.screens[0]
    g = {"width": MINI_W, "height": MINI_H, "x": screen.width - MINI_W - 16, "y": screen.height - MINI_H - 60}
    try:
        s = json.loads(MINI_POS.read_text(encoding="utf-8"))
        w, h = int(s["width"]), int(s["height"])
        x, y = int(s["x"]), int(s["y"])
        if 260 <= w <= 900 and 300 <= h <= 1400 and -50 < x < screen.width - 80 and -20 < y < screen.height - 80:
            g = {"width": w, "height": h, "x": x, "y": y}   # where the user left it last time
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return g


def _mini_shown():
    try:
        _Mini.hwnd = _Mini.window.native.Handle.ToInt64()
        user32.SetWindowDisplayAffinity(ctypes.c_void_p(_Mini.hwnd),
                                        WDA_EXCLUDEFROMCAPTURE if _Win.hidden else WDA_NONE)
        _set_icon(_Mini.hwnd)
    except Exception as e:  # noqa: BLE001
        print(f"[overlay] mini affinity error: {e}", flush=True)


def _mini_closing():
    w = _Mini.window
    try:
        MINI_POS.write_text(json.dumps({"x": w.x, "y": w.y, "width": w.width, "height": w.height}), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _mini_closed():
    with _Mini.lock:
        _Mini.window, _Mini.hwnd = None, None
    try:
        _Win.window.show()  # main sidebar comes back exactly as it was
    except Exception as e:  # noqa: BLE001
        print(f"[overlay] could not show main window: {e}", flush=True)


class MiniApi:
    """window.pywebview.api.* inside Mini Vani."""

    def close_mini(self):
        w = _Mini.window
        if w:
            threading.Thread(target=w.destroy, daemon=True).start()
        return True


class Api:
    """Exposed to the page as window.pywebview.api.* (methods only, no attributes)."""

    def open_mini(self):
        with _Mini.lock:
            if _Mini.window:
                try:
                    _Mini.window.show(); _Mini.window.restore()
                except Exception:  # noqa: BLE001
                    pass
                return {"mini": True}
            g = _mini_geometry()
            w = webview.create_window(
                "Mini Vani", f"http://127.0.0.1:{PORT}/mini?v={int(time.time())}", js_api=MiniApi(),
                width=g["width"], height=g["height"], x=g["x"], y=g["y"],
                on_top=True, min_size=(260, 300), background_color="#ffffff", text_select=True,
            )
            _Mini.window = w
            w.events.shown += _mini_shown
            w.events.closing += _mini_closing
            w.events.closed += _mini_closed
        try:
            _Win.window.hide()  # keep only Mini Vani on screen
        except Exception as e:  # noqa: BLE001
            print(f"[overlay] could not hide main window: {e}", flush=True)
        return {"mini": True}

    def status(self):
        return {"hidden": _Win.hidden, "on_top": _Win.on_top, "supported": _Win.supported}

    def set_hidden(self, hidden):
        _Win.hidden = bool(hidden)
        _apply_affinity()
        if _Mini.hwnd:
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(_Mini.hwnd),
                                            WDA_EXCLUDEFROMCAPTURE if _Win.hidden else WDA_NONE)
        return self.status()

    def set_on_top(self, on_top):
        _Win.on_top = bool(on_top)
        flag = ctypes.c_void_p(-1 if _Win.on_top else -2)  # HWND_TOPMOST / HWND_NOTOPMOST
        user32.SetWindowPos(_hwnd(), flag, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # NOSIZE|NOMOVE|NOACTIVATE
        return self.status()


def main():
    try:  # own taskbar identity, so Windows shows Vani's icon instead of grouping it under Python
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Opositive.Vani.SidebarApp")
    except Exception:  # noqa: BLE001
        pass
    if not server_up():
        print("[overlay] starting server…", flush=True)
        start_server()
    screen = webview.screens[0]
    height = max(500, screen.height - 50)  # leave room for the taskbar
    win = webview.create_window(
        TITLE, f"http://127.0.0.1:{PORT}/?sidebar=1&v={int(time.time())}", js_api=Api(),
        width=WIDTH, height=height, x=screen.width - WIDTH, y=0,
        on_top=True, min_size=(340, 420), background_color="#0f1115", text_select=True,
    )
    _Win.window = win
    win.events.shown += _on_shown
    webview.start(private_mode=False)
    sys.exit(0)


if __name__ == "__main__":
    main()
