#!/usr/bin/env python3
"""Drain-and-restart daemon for Gemini Enterprise Bridge.

Watches all active local Bridge gateway instances via `/api/status`, waits until
EVERY gateway session (in-flight requests, queued requests, busy worker slots,
active Codex sessions including inter-turn tool execution windows, and live
distribution tasks) has completely finished across a sustained quiet window,
then reloads connected Chrome extensions and restarts the LaunchAgent gateway
service(s) cleanly.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_LAUNCHD_REQUIRED = (
    "Gateway restart daemon requires macOS launchd. "
    "On Windows, wait for idle, then run stop.bat followed by start.bat."
)

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_LOG_DIR = REPO_ROOT.parent / "logs"
DEFAULT_LOG_PATH = DEFAULT_LOG_DIR / "gateway-restart-daemon.log"
DEFAULT_LOCK_PATH = DEFAULT_LOG_DIR / "gateway-restart-daemon.lock"
DEFAULT_STATE_PATH = DEFAULT_LOG_DIR / "gateway-restart-daemon-status.json"


@dataclasses.dataclass(frozen=True)
class GatewayTarget:
    name: str
    base_url: str
    launchd_label: str
    required: bool = True
    api_key: str = ""


DEFAULT_TARGETS: Tuple[GatewayTarget, ...] = (
    GatewayTarget(
        name="primary-8000",
        base_url="http://127.0.0.1:8000",
        launchd_label="local.gemini-enterprise-bridge",
        required=True,
    ),
    GatewayTarget(
        name="u3320343-8001",
        base_url="http://127.0.0.1:8001",
        launchd_label="local.gemini-enterprise-bridge.u3320343",
        required=False,
    ),
)


def evaluate_gateway_idle(
    status_payload: Optional[Dict[str, Any]],
    now_ts: Optional[float] = None,
) -> Tuple[bool, List[str]]:
    """Return `(is_idle, active_reasons)` from a `/api/status` JSON payload."""
    ts = time.time() if now_ts is None else float(now_ts)
    if not isinstance(status_payload, dict) or status_payload.get("status") != "ok":
        return False, ["status_not_ok"]

    reasons: List[str] = []
    hub = status_payload.get("hub")
    if not isinstance(hub, dict):
        return False, ["missing_hub_snapshot"]

    in_flight = int(hub.get("in_flight_requests") or 0)
    if in_flight > 0:
        reasons.append(f"in_flight_requests={in_flight}")

    queued = int(hub.get("queued_requests") or 0)
    if queued > 0:
        reasons.append(f"queued_requests={queued}")

    busy_slots = int(hub.get("active_slots_busy") or 0)
    if busy_slots > 0:
        reasons.append(f"active_slots_busy={busy_slots}")

    working_slots = int(hub.get("working_slots") or 0)
    if working_slots > 0:
        reasons.append(f"working_slots={working_slots}")

    for slot in hub.get("worker_slots") or []:
        if not isinstance(slot, dict):
            continue
        skey = str(slot.get("slot_key") or slot.get("tab_id") or "?")
        if slot.get("busy") or slot.get("in_flight_request_id"):
            reasons.append(f"slot_busy:{skey}")
        waiting_cnt = int(slot.get("waiting_count") or 0)
        if waiting_cnt > 0:
            reasons.append(f"slot_waiting:{skey}={waiting_cnt}")
        pending_until = float(slot.get("pending_tool_call_until") or 0.0)
        if pending_until > ts:
            reasons.append(f"slot_pending_tool:{skey}({pending_until - ts:.1f}s)")

    ctx_mon = status_payload.get("context_monitor")
    if isinstance(ctx_mon, dict):
        working_sessions = int(ctx_mon.get("working_session_count") or 0)
        if working_sessions > 0:
            reasons.append(f"working_session_count={working_sessions}")
        for cslot in ctx_mon.get("slots") or []:
            if not isinstance(cslot, dict):
                continue
            label = str(cslot.get("tab_id") or cslot.get("slot_key") or "?")
            if cslot.get("busy"):
                reasons.append(f"ctx_slot_busy:{label}")
            if cslot.get("session_active"):
                phase = str(cslot.get("activity_phase") or "active")
                sid = str(cslot.get("session_id") or "")[:12]
                reasons.append(f"session_active:{label}:{sid or phase}")
            cwait = int(cslot.get("waiting_count") or 0)
            if cwait > 0:
                reasons.append(f"ctx_slot_waiting:{label}={cwait}")

    dist = status_payload.get("distribution")
    if isinstance(dist, dict):
        live_tasks = dist.get("live_tasks") or []
        if isinstance(live_tasks, list) and len(live_tasks) > 0:
            reasons.append(f"distribution_live_tasks={len(live_tasks)}")
        dist_inflight = int(dist.get("in_flight_total") or 0)
        if dist_inflight > 0:
            reasons.append(f"distribution_in_flight={dist_inflight}")

    return (len(reasons) == 0), reasons


def fetch_json(
    url: str,
    method: str = "GET",
    api_key: str = "",
    timeout: float = 5.0,
) -> Tuple[Optional[int], Optional[Dict[str, Any]], Optional[str]]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = b"{}" if method.upper() == "POST" else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(resp.status), (parsed if isinstance(parsed, dict) else {}), None
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return int(exc.code), None, f"HTTP {exc.code}: {raw_err}"
    except Exception as exc:
        return None, None, str(exc)


def is_launchd_service_loaded(label: str) -> bool:
    if sys.platform != "darwin":
        return False
    uid = os.getuid()
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def restart_launchd_service(label: str) -> Tuple[bool, str]:
    if sys.platform != "darwin":
        return False, _LAUNCHD_REQUIRED
    uid = os.getuid()
    domain_target = f"gui/{uid}/{label}"
    proc = subprocess.run(
        ["launchctl", "kickstart", "-k", domain_target],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return True, f"kickstarted {domain_target}"
    detail = (proc.stderr or proc.stdout or "").strip()
    return False, f"kickstart failed ({proc.returncode}): {detail}"


class GatewayRestartDaemon:
    def __init__(
        self,
        targets: Sequence[GatewayTarget] = DEFAULT_TARGETS,
        poll_interval: float = 3.0,
        quiet_checks: int = 6,
        max_wait_seconds: float = 0.0,
        log_path: Path = DEFAULT_LOG_PATH,
        state_path: Path = DEFAULT_STATE_PATH,
        fetch_fn: Callable[..., Tuple[Optional[int], Optional[Dict[str, Any]], Optional[str]]] = fetch_json,
        restart_fn: Callable[[str], Tuple[bool, str]] = restart_launchd_service,
        service_loaded_fn: Callable[[str], bool] = is_launchd_service_loaded,
        sleep_fn: Callable[[float], None] = time.sleep,
        export_bundle_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.targets = list(targets)
        self.poll_interval = max(0.5, float(poll_interval))
        self.quiet_checks = max(1, int(quiet_checks))
        self.max_wait_seconds = max(0.0, float(max_wait_seconds))
        self.log_path = log_path
        self.state_path = state_path
        self.fetch_fn = fetch_fn
        self.restart_fn = restart_fn
        self.service_loaded_fn = service_loaded_fn
        self.sleep_fn = sleep_fn
        self.export_bundle_fn = export_bundle_fn
        self._stop_requested = False

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True

    def _log(self, message: str) -> None:
        ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts_str}] [pid={os.getpid()}] {message}"
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    def _write_state(self, payload: Dict[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            enriched = {
                "pid": os.getpid(),
                "updated_at": int(time.time()),
                "updated_at_iso": datetime.now().isoformat(timespec="seconds"),
                **payload,
            }
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(enriched, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:
            pass

    def inspect_all_targets(self) -> Tuple[bool, Dict[str, List[str]], List[GatewayTarget]]:
        all_idle = True
        reasons_by_target: Dict[str, List[str]] = {}
        active_targets: List[GatewayTarget] = []
        now_ts = time.time()

        for target in self.targets:
            code, data, err = self.fetch_fn(
                f"{target.base_url}/api/status",
                method="GET",
                api_key=target.api_key,
                timeout=5.0,
            )
            if code == 200 and isinstance(data, dict):
                active_targets.append(target)
                idle, reasons = evaluate_gateway_idle(data, now_ts=now_ts)
                reasons_by_target[target.name] = reasons
                if not idle:
                    all_idle = False
            else:
                if target.required or self.service_loaded_fn(target.launchd_label):
                    active_targets.append(target)
                    all_idle = False
                    reasons_by_target[target.name] = [f"unreachable({err or code})"]

        if not active_targets:
            all_idle = False
            reasons_by_target["gateway"] = ["no_reachable_gateway_targets"]

        return all_idle, reasons_by_target, active_targets

    def wait_for_target_healthy(self, target: GatewayTarget, timeout_sec: float = 30.0) -> bool:
        deadline = time.monotonic() + max(2.0, timeout_sec)
        while time.monotonic() < deadline and not self._stop_requested:
            code, data, _ = self.fetch_fn(
                f"{target.base_url}/api/status",
                method="GET",
                api_key=target.api_key,
                timeout=3.0,
            )
            if code == 200 and isinstance(data, dict) and data.get("status") == "ok":
                return True
            self.sleep_fn(0.8)
        return False

    def run_once(self) -> int:
        if self.restart_fn is restart_launchd_service and sys.platform != "darwin":
            # Never reload a live extension if the configured restart cannot run.
            self._log(_LAUNCHD_REQUIRED)
            return 2
        started_mono = time.monotonic()
        consecutive_idle = 0
        last_summary = ""
        self._log(
            f"守护进程已启动：等待全部网关会话结束（轮询间隔 {self.poll_interval:.1f}s，连续空闲确认 {self.quiet_checks} 次）"
        )
        self._write_state(
            {
                "phase": "waiting_for_drain",
                "consecutive_idle": 0,
                "required_quiet_checks": self.quiet_checks,
                "poll_interval_sec": self.poll_interval,
            }
        )

        while not self._stop_requested:
            if self.max_wait_seconds > 0 and (time.monotonic() - started_mono) > self.max_wait_seconds:
                self._log("超过最大等待时限，守护进程安全退出（未重启网关）。")
                self._write_state({"phase": "timeout_aborted"})
                return 2

            all_idle, reasons_map, active_targets = self.inspect_all_targets()
            if all_idle:
                consecutive_idle += 1
                summary = f"idle ({consecutive_idle}/{self.quiet_checks})"
                if summary != last_summary:
                    self._log(f"检测到全部网关空闲：{consecutive_idle}/{self.quiet_checks}")
                    last_summary = summary
                self._write_state(
                    {
                        "phase": "quiet_window_confirming",
                        "consecutive_idle": consecutive_idle,
                        "required_quiet_checks": self.quiet_checks,
                        "active_targets": [t.name for t in active_targets],
                        "blocking_reasons": {},
                    }
                )
            else:
                if consecutive_idle > 0:
                    self._log(f"静默窗口内检测到新活动，重置空闲计数：{reasons_map}")
                consecutive_idle = 0
                non_empty = {k: v for k, v in reasons_map.items() if v}
                summary = json.dumps(non_empty, ensure_ascii=False, sort_keys=True)
                if summary != last_summary:
                    self._log(f"仍有活跃网关会话，继续等待排空：{summary}")
                    last_summary = summary
                self._write_state(
                    {
                        "phase": "waiting_for_drain",
                        "consecutive_idle": 0,
                        "required_quiet_checks": self.quiet_checks,
                        "active_targets": [t.name for t in active_targets],
                        "blocking_reasons": non_empty,
                    }
                )

            if consecutive_idle >= self.quiet_checks:
                # Export latest extension assets if available
                if self.export_bundle_fn is not None:
                    try:
                        self.export_bundle_fn()
                    except Exception as exc:
                        self._log(f"导出扩展目录提示：{exc}")

                # Trigger idle Chrome extension reload before restarting backend WS
                reloaded_targets: List[str] = []
                for target in active_targets:
                    code, rdata, rerr = self.fetch_fn(
                        f"{target.base_url}/api/extension/reload",
                        method="POST",
                        api_key=target.api_key,
                        timeout=5.0,
                    )
                    if code == 200:
                        reloaded_targets.append(target.name)
                        self._log(f"已通知 {target.name} 空闲重载浏览器扩展：{rdata}")
                    else:
                        self._log(f"通知 {target.name} 重载扩展跳过 ({code}): {rerr}")

                if reloaded_targets:
                    self.sleep_fn(1.5)

                # Final pre-kickstart check to avoid racing a brand-new session
                still_idle, recheck_reasons, final_targets = self.inspect_all_targets()
                if not still_idle:
                    consecutive_idle = 0
                    self._log(f"重启前最终复核发现新会话进入，取消本次重启并继续等待：{recheck_reasons}")
                    continue

                targets_to_restart = final_targets or active_targets
                restarted_info: Dict[str, Any] = {}
                all_ok = True
                for target in targets_to_restart:
                    ok, msg = self.restart_fn(target.launchd_label)
                    self._log(f"执行网关重启 {target.name} ({target.launchd_label}): {msg}")
                    healthy = self.wait_for_target_healthy(target, timeout_sec=30.0) if ok else False
                    self._log(f"网关恢复健康检查 {target.name}: healthy={healthy}")
                    restarted_info[target.name] = {
                        "kickstart_ok": ok,
                        "detail": msg,
                        "healthy_after_restart": healthy,
                    }
                    if target.required and (not ok or not healthy):
                        all_ok = False

                self._write_state(
                    {
                        "phase": "completed" if all_ok else "completed_with_errors",
                        "reloaded_extensions": reloaded_targets,
                        "restarted_gateways": restarted_info,
                    }
                )
                self._log(
                    f"排空重启流程已完成 (ok={all_ok})，守护进程正常退出。"
                )
                return 0 if all_ok else 1

            self.sleep_fn(self.poll_interval)

        self._log("收到停止信号，守护进程退出（未重启网关）。")
        self._write_state({"phase": "stopped_by_signal"})
        return 0


def spawn_detached_daemon(extra_args: Sequence[str], lock_path: Path, state_path: Path) -> int:
    if sys.platform != "darwin":
        print(_LAUNCHD_REQUIRED, file=sys.stderr)
        return 2
    import fcntl

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            existing = lock_fh.read().strip()
            print(f"守护进程已在后台运行中：{existing or lock_path}")
            if state_path.is_file():
                print(state_path.read_text(encoding="utf-8"))
            return 0

    cmd = [sys.executable, str(Path(__file__).resolve()), *extra_args]
    with open(os.devnull, "rb") as devnull_in, open(os.devnull, "ab") as devnull_out:
        proc = subprocess.Popen(
            cmd,
            stdin=devnull_in,
            stdout=devnull_out,
            stderr=devnull_out,
            cwd=str(REPO_ROOT),
            start_new_session=True,
            close_fds=True,
        )
    time.sleep(0.4)
    print(f"已启动后台排空重启守护进程 PID={proc.pid}")
    if state_path.is_file():
        print(state_path.read_text(encoding="utf-8").strip())
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Wait for all Bridge sessions to finish, then restart gateway.")
    parser.add_argument("--poll-interval", type=float, default=3.0, help="Seconds between /api/status checks.")
    parser.add_argument("--quiet-checks", type=int, default=6, help="Consecutive idle polls required before restart.")
    parser.add_argument("--max-wait", type=float, default=0.0, help="Optional max wait seconds (0 = unlimited).")
    parser.add_argument("--log-path", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--spawn", action="store_true", help="Detach into background and return immediately.")
    parser.add_argument("--status", action="store_true", help="Show current daemon lock and status JSON.")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print(_LAUNCHD_REQUIRED, file=sys.stderr)
        return 2
    import fcntl

    if args.status:
        running = False
        holder = ""
        if args.lock_path.is_file():
            with args.lock_path.open("r+", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    running = True
                    holder = fh.read().strip()
        info: Dict[str, Any] = {"running": running, "lock_holder": holder}
        if args.state_path.is_file():
            try:
                info["state"] = json.loads(args.state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.spawn:
        forwarded = [
            "--poll-interval",
            str(args.poll_interval),
            "--quiet-checks",
            str(args.quiet_checks),
            "--max-wait",
            str(args.max_wait),
            "--log-path",
            str(args.log_path),
            "--lock-path",
            str(args.lock_path),
            "--state-path",
            str(args.state_path),
        ]
        return spawn_detached_daemon(forwarded, args.lock_path, args.state_path)

    args.lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = args.lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    lock_fh.seek(0)
    lock_fh.truncate()
    lock_fh.write(f"pid={os.getpid()} started={datetime.now().isoformat(timespec='seconds')}\n")
    lock_fh.flush()

    exporter = None
    try:
        from extension_exporter import export_extension_bundle

        exporter = lambda: export_extension_bundle(REPO_ROOT)
    except Exception:
        exporter = None

    daemon = GatewayRestartDaemon(
        poll_interval=args.poll_interval,
        quiet_checks=args.quiet_checks,
        max_wait_seconds=args.max_wait,
        log_path=args.log_path,
        state_path=args.state_path,
        export_bundle_fn=exporter,
    )
    signal.signal(signal.SIGTERM, daemon.request_stop)
    signal.signal(signal.SIGINT, daemon.request_stop)
    try:
        return daemon.run_once()
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
