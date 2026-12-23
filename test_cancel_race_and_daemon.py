from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from bridge_hub import BrowserBridgeHub, BridgeTimeoutError
from gateway_restart_daemon import GatewayRestartDaemon, GatewayTarget, evaluate_gateway_idle


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.on_send = None

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.sent.append(payload)
        if self.on_send is not None:
            await self.on_send(payload)

    async def close(self, code: int = 1000) -> None:
        pass


def test_timeout_waits_for_cancel_ack_before_releasing_slot_lock() -> None:
    async def run() -> None:
        hub = BrowserBridgeHub(max_parallel_tabs=2, auto_spawn_tabs=False)
        ws = _FakeWebSocket()
        await hub.register_websocket(ws, client_id="ext-main")
        await hub.handle_browser_event(
            "ext-main",
            {
                "type": "tab_status",
                "capabilities": ["multi_tab", "reset_tab", "open_session", "session_busy_sync", "cancel_ack"],
                "max_parallel_tabs": 2,
                "tabs": [
                    {
                        "tab_id": 101,
                        "tab_url": "https://vertexaisearch.cloud.google.com/home/cid/abc",
                        "tab_title": "Gemini",
                        "ready": True,
                    }
                ],
            },
        )

        ack_gate = asyncio.Event()
        retry_dispatched_after_ack: List[bool] = []

        async def on_ws_send(payload: Dict[str, Any]) -> None:
            mtype = payload.get("type")
            if mtype == "cancel_request":
                async def delayed_ack() -> None:
                    await asyncio.sleep(0.08)
                    ack_gate.set()
                    await hub.handle_browser_event(
                        "ext-main",
                        {
                            "type": "cancel_request_ack",
                            "cancel_id": payload.get("cancel_id"),
                            "request_id": payload.get("request_id"),
                            "tab_id": 101,
                            "ok": True,
                        },
                    )

                asyncio.create_task(delayed_ack())
            elif mtype == "execute_prompt" and payload.get("prompt") == "retry-turn":
                retry_dispatched_after_ack.append(ack_gate.is_set())
                await hub.handle_browser_event(
                    "ext-main",
                    {
                        "type": "request_complete",
                        "request_id": payload["request_id"],
                        "tab_id": 101,
                        "reply": "RETRY_SUCCESS",
                        "source": "network_stream",
                    },
                )

        ws.on_send = on_ws_send

        async def first_turn() -> None:
            with pytest.raises(BridgeTimeoutError):
                await hub.dispatch_complete(
                    "slow-turn",
                    explicit_session_id="codex-thread-1",
                    request_timeout=0.05,
                )

        t1 = asyncio.create_task(first_turn())
        await asyncio.sleep(0.06)
        # Immediately start sticky retry on the same session while cancel_request is still settling!
        t2 = asyncio.create_task(
            hub.dispatch_complete(
                "retry-turn",
                explicit_session_id="codex-thread-1",
                request_timeout=2.0,
            )
        )
        await t1
        reply = await t2
        assert reply == "RETRY_SUCCESS"
        assert retry_dispatched_after_ack == [True]

    asyncio.run(run())


def test_presubmit_residual_busy_error_self_heals_transparently() -> None:
    async def run() -> None:
        hub = BrowserBridgeHub(max_parallel_tabs=2, auto_spawn_tabs=False)
        ws = _FakeWebSocket()
        await hub.register_websocket(ws, client_id="ext-legacy")
        await hub.handle_browser_event(
            "ext-legacy",
            {
                "type": "tab_status",
                "capabilities": ["multi_tab", "cancel_ack"],
                "tabs": [
                    {
                        "tab_id": 202,
                        "tab_url": "https://vertexaisearch.cloud.google.com/home/cid/xyz",
                        "tab_title": "Gemini",
                        "ready": True,
                    }
                ],
            },
        )

        attempts: List[Dict[str, Any]] = []

        async def on_ws_send(payload: Dict[str, Any]) -> None:
            mtype = payload.get("type")
            if mtype == "execute_prompt":
                attempts.append(payload)
                if len(attempts) == 1:
                    await hub.handle_browser_event(
                        "ext-legacy",
                        {
                            "type": "request_error",
                            "request_id": payload["request_id"],
                            "tab_id": 202,
                            "submitted": False,
                            "error": "Gemini 工作页面恢复或发送失败: 该 Google 标签页仍在处理上一项请求",
                        },
                    )
                else:
                    assert payload.get("supersede_stale") is True
                    await hub.handle_browser_event(
                        "ext-legacy",
                        {
                            "type": "request_complete",
                            "request_id": payload["request_id"],
                            "tab_id": 202,
                            "reply": "HEALED_OK",
                            "source": "network_stream",
                        },
                    )
            elif mtype == "cancel_request":
                await hub.handle_browser_event(
                    "ext-legacy",
                    {
                        "type": "cancel_request_ack",
                        "cancel_id": payload.get("cancel_id"),
                        "tab_id": 202,
                        "ok": True,
                    },
                )

        ws.on_send = on_ws_send
        result = await hub.dispatch_complete("hello", explicit_session_id="s2", request_timeout=2.0)
        assert result == "HEALED_OK"
        assert len(attempts) == 2
        assert hub.status_snapshot()["total_errors"] == 0

    asyncio.run(run())


def _make_idle_status() -> Dict[str, Any]:
    return {
        "status": "ok",
        "hub": {
            "in_flight_requests": 0,
            "queued_requests": 0,
            "active_slots_busy": 0,
            "working_slots": 0,
            "worker_slots": [
                {"slot_key": "c:1", "tab_id": 1, "busy": False, "waiting_count": 0, "pending_tool_call_until": 0.0}
            ],
        },
        "context_monitor": {
            "working_session_count": 0,
            "slots": [
                {"slot_key": "c:1", "tab_id": 1, "busy": False, "session_active": False, "waiting_count": 0}
            ],
        },
        "distribution": {"live_tasks": [], "in_flight_total": 0},
    }


def test_daemon_idle_evaluator_catches_all_active_session_signals() -> None:
    now = 1_800_000_000.0
    idle, reasons = evaluate_gateway_idle(_make_idle_status(), now_ts=now)
    assert idle is True
    assert reasons == []

    # Active Codex session between tool calls (0 HTTP requests in flight, but session_active=True)
    st_tool = _make_idle_status()
    st_tool["hub"]["working_slots"] = 1
    st_tool["context_monitor"]["working_session_count"] = 1
    st_tool["context_monitor"]["slots"][0]["session_active"] = True
    idle2, reasons2 = evaluate_gateway_idle(st_tool, now_ts=now)
    assert idle2 is False
    assert any("working_session_count=1" in r for r in reasons2)

    # Pending tool call grace window
    st_grace = _make_idle_status()
    st_grace["hub"]["worker_slots"][0]["pending_tool_call_until"] = now + 25.0
    idle3, reasons3 = evaluate_gateway_idle(st_grace, now_ts=now)
    assert idle3 is False
    assert any("slot_pending_tool" in r for r in reasons3)


def test_daemon_waits_for_sustained_quiet_window_then_reloads_and_restarts(tmp_path: Path) -> None:
    target = GatewayTarget(name="primary", base_url="http://127.0.0.1:8000", launchd_label="local.test.bridge")
    busy = _make_idle_status()
    busy["context_monitor"]["working_session_count"] = 2
    busy["hub"]["working_slots"] = 2

    idle = _make_idle_status()

    # Sequence of GET /api/status responses:
    # 1) busy -> 2) idle (1/3) -> 3) busy again (resets!) -> 4,5,6) 3x idle -> 7) pre-kickstart recheck idle -> 8) post-restart healthy
    status_seq = [busy, idle, busy, idle, idle, idle, idle, idle]
    calls: List[str] = []
    restarted: List[str] = []

    def fake_fetch(url: str, method: str = "GET", api_key: str = "", timeout: float = 5.0) -> Tuple[Optional[int], Optional[Dict[str, Any]], Optional[str]]:
        calls.append(f"{method} {url}")
        if url.endswith("/api/extension/reload"):
            return 200, {"ok": True, "reloaded_clients": ["ext-1"]}, None
        nxt = status_seq.pop(0) if status_seq else idle
        return 200, nxt, None

    def fake_restart(label: str) -> Tuple[bool, str]:
        restarted.append(label)
        return True, f"kickstarted {label}"

    daemon = GatewayRestartDaemon(
        targets=[target],
        poll_interval=0.01,
        quiet_checks=3,
        log_path=tmp_path / "daemon.log",
        state_path=tmp_path / "state.json",
        fetch_fn=fake_fetch,
        restart_fn=fake_restart,
        service_loaded_fn=lambda _: False,
        sleep_fn=lambda _: None,
    )
    rc = daemon.run_once()
    assert rc == 0
    assert restarted == ["local.test.bridge"]
    assert "POST http://127.0.0.1:8000/api/extension/reload" in calls
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "completed"
    assert state["restarted_gateways"]["primary"]["healthy_after_restart"] is True
