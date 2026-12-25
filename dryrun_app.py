#!/usr/bin/env python3
"""Dry Run launcher.

  python dryrun_app.py            run the server and open the app window
  python dryrun_app.py run        run the server only (open a browser yourself)
  python dryrun_app.py check      verify the stored key by pulling one live day
  options: --port 8789  --browser edge|chrome|none
"""
import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HOST = "127.0.0.1"
PORT = 8789


def _find_browser(pref: str):
    cands = []
    if pref in ("edge", None, "auto"):
        cands += ["msedge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    if pref in ("chrome", None, "auto"):
        cands += ["chrome", "google-chrome",
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"]
    for c in cands:
        p = shutil.which(c) if "\\" not in c else (c if __import__("os").path.exists(c) else None)
        if p:
            return p
    return None


def _open_window(url: str, browser: str):
    if browser == "none":
        print("Open", url, "in your browser."); return
    exe = _find_browser(browser)
    time.sleep(1.2)
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}", "--window-size=1200,820"])
            return
        except Exception:
            pass
    import webbrowser
    webbrowser.open(url)


def cmd_check(port):
    """Probe the live connection with the stored key and print what MFP's API
    returns — the market-list shape, a sample market's fields, and whether each
    market resolves. Paste this output to get live matching finalised."""
    import json
    from dryrun.mfp import KeyStore, rest_for_key
    from dryrun.live import WSFeed
    from dryrun.account import MARKETS
    ks = KeyStore()
    if not ks.has_key():
        print("No key stored. Open the app, pick Live, paste your key, then run this again.")
        return 1
    key = ks.get()
    feed = WSFeed(rest_for_key(key), key)
    print(f"Host: {feed.rest}")
    print(f"Key prefix: {key[:8]}…\n")
    for mkt in ("NAS100", "BTC"):
        try:
            rep = asyncio.run(feed.diagnose(MARKETS[mkt]))
        except Exception as e:
            print(f"[{mkt}] crashed: {type(e).__name__}: {e}")
            continue
        print(f"=== {mkt} ===")
        print(json.dumps(rep, indent=2, default=str))
        print()
        feed._markets = None  # re-fetch per market so the first error is visible
    print("Copy everything above and send it back to finalise live matching.")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", nargs="?", default="app", choices=["app", "run", "check"])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--browser", default="auto", choices=["auto", "edge", "chrome", "none"])
    args = ap.parse_args()

    if args.command == "check":
        sys.exit(cmd_check(args.port))

    from dryrun.server import run
    if args.command == "app":
        threading.Thread(target=_open_window,
                         args=(f"http://{HOST}:{args.port}/", args.browser),
                         daemon=True).start()
    run(HOST, args.port)


if __name__ == "__main__":
    main()
