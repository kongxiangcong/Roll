"""Install an isolated Python test command that also works across CLI subprocesses."""
import io
import os
from pathlib import Path
import sys
import zipfile


def install_python_command(path, source):
    if os.name != "nt":
        path.write_text(source, encoding="utf-8")
        path.chmod(0o700)
        return

    # Use the same console launcher format as pip-created Windows commands.
    import ensurepip
    import sysconfig

    launcher = {"win-amd64": "t64.exe", "win-arm64": "t64-arm.exe", "win32": "t32.exe"}[sysconfig.get_platform()]
    wheel, = (Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl")
    with zipfile.ZipFile(wheel) as pip:
        stub = pip.read("pip/_vendor/distlib/" + launcher)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as app:
        app.writestr("__main__.py", source)
    interpreter = f'#!"{sys.executable}" -X utf8\n'.encode()
    path.with_suffix(".exe").write_bytes(stub + interpreter + archive.getvalue())
