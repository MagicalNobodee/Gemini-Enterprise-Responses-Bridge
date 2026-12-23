"""Exercise the published Windows launcher without touching a user's running Bridge."""

import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sysconfig
import venv

import pytest


ROOT = Path(__file__).resolve().parent


def test_launcher_supports_documented_actions_and_checks_install_errors():
    script = (ROOT / "start.ps1").read_text(encoding="ascii")
    for action in ("start", "status", "stop"):
        assert f'"{action}"' in script
    for command in ("-m venv $VenvDir", "-m pip install -r requirements.txt", "extension_exporter.py"):
        following = script.split(command + "\n", 1)[1].lstrip()
        assert following.startswith("if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }")
    assert "active_slots_busy" in script
    assert "server_pid" in script


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows PowerShell and Windows TCP process discovery")
def test_windows_launcher_roundtrip(tmp_path):
    root = tmp_path / "本地 Bridge"
    root.mkdir()
    for pattern in ("*.py", "*.js", "*.html", "*.css", "start.ps1", "manifest.json", "requirements.txt"):
        for source in ROOT.glob(pattern):
            shutil.copyfile(source, root / source.name)

    # Reuse the test runner's installed dependencies, never the user's AppData venv.
    local_venv = root / ".venv"
    venv.EnvBuilder(with_pip=False).create(local_venv)
    requirements = root / "requirements.txt"
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    marker = local_venv / ".req.sha256"
    marker.write_text(digest, encoding="ascii")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
    env["PYTHONPATH"] = sysconfig.get_path("purelib")
    env["LOCALAPPDATA"] = str(tmp_path / "private-appdata")

    def launch(*args, expect_success=True):
        log = tmp_path / "launch.log"
        with log.open("wb") as stream:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(root / "start.ps1"), *args],
                cwd=tmp_path, env=env, timeout=60, stdin=subprocess.DEVNULL,
                stdout=stream, stderr=subprocess.STDOUT,
            )
        assert (result.returncode == 0) == expect_success, log.read_text("utf-8", errors="replace")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        (root / ".env").write_text(f'BRIDGE_PORT="{port}" # local\n', encoding="utf-8-sig")
        launch("-Action", "start", expect_success=False)
        assert listener.getsockname()[1] == port

    try:
        launch("-Action", "start")
        launch("-Action", "status", "-Port", str(port))
        assert (root / "extension" / "manifest.json").is_file()
    finally:
        launch("-Action", "stop")
    launch("-Status", expect_success=False)

    # No pip in this throwaway venv. A failed install must not cache a new hash.
    requirements.write_text("invalid requirement!!", encoding="ascii")
    launch("-ExportOnly", expect_success=False)
    assert marker.read_text(encoding="ascii") == digest
