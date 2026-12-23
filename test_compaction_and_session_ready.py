from pathlib import Path
import threading

from fastapi.testclient import TestClient

from config import BridgeSettings
from server import create_app


def _make_settings(tmp_path: Path, **overrides) -> BridgeSettings:
    defaults = dict(
        auto_export_extension=False,
        auto_spawn_tabs=False,
        auto_reset_new_chat=True,
        max_parallel_tabs=2,
        max_auto_retries=2,
        generated_dir=str(tmp_path / "generated"),
        response_store_dir=str(tmp_path / "responses"),
        session_archive_path=str(tmp_path / "sessions.sqlite3"),
    )
    defaults.update(overrides)
    return BridgeSettings(**defaults)


def _recv_next_meaningful(ws):
    msg = ws.receive_json()
    while msg.get("type") in {
        "welcome",
        "ack",
        "pong",
        "cancel_request",
        "working_tabs",
        "sync_busy_tabs",
        "ack_request_events",
    }:
        msg = ws.receive_json()
    return msg


def test_verified_thread_compaction_resets_bloated_session_and_skips_stale_archive(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    base_url = "https://vertexaisearch.cloud.google.com/u/0/home/cid/org-main"
    bloated_url = f"{base_url}/r/session/vsid-bloated-156"
    fresh_url = f"{base_url}/r/session/vsid-clean-post-compact"
    thread_headers = {"X-Thread-Id": "01a26b3a-9d1e-7540-b8c4-ffa44a2c05b7"}

    with TestClient(app) as client, client.websocket_connect("/ws/browser?client_id=ext-c1") as ws:
        ws.send_json(
            {
                "type": "tab_status",
                "capabilities": ["multi_tab", "reset_tab", "open_session"],
                "max_parallel_tabs": 2,
                "tabs": [{"tab_id": 801, "tab_url": base_url, "ready": True}],
                "ready": True,
            }
        )

        # 1) Seed pre-compaction turn on verified thread
        def w_seed():
            cmd = _recv_next_meaningful(ws)
            assert cmd["type"] == "execute_prompt" and cmd["tab_id"] == 801
            ws.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd["request_id"],
                    "tab_id": 801,
                    "tab_url": bloated_url,
                    "reply": "OLD_PRE_COMPACTION_ASSISTANT_REPLY",
                }
            )

        t_seed = threading.Thread(target=w_seed, daemon=True)
        t_seed.start()
        r_seed = client.post(
            "/v1/responses",
            headers=thread_headers,
            json={"model": "gemini-4-carbon", "input": "OLD_PRE_COMPACTION_USER_TURN", "stream": False},
        )
        t_seed.join(timeout=3)
        assert r_seed.status_code == 200

        # 2) Post-compaction replacement history has NO assistant messages:
        #    must reset_chat=True (smart_packed_context) instead of prepending pre-compaction turns!
        dispatched_post = []

        def w_post_compact():
            cmd = _recv_next_meaningful(ws)
            dispatched_post.append(cmd)
            ws.send_json(
                {
                    "type": "stream_chunk",
                    "request_id": cmd["request_id"],
                    "tab_id": 801,
                    "delta": "POST_COMPACT_FRESH_REPLY",
                }
            )
            ws.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd["request_id"],
                    "tab_id": 801,
                    "tab_url": fresh_url,
                    "reply": "POST_COMPACT_FRESH_REPLY",
                }
            )

        compacted_input = [
            {"role": "user", "content": "OLD_PRE_COMPACTION_USER_TURN"},
            {
                "role": "user",
                "content": (
                    "Another language model started to solve this problem and produced a summary "
                    "of its thinking process.\n## Checkpoint\nDiagnose Professor Liu false positive."
                ),
            },
        ]
        t_post = threading.Thread(target=w_post_compact, daemon=True)
        t_post.start()
        r_post = client.post(
            "/v1/responses",
            headers=thread_headers,
            json={"model": "gemini-4-carbon", "input": compacted_input, "stream": True},
        )
        t_post.join(timeout=3)
        assert r_post.status_code == 200
        assert "POST_COMPACT_FRESH_REPLY" in r_post.text
        (first_post_cmd,) = dispatched_post
        assert first_post_cmd["reset_chat"] is True
        assert not first_post_cmd.get("require_existing_history")
        assert not first_post_cmd.get("expected_session_id")
        assert "OLD_PRE_COMPACTION_ASSISTANT_REPLY" not in first_post_cmd["prompt"]
        assert "Diagnose Professor Liu false positive." in first_post_cmd["prompt"]

        # 3) Subsequent turn after compaction continues incrementally on the NEW clean session!
        dispatched_followup = []

        def w_followup():
            cmd = _recv_next_meaningful(ws)
            dispatched_followup.append(cmd)
            ws.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd["request_id"],
                    "tab_id": 801,
                    "tab_url": fresh_url,
                    "reply": "POST_COMPACT_TURN_2_OK",
                }
            )

        followup_input = [
            *compacted_input,
            {"role": "assistant", "content": "POST_COMPACT_FRESH_REPLY"},
            {"role": "user", "content": "NEXT_STEP_AFTER_COMPACT"},
        ]
        t_fup = threading.Thread(target=w_followup, daemon=True)
        t_fup.start()
        r_fup = client.post(
            "/v1/responses",
            headers=thread_headers,
            json={"model": "gemini-4-carbon", "input": followup_input, "stream": False},
        )
        t_fup.join(timeout=3)
        assert r_fup.status_code == 200
        (fup_cmd,) = dispatched_followup
        assert fup_cmd["reset_chat"] is False
        assert fup_cmd.get("expected_session_id") == "vsid-clean-post-compact"
        assert fup_cmd.get("require_existing_history") is True
        assert "NEXT_STEP_AFTER_COMPACT" in fup_cmd["prompt"]
        assert "Diagnose Professor Liu false positive." not in fup_cmd["prompt"]

    # 4) Simulate server restart where SQLite still held a pre-compaction archive for this thread:
    #    post-compaction resume must NOT open_session back to bloated_url!
    app2 = create_app(_make_settings(tmp_path))
    app2.state.context_builder._archive.upsert(
        session_url=bloated_url,
        turns=[
            ("user", "OLD_PRE_COMPACTION_USER_TURN"),
            ("assistant", "OLD_PRE_COMPACTION_ASSISTANT_REPLY"),
        ],
        explicit_session_id="01a26b3a-9d1e-7540-b8c4-ffa44a2c05b7",
        session_title="排查并修复本地裁判模型评分偏差",
        active_model="4-carbon",
    )
    restart_events = []
    with TestClient(app2) as client2, client2.websocket_connect("/ws/browser?client_id=ext-c2") as ws2:
        ws2.send_json(
            {
                "type": "tab_status",
                "capabilities": ["multi_tab", "reset_tab", "open_session"],
                "max_parallel_tabs": 2,
                "tabs": [{"tab_id": 802, "tab_url": base_url, "ready": True}],
                "ready": True,
            }
        )

        def w_restart():
            cmd = _recv_next_meaningful(ws2)
            restart_events.append(cmd)
            ws2.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd["request_id"],
                    "tab_id": 802,
                    "tab_url": fresh_url,
                    "reply": "RESTART_CLEAN_RESUME_OK",
                }
            )

        t_rst = threading.Thread(target=w_restart, daemon=True)
        t_rst.start()
        r_rst = client2.post(
            "/v1/responses",
            headers=thread_headers,
            json={"model": "gemini-4-carbon", "input": compacted_input, "stream": False},
        )
        t_rst.join(timeout=3)
        assert r_rst.status_code == 200
        (rst_cmd,) = restart_events
        assert rst_cmd["type"] == "execute_prompt"
        assert rst_cmd["reset_chat"] is True
        assert "OLD_PRE_COMPACTION_ASSISTANT_REPLY" not in rst_cmd["prompt"]


def test_pre_submit_session_input_timeout_auto_retries_on_sse_stream(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, max_auto_retries=2))
    base_url = "https://vertexaisearch.cloud.google.com/u/0/home/cid/org-retry"
    sess_url = f"{base_url}/r/session/vsid-heavy-99"
    thread_headers = {"X-Thread-Id": "thread-heavy-99"}

    with TestClient(app) as client, client.websocket_connect("/ws/browser?client_id=ext-r1") as ws:
        ws.send_json(
            {
                "type": "tab_status",
                "capabilities": ["multi_tab", "reset_tab", "open_session"],
                "max_parallel_tabs": 2,
                "tabs": [{"tab_id": 901, "tab_url": base_url, "ready": True}],
                "ready": True,
            }
        )

        def w_seed():
            cmd = _recv_next_meaningful(ws)
            ws.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd["request_id"],
                    "tab_id": 901,
                    "tab_url": sess_url,
                    "reply": "SEED_OK",
                }
            )

        ts = threading.Thread(target=w_seed, daemon=True)
        ts.start()
        first = client.post(
            "/v1/responses",
            headers=thread_headers,
            json={"model": "gemini-4-carbon", "input": "seed turn", "stream": False},
        ).json()
        ts.join(timeout=3)

        attempts = []

        def w_retry():
            cmd_first = _recv_next_meaningful(ws)
            attempts.append(cmd_first)
            ws.send_json(
                {
                    "type": "request_error",
                    "request_id": cmd_first["request_id"],
                    "tab_id": 901,
                    "submitted": False,
                    "error": "Gemini 工作页面恢复或发送失败: 等待历史会话输入框就绪超时",
                }
            )
            cmd_second = _recv_next_meaningful(ws)
            attempts.append(cmd_second)
            ws.send_json(
                {
                    "type": "stream_chunk",
                    "request_id": cmd_second["request_id"],
                    "tab_id": 901,
                    "delta": "RECOVERED_AFTER_INPUT_TIMEOUT",
                }
            )
            ws.send_json(
                {
                    "type": "request_complete",
                    "request_id": cmd_second["request_id"],
                    "tab_id": 901,
                    "tab_url": sess_url,
                    "reply": "RECOVERED_AFTER_INPUT_TIMEOUT",
                }
            )

        tr = threading.Thread(target=w_retry, daemon=True)
        tr.start()
        res = client.post(
            "/v1/responses",
            headers=thread_headers,
            json={
                "model": "gemini-4-carbon",
                "previous_response_id": first["id"],
                "input": "follow-up after heavy turn",
                "stream": True,
            },
        )
        tr.join(timeout=5)
        assert res.status_code == 200
        assert "RECOVERED_AFTER_INPUT_TIMEOUT" in res.text
        assert "response.completed" in res.text
        assert len(attempts) == 2
