"""Exercise real HTTP disconnects on an ephemeral loopback port with an in-memory browser."""
import asyncio
import json
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn

from config import BridgeSettings
from server import create_app


class Browser:
    def __init__(self, hub):
        self.hub = hub
        self.commands = asyncio.Queue()

    async def send_json(self, message):
        if message["type"] in ("execute_prompt", "cancel_request"):
            self.commands.put_nowait(message)

    async def close(self, code=1000):
        pass

    async def event(self, kind, cmd, **kwargs):
        await self.hub.handle_browser_event("fake", {
            "type": kind, "tab_id": 101, "request_id": cmd["request_id"], **kwargs,
        })

    async def receive(self, kind):
        try:
            command = await asyncio.wait_for(self.commands.get(), 2)
        except asyncio.TimeoutError:
            pytest.fail(f"Browser received no {kind} within 2 seconds")
        assert command["type"] == kind
        return command


async def eventually(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), 2)


@asynccontextmanager
async def gateway(tmp_path, *, request_timeout=30):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        app = create_app(BridgeSettings(
            port=port, auto_export_extension=False, auto_spawn_tabs=False, max_parallel_tabs=1,
            auto_reset_new_chat=False, generated_dir=str(tmp_path),
            response_store_dir=str(tmp_path / "store"), request_timeout_seconds=request_timeout,
        ))
        browser = Browser(app.state.hub)
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_config=None, access_log=False,
            timeout_graceful_shutdown=1, ws="none", http="h11",
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        writers = []

        browser.port = port
        async def post(path, text, *, stream=False, target=port):
            payload = {"input": text} if path == "/v1/responses" else {
                "messages": [{"role": "user", "content": text}],
            }
            body = json.dumps(dict(payload, stream=stream, model="gemini-4-carbon")).encode()
            reader, writer = await asyncio.open_connection("127.0.0.1", target)
            writers.append(writer)
            writer.write((
                f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{target}\r\nUser-Agent: codex-cli/test\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode() + body)
            await writer.drain()
            return reader, writer

        try:
            await eventually(lambda: server.started)
            await browser.hub.register_websocket(browser, client_id="fake")
            await browser.hub.handle_browser_event("fake", {
                "type": "tab_status", "capabilities": ["multi_tab", "cancel_ack"],
                "tabs": [{"tab_id": 101, "ready": True,
                          "tab_url": "https://vertexaisearch.cloud.google.com/home"}],
            })
            yield browser, post
        finally:
            for writer in writers:
                writer.close()
            server.should_exit = True
            await asyncio.wait_for(task, 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions"])
async def test_nonstream_disconnect_cancels_only_its_request_and_allows_reuse(tmp_path, path):
    async with gateway(tmp_path) as (browser, post):
        _, writer = await post(path, "Abandoned request")
        first = await browser.receive("execute_prompt")
        writer.close()
        await writer.wait_closed()
        cancel = await browser.receive("cancel_request")
        assert cancel["request_id"] == first["request_id"]
        assert browser.hub.status_snapshot()["active_slots_busy"] == 1
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        await eventually(lambda: not browser.hub.status_snapshot()["active_slots_busy"])
        reader, _ = await post(path, "Fresh request")
        fresh = await browser.receive("execute_prompt")
        assert first["request_id"] != fresh["request_id"]
        await browser.event("request_complete", first, reply="STALE")
        await browser.event("request_complete", fresh, reply="FRESH")
        reply = await asyncio.wait_for(reader.read(), 2)
        assert reply.startswith(b"HTTP/1.1 200") and b"FRESH" in reply and b"STALE" not in reply
        assert browser.commands.empty()


@pytest.mark.asyncio
async def test_disconnect_while_queued_does_not_cancel_the_active_turn(tmp_path):
    async with gateway(tmp_path) as (browser, post):
        reader, _ = await post("/v1/responses", "First request")
        first = await browser.receive("execute_prompt")
        _, writer = await post("/v1/responses", "Abandon while waiting")
        await eventually(lambda: browser.hub.status_snapshot()["queued_requests"] == 1)
        writer.close()
        await writer.wait_closed()
        await eventually(lambda: browser.hub.status_snapshot()["queued_requests"] == 0)
        assert browser.hub.status_snapshot()["in_flight_requests"] == 1
        await browser.event("request_complete", first, reply="FIRST")
        reply = await asyncio.wait_for(reader.read(), 2)
        assert reply.startswith(b"HTTP/1.1 200") and b"FIRST" in reply
        assert browser.commands.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions"])
async def test_connected_nonstream_request_survives_silent_browser(tmp_path, path):
    async with gateway(tmp_path) as (browser, post):
        reader, _ = await post(path, "Normal quiet foreground request")
        command = await browser.receive("execute_prompt")
        await asyncio.sleep(0.35)
        assert browser.hub.status_snapshot()["in_flight_requests"] == 1
        assert browser.commands.empty()
        await browser.event("request_complete", command, reply="NORMAL")
        reply = await asyncio.wait_for(reader.read(), 2)
        assert reply.startswith(b"HTTP/1.1 200") and b"NORMAL" in reply
        assert browser.commands.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions"])
async def test_stream_disconnect_while_waiting(tmp_path, path):
    async with gateway(tmp_path) as (browser, post):
        reader, writer = await post(path, "Stream", stream=True)
        command = await browser.receive("execute_prompt")
        assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        writer.close()
        await writer.wait_closed()
        cancel = await browser.receive("cancel_request")
        assert cancel["request_id"] == command["request_id"]
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        await eventually(lambda: not browser.hub.status_snapshot()["active_slots_busy"])
        assert browser.commands.empty()


@pytest.mark.asyncio
async def test_disconnect_during_retry_backoff_does_not_resubmit(tmp_path):
    async with gateway(tmp_path) as (browser, post):
        _, writer = await post("/v1/responses", "Interrupted retry")
        cmd = await browser.receive("execute_prompt")
        await browser.event("request_error", cmd, submitted=False, error="等待历史会话输入框就绪超时")
        cancel = await browser.receive("cancel_request")
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        await asyncio.sleep(0.08)
        writer.close()
        await writer.wait_closed()
        await eventually(lambda: not browser.hub.status_snapshot()["active_slots_busy"])
        await asyncio.sleep(1.05)
        assert browser.commands.empty()


@pytest.mark.asyncio
async def test_confirmed_lost_page_never_resends_submitted_prompt(tmp_path):
    async with gateway(tmp_path) as (browser, post):
        reader, _ = await post("/v1/responses", "Lost document")
        cmd = await browser.receive("execute_prompt")
        await browser.event("request_progress", cmd, submitted=True)
        await browser.event("request_lost", cmd)
        cancel = await browser.receive("cancel_request")
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        reply = await asyncio.wait_for(reader.read(), 2)
        assert reply.startswith(b"HTTP/1.1 502")
        assert browser.commands.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["silent", "uncertain"])
async def test_unconfirmed_browser_result_is_not_automatically_replayed(tmp_path, stream, failure):
    async with gateway(tmp_path, request_timeout=0.20) as (browser, post):
        reader, _ = await post("/v1/chat/completions", "One original turn", stream=stream)
        cmd = await browser.receive("execute_prompt")
        await browser.event("request_progress", cmd, submitted=True)
        if failure == "uncertain":
            await browser.event("request_error", cmd, submitted=False,
                                error="ERR_GEMINI_SUBMISSION_UNCERTAIN: 网页未确认发送结果")
        cancel = await browser.receive("cancel_request")
        await browser.event("request_complete", cmd, reply="LATE_DUPLICATE")
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        reply = await asyncio.wait_for(reader.read(), 1)
        assert b"LATE_DUPLICATE" not in reply
        assert b"error" in reply
        assert browser.commands.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["silent", "uncertain"])
async def test_responses_unconfirmed_browser_result_is_not_automatically_replayed(tmp_path, stream, failure):
    async with gateway(tmp_path, request_timeout=0.20) as (browser, post):
        reader, _ = await post("/v1/responses", "One original responses turn", stream=stream)
        cmd = await browser.receive("execute_prompt")
        if failure == "silent":
            await browser.event("request_progress", cmd, submitted=True)
        else:
            await browser.event("request_error", cmd, submitted=False,
                                error="ERR_GEMINI_SUBMISSION_UNCERTAIN: 网页未确认发送结果")
        cancel = await browser.receive("cancel_request")
        await browser.event("request_complete", cmd, reply="LATE_DUPLICATE")
        await browser.event("cancel_request_ack", cancel, cancel_id=cancel["cancel_id"], ok=True)
        reply = await asyncio.wait_for(reader.read(), 1)
        assert b"LATE_DUPLICATE" not in reply
        assert b"error" in reply
        assert browser.commands.empty()
