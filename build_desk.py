"""Build a standalone Ghost Perps Desk app with PyInstaller.

    pip install -r requirements-desktop.txt
    python build_desk.py

Output:
    macOS   -> dist/Ghost Perps Desk.app   (double-click; drag to Applications)
    Windows -> dist/Ghost Perps Desk/Ghost Perps Desk.exe
    Linux   -> dist/Ghost Perps Desk/Ghost Perps Desk

PyInstaller only builds for the OS you run it on. Build the Mac app on a Mac and
the Windows exe on Windows. The key is read at runtime from the OS keychain, so
it is never baked into the build.
"""
import os
import sys

import PyInstaller.__main__ as p

SEP = os.pathsep  # ';' on Windows, ':' on macOS/Linux

args = [
    "desk_app.py",
    "--name", "Ghost Perps Desk",
    "--noconfirm", "--clean",
    "--windowed",                         # native window, no console; .app on macOS
    "--add-data", f"web{SEP}web",         # bundle the UI
    "--collect-all", "webview",           # pywebview + its platform backend
    "--collect-submodules", "keyring",    # keyring loads backends as plugins
    "--collect-submodules", "dryrun",
    "--hidden-import", "pkg_resources",
]

if sys.platform == "darwin":
    args += ["--osx-bundle-identifier", "com.ghostperps.desk"]

if os.path.exists(os.path.join("web", "favicon.svg")):
    # optional: an .icns (mac) / .ico (win) icon if you add one later
    for ic in ("desk.icns", "desk.ico"):
        if os.path.exists(ic):
            args += ["--icon", ic]
            break

print("Running PyInstaller:\n  " + " ".join(args) + "\n")
p.run(args)
print("\nDone. See the dist/ folder.")
