"""Build a one-folder Windows executable with PyInstaller (optional).
    py -m pip install pyinstaller
    py build_standalone.py
Produces dist/DryRun/ with web/ bundled. The app still reads the key from
Windows Credential Manager at runtime.
"""
import PyInstaller.__main__ as p
p.run([
    "dryrun_app.py", "--name", "DryRun", "--noconsole", "--noconfirm",
    "--add-data", "web;web",
])
