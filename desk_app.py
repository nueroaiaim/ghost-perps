#!/usr/bin/env python3
"""Ghost Perps Desk - native desktop app.

Runs the local desk server bound to 127.0.0.1 and shows it in a native window
(pywebview). Your MFP API key stays in this machine's OS keychain and is only
ever used to open MFP's market-data websocket directly from here. It is never
sent to any server of ours, and never handled by a web page.

    python desk_app.py            open the desk in a native window
    python desk_app.py --port N   pin the local port (default: a free one)

Build a standalone app (.app on macOS, .exe on Windows):
    pip install -r requirements-desktop.txt
    python build_desk.py
See README-DESKTOP.md for the full build steps.
"""
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HOST = "127.0.0.1"
TITLE = "Ghost Perps Desk"


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((HOST, 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _port_up(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_until_up(port: int, timeout: float = 20.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if _port_up(port):
            return True
        time.sleep(0.2)
    return False


def start_desk_server(port: int | None = None) -> int:
    """Start the desk server on a daemon thread. Returns the bound port once it
    is accepting connections. Raises RuntimeError if it never comes up."""
    port = int(port or os.environ.get("GP_DESK_PORT") or _free_port())

    def _serve():
        from dryrun.server import run
        run(HOST, port)  # blocking; runs its own asyncio loop in this thread

    threading.Thread(target=_serve, args=(), daemon=True).start()
    if not _wait_until_up(port):
        raise RuntimeError("desk server did not start")
    return port


def main():
    port = None
    if "--port" in sys.argv:
        i = sys.argv.index("--port")
        if i + 1 < len(sys.argv):
            port = int(sys.argv[i + 1])
    port = start_desk_server(port)
    url = f"http://{HOST}:{port}/"

    try:
        import webview  # pywebview: native WKWebView (mac) / WebView2 (win) / GTK (linux)
    except ImportError:
        # No native webview backend bundled - fall back to the default browser,
        # but keep the key local (still only 127.0.0.1 + MFP).
        import webbrowser
        print(f"pywebview not available; opening {url} in your browser.")
        webbrowser.open(url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        return

    webview.create_window(TITLE, url, width=1280, height=860, min_size=(960, 640))
    webview.start()  # blocks on the main thread; returns when the window closes


if __name__ == "__main__":
    main()
