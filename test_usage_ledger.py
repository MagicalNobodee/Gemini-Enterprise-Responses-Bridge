"""Unit and end-to-end API tests for the local independent UsageLedger & context monitor."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from config import BridgeSettings
from server import create_app
from usage_ledger import UsageLedger, estimate_attachment_input_tokens, get_model_pricing

# Minimal valid 1x1 PNG and tiny MP4/WAV bytes for multimodal E2E tests
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_TINY_WAV_BYTES = (
    b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"D\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
)
_TINY_MP4_B64 = base64.b64encode(
    b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom\x00\x00\x00\x08mdat"
).decode("ascii")


def test_local_client_matches_only_exact_socket(monkeypatch):
    import server
    from types import SimpleNamespace
    output = ("p1\ncbox-agent-acp\nn127.0.0.1:50001->127.0.0.1:8000\n"
              "p2\ncTrae CN Helper\nn127.0.0.1:50002->127.0.0.1:8000\n")
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=output))
    assert server._local_client(50001, 8000) == "raccoon"
    assert server._local_client(50002, 8000) == "trae"
    assert server._local_client(50001, 8001) == "unknown"


def test_client_legacy_and_reload(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = UsageLedger(storage_path=path)
    for tid, name in [("host", "本机直连"), ("remote", "客户端 · Trae CN (本机反向隧道)")]:
        ledger.record_request(requested_model="gemini-4-carbon", tenant_id=tid,
                              tenant_name=name, prompt_tokens=10, completion_tokens=2)
    data = json.loads(path.read_text(encoding="utf-8"))
    for day in data["days"].values():
        del day["by_client"]
        for tenant in day["by_tenant"].values():
            del tenant["by_client"]
    for record in data["recent_requests"]:
        del record["client"]
    path.write_text(json.dumps(data), encoding="utf-8")
    loaded = UsageLedger(storage_path=path)
    loaded.record_request(requested_model="gemini-4-carbon", client="codex",
                          prompt_tokens=7, completion_tokens=1)
    usage = UsageLedger(storage_path=path).snapshot()
    assert {k: v["total_tokens"] for k, v in usage["by_client"].items()} == {
        "unknown": 12, "trae": 12, "codex": 8}
    assert set(usage["by_tenant"]["host"]["by_client"]) == {"unknown", "codex"}
    assert {r["client"] for r in usage["recent_requests"]} == {"trae", "unknown", "codex"}


def test_ledger_time_windows_and_persistence(tmp_path: Path) -> None:
    ledger_path = tmp_path / "usage_ledger.json"
    ledger = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=7.0)

    # Older day (outside 7d, inside 30d): 1M input on Argon -> $2.00
    ledger.record_request(
        requested_model="gemini-4-argon",
        prompt_tokens=1_000_000,
        completion_tokens=0,
        as_of_date="2026-10-25",
    )
    # Yesterday: 1M input, 0.1M output on Carbon -> $2.00 + $1.00 = $3.00
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=1_000_000,
        completion_tokens=100_000,
        as_of_date="2026-11-12",
    )
    # Day 2 (today): incremental continuation, 500k total prompt (400k cached, 100k delta), 50k output
    # Uncached = 0.5 * $2 + 0.05 * $10 = $1.50; Cached = 0.4 * $0.10 + 0.1 * $2 + 0.05 * $10 = $0.74
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=500_000,
        completion_tokens=50_000,
        strategy="smart_incremental_delta",
        cached_tokens=400_000,
        delta_prompt_tokens=100_000,
        as_of_date="2026-11-13",
    )

    snap = ledger.snapshot(as_of_date="2026-11-13")
    assert snap["all_time"]["requests"] == 3
    assert snap["all_time"]["equivalent_cost_usd"] == pytest.approx(6.50)
    assert snap["all_time"]["cached_equivalent_cost_usd"] == pytest.approx(5.74)
    assert snap["all_time"]["saved_cost_usd"] == pytest.approx(0.76)
    assert snap["today"]["requests"] == 1
    assert snap["today"]["equivalent_cost_usd"] == pytest.approx(1.50)
    assert snap["yesterday"]["requests"] == 1
    assert snap["yesterday"]["equivalent_cost_usd"] == pytest.approx(3.00)
    assert snap["last_7d"]["requests"] == 2
    assert snap["last_7d"]["equivalent_cost_usd"] == pytest.approx(4.50)
    assert set(snap["periods"]["7d"]["by_model"].keys()) == {"gemini-4-carbon"}
    assert snap["last_30d"]["requests"] == 3
    assert snap["last_30d"]["equivalent_cost_usd"] == pytest.approx(6.50)
    assert set(snap["periods"]["30d"]["by_model"].keys()) == {"gemini-4-carbon", "gemini-4-argon"}
    assert snap["daily"]["2026-11-12"]["summary"]["equivalent_cost_usd"] == pytest.approx(3.00)
    assert snap["current_session"]["requests"] == 3

    # Reload from disk and verify atomic persistence matches
    reloaded = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=7.0)
    re_snap = reloaded.snapshot(as_of_date="2026-11-13")
    assert re_snap["all_time"]["requests"] == 3
    assert re_snap["all_time"]["equivalent_cost_usd"] == pytest.approx(6.50)
    assert re_snap["current_session"]["requests"] == 0
    assert not hasattr(reloaded, "reset")


@pytest.mark.parametrize("model,label", [
    ("gemini-3.7-flash", "Gemini 3.7 Flash"),
    ("gemini-3.5-flash", "Gemini 3.5 Flash"),
    ("gemini-4-helium", "Gemini Helium"),
    ("gemini-4-neon", "Gemini Neon"),
    ("gemini-4-hydrogen", "Gemini Hydrogen"),
])
def test_model_usage_without_reference_price(model, label):
    from usage_ledger import resolve_canonical_billing_model

    assert resolve_canonical_billing_model(None, label) == model
    assert resolve_canonical_billing_model(model, "Carbon") == model
    rate = get_model_pricing(model)
    assert rate.display_name == label
    assert rate.canonical_model == model
    assert "暂无参考价" in rate.rate_note
    assert get_model_pricing(model, overrides={model: {"input_per_1m": 1.2}}).input_per_1m == 1.2


def test_price_overrides_and_attachment_size_bytes() -> None:
    rate = get_model_pricing(
        "gemini-4-carbon",
        overrides={"gemini-4-carbon": {"input_per_1m": 3.5, "cached_input_per_1m": 0.35, "output_per_1m": 14.0}},
    )
    assert rate.input_per_1m == 3.5
    assert rate.cached_input_per_1m == 0.35
    assert rate.output_per_1m == 14.0

    # Verify collect_attachments' `size_bytes` key is honored
    toks = estimate_attachment_input_tokens([
        {"category": "image", "size_bytes": 1024},
        {"category": "document", "size_bytes": 360_000},
    ])
    assert toks == 258 + (360_000 // 1200)


def test_end_to_end_api_ledger_covers_all_task_types(tmp_path: Path) -> None:
    ledger_file = tmp_path / "e2e_ledger.json"
    settings = BridgeSettings(
        auto_export_extension=False,
        default_model="gemini-4-carbon",
        api_key="",
        generated_dir=str(tmp_path / "gen"),
        response_store_dir=str(tmp_path / "resp_store"),
        usage_ledger_path=str(ledger_file),
        usd_to_cny_rate=6.8,
    )
    app = create_app(settings)
    hub = app.state.hub

    with TestClient(app) as client:
        # Register a mock HTTP-polling browser worker tab
        reg = client.post(
            "/api/bridge/register",
            json={
                "client_id": "mock-ext",
                "tab_id": 701,
                "tab_url": "https://vertexaisearch.cloud.google.com/u/0/home",
                "tab_title": "Gemini Enterprise",
                "driver_mode": "auto",
                "active_model": "4-carbon",
            },
        )
        assert reg.status_code == 200

        orig_stream = hub.dispatch_stream_on_slot

        async def fake_stream_on_slot(*, slot, prompt, output_images=None, output_files=None, image_generation=False, video_generation=False, **kwargs):
            if image_generation:
                if output_images is not None:
                    output_images.append({"data_url": "data:image/png;base64," + _TINY_PNG_B64, "mime_type": "image/png"})
                yield "Generated image."
                return
            if video_generation:
                if output_files is not None:
                    output_files.append({"data_url": "data:video/mp4;base64," + _TINY_MP4_B64, "mime_type": "video/mp4", "name": "demo.mp4"})
                yield "Generated video."
                return
            yield "Reply OK for ledger test."

        hub.dispatch_stream_on_slot = fake_stream_on_slot
        try:
            # 1) Chat turn 1 + turn 2 (incremental delta)
            r1 = client.post(
                "/v1/chat/completions",
                headers={"X-Session-Id": "sess-a"},
                json={"messages": [{"role": "system", "content": "商汤小浣熊 Box-Agent"},
                                   {"role": "user", "content": "Hello world turn one with context."}]},
            )
            assert r1.status_code == 200
            a1 = r1.json()["choices"][0]["message"]["content"]

            r2 = client.post(
                "/v1/chat/completions",
                headers={"X-Session-Id": "sess-a"},
                json={
                    "messages": [
                        {"role": "system", "content": "商汤小浣熊 Box-Agent"},
                        {"role": "user", "content": "Hello world turn one with context."},
                        {"role": "assistant", "content": a1},
                        {"role": "user", "content": "Short follow-up?"},
                    ]
                },
            )
            assert r2.status_code == 200

            mid_ctx = client.get("/api/status").json()["context_monitor"]
            assert mid_ctx["primary"]["turn_count"] == 4
            assert mid_ctx["primary"]["total_context_tokens"] > 0
            assert mid_ctx["primary"]["compact_threshold_tokens"] == 300_000
            assert mid_ctx["primary"]["remaining_to_compact_tokens"] == max(
                0, 300_000 - mid_ctx["primary"]["total_context_tokens"]
            )

            # 2) Codex /v1/responses (streaming)
            with client.stream(
                "POST",
                "/v1/responses",
                headers={"originator": "codex_cli_rs"},
                json={"input": "Run Codex task check", "stream": True},
            ) as rs:
                assert rs.status_code == 200
                body_txt = "".join(rs.iter_text())
                assert "response.completed" in body_txt

            # 3) Compaction (/v1/responses/compact)
            rc = client.post(
                "/v1/responses/compact",
                json={"input": [{"role": "user", "content": "Long conversation to compact"}]},
            )
            assert rc.status_code == 200

            # 4) Image generation & Image edit
            ri = client.post("/v1/images/generations", json={"prompt": "Draw a cat"})
            assert ri.status_code == 200
            re_img = client.post(
                "/v1/images/edits",
                json={"prompt": "Add a hat", "images": ["data:image/png;base64," + _TINY_PNG_B64]},
            )
            assert re_img.status_code == 200

            # 5) Video generation
            rv = client.post("/v1/videos/generations", json={"prompt": "Ocean waves"})
            assert rv.status_code == 200

            # 6) Audio transcription
            ra = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("sample.wav", _TINY_WAV_BYTES, "audio/wav")},
            )
            assert ra.status_code == 200

            # Verify /api/usage and /api/status
            u_res = client.get("/api/usage")
            assert u_res.status_code == 200
            u_data = u_res.json()["usage"]
            ctx_mon = u_res.json()["context_monitor"]

            assert u_data["all_time"]["requests"] == 8
            assert u_data["by_client"]["raccoon"]["requests"] == 2
            assert u_data["by_client"]["codex"]["requests"] == 1
            assert u_data["by_client"]["unknown"]["requests"] == 5
            assert u_data["all_time"]["cached_tokens"] > 0
            assert u_data["all_time"]["images_generated"] == 2
            assert u_data["all_time"]["videos_generated"] == 1
            assert u_data["all_time"]["audio_requests"] == 1
            assert u_data["all_time"]["compactions"] == 1
            assert u_data["by_task"]["chat"]["requests"] == 2
            assert u_data["by_task"]["responses"]["requests"] == 1
            assert u_data["by_task"]["compaction"]["requests"] == 1
            assert u_data["by_task"]["image_gen"]["requests"] == 1
            assert u_data["by_task"]["image_edit"]["requests"] == 1
            assert u_data["by_task"]["video_gen"]["requests"] == 1
            assert u_data["by_task"]["audio"]["requests"] == 1
            assert u_data["periods"]["today"]["summary"]["requests"] == 8
            assert u_data["periods"]["today"]["by_task"]["compaction"]["requests"] == 1
            assert ctx_mon["primary"]["turn_count"] == 0

            # Verify reset endpoint & UI controls are permanently removed
            rst = client.post("/api/usage/reset", json={"scope": "today"})
            assert rst.status_code in (404, 405)
            dash_html = client.get("/").text
            assert "resetLedgerBtn" not in dash_html
            assert "524.3K" not in dash_html
            assert "300.0K" in dash_html
            assert "periodTabs" in dash_html
        finally:
            hub.dispatch_stream_on_slot = orig_stream


def test_inline_compaction_and_multimodal_turn_task_classification(tmp_path: Path) -> None:
    ledger_file = tmp_path / "inline_cls_ledger.json"
    settings = BridgeSettings(
        auto_export_extension=False,
        default_model="gemini-4-carbon",
        api_key="",
        generated_dir=str(tmp_path / "gen"),
        response_store_dir=str(tmp_path / "resp_store"),
        usage_ledger_path=str(ledger_file),
        usd_to_cny_rate=6.8,
    )
    app = create_app(settings)
    hub = app.state.hub

    next_media: dict = {}

    with TestClient(app) as client:
        reg = client.post(
            "/api/bridge/register",
            json={
                "client_id": "mock-ext",
                "tab_id": 702,
                "tab_url": "https://vertexaisearch.cloud.google.com/u/0/home",
                "tab_title": "Gemini Enterprise",
                "driver_mode": "auto",
                "active_model": "4-carbon",
            },
        )
        assert reg.status_code == 200
        orig_stream = hub.dispatch_stream_on_slot

        async def fake_stream_on_slot(*, slot, prompt, output_images=None, output_files=None, **kwargs):
            if next_media.get("img") and output_images is not None:
                output_images.append({"data_url": "data:image/png;base64," + next_media["img"], "mime_type": "image/png"})
            if next_media.get("svg") and output_files is not None:
                output_files.append({
                    "data_url": "data:image/svg+xml;base64," + base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>").decode(),
                    "mime_type": "image/svg+xml",
                    "name": "diagram.svg",
                })
            if next_media.get("vid") and output_files is not None:
                output_files.append({"data_url": "data:video/mp4;base64," + _TINY_MP4_B64, "mime_type": "video/mp4", "name": "out.mp4"})
            yield next_media.get("reply", "Summary OK.")

        hub.dispatch_stream_on_slot = fake_stream_on_slot
        try:
            # 1) Codex inline compaction sent through POST /v1/responses -> must record as 'compaction', NOT 'responses'
            next_media.clear()
            next_media["reply"] = "## Context Checkpoint Compaction\nAll tasks preserved."
            with client.stream(
                "POST",
                "/v1/responses",
                json={
                    "input": [
                        {"role": "user", "content": "Build feature X"},
                        {"role": "assistant", "content": "Working on feature X"},
                        {
                            "role": "user",
                            "content": "You are performing a CONTEXT CHECKPOINT COMPACTION. Summarize current progress.",
                        },
                    ],
                    "stream": True,
                },
            ) as rc:
                assert rc.status_code == 200
                assert "response.completed" in "".join(rc.iter_text())

            # 2) Inline image generation in /v1/responses -> 'image_gen'
            alt_png_b64 = base64.b64encode(
                base64.b64decode(_TINY_PNG_B64)
            ).decode("ascii")
            next_media.clear()
            next_media["img"] = alt_png_b64
            next_media["reply"] = "Here is the generated image."
            r_ig = client.post("/v1/responses", json={"input": "Draw a neon city", "stream": False})
            assert r_ig.status_code == 200

            # 3) Echoed user input screenshot (same file bytes) + tool call -> must stayed 'responses' with 0 images_generated
            next_media.clear()
            next_media["img"] = _TINY_PNG_B64
            next_media["reply"] = "```codex_tool_call\n{\"name\":\"ls\",\"arguments\":{}}\n```"
            r_echo = client.post(
                "/v1/responses",
                json={
                    "input": [{
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Inspect screenshot"},
                            {"type": "input_image", "image_url": "data:image/png;base64," + _TINY_PNG_B64},
                        ],
                    }],
                    "tools": [{"type": "function", "name": "ls", "parameters": {"type": "object"}}],
                    "stream": False,
                },
            )
            assert r_echo.status_code == 200

            # 4) Mermaid SVG diagram in ordinary coding response -> must stay 'responses' with 0 images_generated
            next_media.clear()
            next_media["svg"] = True
            next_media["reply"] = "Architecture diagram ready."
            r_svg = client.post("/v1/responses", json={"input": "Explain flow", "stream": False})
            assert r_svg.status_code == 200

            # 5) Audio analysis via /v1/chat/completions (e.g. MCP analyze_media) -> 'audio'
            next_media.clear()
            next_media["reply"] = "Audio says hello."
            up_aud = client.post(
                "/v1/files",
                files={"file": ("note.wav", _TINY_WAV_BYTES, "audio/wav")},
                data={"purpose": "user_data"},
            ).json()
            r_aud = client.post(
                "/v1/chat/completions",
                json={
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Transcribe this"},
                            {"type": "input_audio", "file_id": up_aud["id"], "filename": up_aud["filename"]},
                        ],
                    }],
                    "stream": False,
                },
            )
            assert r_aud.status_code == 200

            snap = client.get("/api/usage").json()["usage"]
            assert snap["by_task"]["compaction"]["requests"] == 1
            assert snap["all_time"]["compactions"] == 1
            assert snap["by_task"]["image_gen"]["requests"] == 1
            assert snap["all_time"]["images_generated"] == 1
            assert snap["by_task"]["audio"]["requests"] == 1
            assert snap["all_time"]["audio_requests"] == 1
            assert snap["by_task"]["responses"]["requests"] == 2
        finally:
            hub.dispatch_stream_on_slot = orig_stream


def test_reconcile_historical_misclassified_compaction_on_load(tmp_path: Path) -> None:
    ledger_path = tmp_path / "legacy_ledger.json"
    ledger = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=100_000,
        completion_tokens=2_000,
        task_type="responses",
        prompt_preview="[上下文压缩归档]",
        reply_preview="## Context Checkpoint Compaction",
        as_of_date="2026-11-20",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=50_000,
        completion_tokens=1_000,
        task_type="responses",
        prompt_preview="Fix bug",
        reply_preview="Done",
        as_of_date="2026-11-20",
    )
    reloaded = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)
    snap = reloaded.snapshot(as_of_date="2026-11-20")
    assert snap["all_time"]["requests"] == 2
    assert snap["all_time"]["compactions"] == 1
    assert snap["by_task"]["compaction"]["requests"] == 1
    assert snap["by_task"]["responses"]["requests"] == 1
    assert snap["daily"]["2026-11-20"]["by_task"]["compaction"]["requests"] == 1
    assert snap["daily"]["2026-11-20"]["by_task"]["responses"]["requests"] == 1


def test_reconcile_persisted_unknown_codex_idempotent_and_preserves_new_data(tmp_path: Path) -> None:
    ledger_path = tmp_path / "persisted_unknown_ledger.json"
    ledger = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)

    # 1) Pre-tenant day simulation (no by_tenant, persisted as unknown)
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=100_000,
        completion_tokens=2_000,
        task_type="responses",
        client="unknown",
        as_of_date="2026-11-14",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=40_000,
        completion_tokens=1_000,
        task_type="chat",
        client="unknown",
        as_of_date="2026-11-14",
    )

    # 2) Mixed transition day: external Trae + direct Codex + direct Raccoon + pre-tracking unknown responses & chat + image_edit
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=80_000,
        completion_tokens=1_000,
        task_type="chat",
        tenant_id="client:trae_key",
        tenant_name="客户端 · Trae CN (本机反向隧道)",
        client="trae",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=50_000,
        completion_tokens=500,
        task_type="responses",
        client="unknown",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=20_000,
        completion_tokens=300,
        task_type="chat",
        client="unknown",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=60_000,
        completion_tokens=500,
        task_type="responses",
        client="codex",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=30_000,
        completion_tokens=400,
        task_type="chat",
        client="raccoon",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=2_000,
        completion_tokens=500,
        task_type="image_edit",
        images_generated=1,
        client="unknown",
        as_of_date="2026-12-19",
    )

    # Simulate legacy persisted ledger before client_calibration_version existed
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    raw["days"]["2026-11-14"]["by_tenant"] = {}
    raw.pop("client_calibration_version", None)
    # Ensure timestamps reflect pre-tracking unknown vs post-tracking codex/raccoon on 2026-12-19
    ts_cursor = 1_797_690_000
    for rec in raw["recent_requests"]:
        if rec["day"] == "2026-12-19" and rec["client"] in ("codex", "raccoon"):
            rec["ts"] = 1_797_695_300 + ts_cursor % 100
        else:
            rec["ts"] = ts_cursor
        ts_cursor += 10
    ledger_path.write_text(json.dumps(raw), encoding="utf-8")

    before_total_cost = ledger.snapshot(as_of_date="2026-12-20")["all_time"]["cached_equivalent_cost_usd"]

    # Generic install on 2026-12-19 must NOT blindly turn 2026-12-19 chat into Raccoon!
    reloaded_once = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)
    snap1 = reloaded_once.snapshot(as_of_date="2026-12-20")

    assert snap1["all_time"]["requests"] == 8
    assert snap1["all_time"]["cached_equivalent_cost_usd"] == pytest.approx(before_total_cost)
    assert snap1["by_client"]["codex"]["requests"] == 3
    assert snap1["by_client"]["codex"]["inferred_requests"] == 2
    assert snap1["by_client"]["codex"]["direct_requests"] == 1
    assert snap1["by_client"]["trae"]["requests"] == 1
    assert snap1["by_client"]["trae"]["inferred_requests"] == 0
    assert snap1["by_client"]["raccoon"]["requests"] == 1
    assert snap1["by_client"]["raccoon"]["inferred_requests"] == 0
    assert snap1["by_client"]["unknown"]["requests"] == 3  # 11-14 chat + 12-19 chat + 12-19 image_edit

    # Record a new post-calibration unknown responses request and reload twice: must stay unknown & idempotent
    reloaded_once.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=10_000,
        completion_tokens=100,
        task_type="responses",
        client="unknown",
        as_of_date="2026-12-20",
    )
    reloaded_twice = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)
    snap2 = reloaded_twice.snapshot(as_of_date="2026-12-20")
    reloaded_thrice = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)
    snap3 = reloaded_thrice.snapshot(as_of_date="2026-12-20")

    assert snap2["daily"]["2026-12-20"]["by_client"]["unknown"]["requests"] == 1
    assert "codex" not in snap2["daily"]["2026-12-20"]["by_client"]
    assert snap3["by_client"] == snap2["by_client"]
    assert snap3["daily"]["2026-12-19"]["by_client"] == snap2["daily"]["2026-12-19"]["by_client"]


def test_reconcile_targeted_raccoon_anchor_and_scopes_without_blanket_chat(tmp_path: Path) -> None:
    ledger_path = tmp_path / "targeted_raccoon_ledger.json"
    ledger = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8)

    # 2026-12-18: partial Raccoon day without exact split evidence -> must stay unknown
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=90_000,
        completion_tokens=900,
        task_type="chat",
        client="unknown",
        as_of_date="2026-12-18",
    )
    # 2026-12-19: evidenced host chat + direct raccoon + image_edit + Trae
    r_old_chat = ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=100_000,
        completion_tokens=1_000,
        task_type="chat",
        client="unknown",
        as_of_date="2026-12-19",
    )
    r_direct_raccoon = ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=30_000,
        completion_tokens=300,
        task_type="chat",
        client="raccoon",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=2_000,
        completion_tokens=500,
        task_type="image_edit",
        images_generated=1,
        client="unknown",
        as_of_date="2026-12-19",
    )
    ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=70_000,
        completion_tokens=700,
        task_type="chat",
        tenant_id="client:trae_key",
        tenant_name="客户端 · Trae CN",
        client="trae",
        as_of_date="2026-12-19",
    )

    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    for rec in raw["recent_requests"]:
        rec["ts"] = 1_797_695_800 if rec["client"] == "raccoon" else 1_797_690_000
    ledger_path.write_text(json.dumps(raw), encoding="utf-8")

    rules = [
        {
            "day": "2026-12-19",
            "tenant_id": "host",
            "task_type": "chat",
            "client": "raccoon",
            "all_unattributed_host_task": True,
            "require_tenant_id": "client:trae_key",
            "require_host_task": {"requests": 2, "total_tokens": r_old_chat["total_tokens"] + r_direct_raccoon["total_tokens"]},
            "require_direct_client_requests": {"raccoon": 1},
            "max_ts": 1_797_695_297,
        }
    ]
    cal1 = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8, calibration_rules=rules).snapshot(as_of_date="2026-12-19")
    cal2 = UsageLedger(storage_path=ledger_path, usd_to_cny_rate=6.8, calibration_rules=rules).snapshot(as_of_date="2026-12-19")

    # 2026-12-18 chat untouched (remains unknown)
    assert cal1["daily"]["2026-12-18"]["by_client"]["unknown"]["requests"] == 1
    assert "raccoon" not in cal1["daily"]["2026-12-18"]["by_client"]

    # 2026-12-19: 2 raccoon (1 direct + 1 inferred), 1 trae, 1 unknown (image_edit)
    d19 = cal1["daily"]["2026-12-19"]
    assert d19["by_client"]["raccoon"]["requests"] == 2
    assert d19["by_client"]["raccoon"]["inferred_requests"] == 1
    assert d19["by_client"]["raccoon"]["direct_requests"] == 1
    assert d19["by_client"]["trae"]["requests"] == 1
    assert d19["by_client"]["unknown"]["requests"] == 1
    assert d19["by_tenant"]["host"]["by_client"]["raccoon"]["requests"] == 2
    assert d19["by_tenant"]["host"]["by_client"]["unknown"]["requests"] == 1
    assert cal2["by_client"] == cal1["by_client"]

    # Also verify ts_ranges window rule on a separate day only shifts matching recent records
    win_path = tmp_path / "window_raccoon_ledger.json"
    win_ledger = UsageLedger(storage_path=win_path, usd_to_cny_rate=6.8)
    r_in = win_ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=40_000,
        completion_tokens=400,
        task_type="chat",
        client="unknown",
        as_of_date="2026-12-15",
    )
    r_out = win_ledger.record_request(
        requested_model="gemini-4-carbon",
        prompt_tokens=60_000,
        completion_tokens=600,
        task_type="chat",
        client="unknown",
        as_of_date="2026-12-15",
    )
    win_raw = json.loads(win_path.read_text(encoding="utf-8"))
    first_rec, second_rec = win_raw["recent_requests"]
    first_rec["ts"] = 1_797_300_100
    second_rec["ts"] = 1_797_309_000
    win_path.write_text(json.dumps(win_raw), encoding="utf-8")

    win_rules = [{"day": "2026-12-15", "client": "raccoon", "ts_ranges": [(1_797_300_000, 1_797_300_500)]}]
    win_snap = UsageLedger(storage_path=win_path, usd_to_cny_rate=6.8, calibration_rules=win_rules).snapshot(as_of_date="2026-12-15")
    assert win_snap["by_client"]["raccoon"]["requests"] == 1
    assert win_snap["by_client"]["raccoon"]["total_tokens"] == r_in["total_tokens"]
    assert win_snap["by_client"]["unknown"]["requests"] == 1
    assert win_snap["by_client"]["unknown"]["total_tokens"] == r_out["total_tokens"]
