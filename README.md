# Ghost Perps Desk — desktop app

The **desk** (the live trading / paper-trading tool) packaged as a native
desktop app, so your MFP API key never goes near a web host.

## Why a desktop app

MFP's rule is that your API key must not be put into anything built on the web.
The desk uses your *own* key to open MFP's market-data websocket. Even as a local
web server that was arguably fine, but a native desktop app removes all doubt:

- The key is stored in **this machine's OS keychain** (Keychain on macOS, Credential
  Manager on Windows) via `keyring`. It is **never written to disk** by the app and
  **never sent to any server of ours**.
- The app runs its own server bound to **127.0.0.1 only** and shows it in a **native
  window** (pywebview) — not a browser, not a hosted page.
- The key is used for exactly one thing: opening MFP's market-data websocket
  **directly from your machine**.

The **competitions** app is separate and stays on the web — it never asks for or
touches a key (email/password login, recorded price data). Only the desk needs to
be native.

## Run from source

```bash
pip install -r requirements-desktop.txt
python desk_app.py
```

A native window opens on a free local port. First run: pick **Live**, paste your
MFP key once — it goes straight into the OS keychain.

If no native webview backend is present, it falls back to opening your default
browser (still 127.0.0.1 + your keychain; nothing changes about key handling).

## Build a standalone app

PyInstaller builds **only for the OS you run it on** — build the Mac app on a Mac,
the Windows exe on Windows.

```bash
pip install -r requirements-desktop.txt
python build_desk.py
```

Output:

| OS | Result |
|----|--------|
| macOS | `dist/Ghost Perps Desk.app` — double-click, or drag to Applications |
| Windows | `dist/Ghost Perps Desk/Ghost Perps Desk.exe` |
| Linux | `dist/Ghost Perps Desk/Ghost Perps Desk` |

The key is read at runtime from the keychain, so it is never baked into the build.

### Platform notes
- **Windows** uses the WebView2 runtime (preinstalled on Windows 10/11). pywebview
  pulls it in; if a machine lacks it, install Microsoft's "Evergreen" WebView2.
- **macOS** uses WKWebView via pyobjc (installed with `pywebview`). The first launch
  of an unsigned `.app` needs right-click → Open (or `xattr -dr com.apple.quarantine
  "Ghost Perps Desk.app"`). For distribution, sign + notarize with your Apple ID.
- **Linux** uses the GTK (or Qt) backend — `pip install pywebview[gtk]` or `[qt]`.

## Where your data lives

- **Key:** OS keychain (not in the app, not on our servers).
- **Journal / accounts / playbooks:** `~/Dry Run/` (macOS/Linux) or
  `%APPDATA%\Dry Run\` (Windows).

## Files

- `desk_app.py` — native launcher (starts the local server, opens the window)
- `build_desk.py` — one-command PyInstaller build
- `requirements-desktop.txt` — desk runtime + pywebview + pyinstaller
- `dryrun/`, `web/` — the desk engine and UI
