"""Windows compatibility of optional background services."""

import json
import sys

import gateway_restart_daemon as daemon
import tunnel_manager as tunnels


def test_windows_does_not_attempt_launchd_or_reload(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "fcntl", None)
    lock = tmp_path / "daemon.lock"
    state = tmp_path / "status.json"
    for args in ([], ["--spawn"], ["--status"]):
        assert daemon.main([*args, "--lock-path", str(lock), "--state-path", str(state)]) == 2
        assert "stop.bat followed by start.bat" in capsys.readouterr().err
    assert daemon.spawn_detached_daemon([], lock, state) == 2
    assert not lock.exists()
    assert not daemon.is_launchd_service_loaded("local.test")
    assert daemon.restart_launchd_service("local.test")[0] is False

    def unexpected(*args, **kwargs):
        raise AssertionError("unsupported backend must exit before contacting a gateway")

    worker = daemon.GatewayRestartDaemon(
        log_path=tmp_path / "daemon.log", state_path=state,
        fetch_fn=unexpected, export_bundle_fn=unexpected,
    )
    assert worker.run_once() == 2
    assert not state.exists()


def test_tunnel_recovers_powershell_utf8_state(tmp_path, monkeypatch):
    state = tmp_path / "隧道 状态.json"
    state.write_text(json.dumps({
        "pid": 123, "target_port": 8111, "active_url": "https://example.trycloudflare.com",
    }), encoding="utf-8-sig")
    monkeypatch.setattr(tunnels, "_is_cloudflared_pid_alive", lambda pid: pid == 123)
    tunnel = tunnels.PublicTunnelManager(target_port=8111, state_path=state)
    assert tunnel._pid == 123
    assert tunnel._active_url == "https://example.trycloudflare.com"
