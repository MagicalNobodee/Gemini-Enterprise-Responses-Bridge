"""FastAPI OpenAI-compatible Gateway for Gemini Enterprise (Vertex AI Search / Agentspace)."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional, Sequence

from pydantic import ValidationError

from fastapi import Depends, FastAPI, Header, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, FileResponse

from bridge_hub import (
    BridgeConnectionLostError,
    BridgeExecutionError,
    BridgeTimeoutError,
    BridgeUnavailableError,
    BrowserBridgeHub,
    extract_vertex_session_id,
)
from config import BridgeSettings
from agent_policy import (CARBON_CONTEXT_WINDOW, CARBON_AUTO_COMPACT_TOKENS,
                          COMPACTION_INSTRUCTIONS, CODING_WORKFLOW, has_coding_tools,
                          has_tool_history, needs_workspace_recheck,
                          reading_diagnostics, split_checkpoint_history)
from context_builder import ConversationContextBuilder, PendingCompactionCleanup, extract_dialogue_title
from dashboard_html import DASHBOARD_HTML, get_dashboard_html
from distribution import (
    DistributionAuthError,
    DistributionManager,
    DistributionQuotaError,
    HOST_TENANT_ID,
    RequestPrincipal,
    extract_client_ip,
    extract_bearer_or_api_key,
    is_direct_local_connection,
    resolve_public_base_url,
)
from tunnel_manager import PublicTunnelManager
from public_status import PublicStatusMonitor, get_public_status_html
from extension_exporter import export_extension_bundle
from gcloud_provider import GCloudUpstreamError, GCloudVertexProvider
from platform_compat import reconfigure_stdio_utf8
from schemas import (
    AVAILABLE_MODELS,
    DEFAULT_MODEL_ID,
    estimate_tokens,
    BridgeCallbackPayload,
    BridgeEventPayload,
    BridgeRegisterRequest,
    ChatCompletionRequest,
    ChatMessage,
    build_chat_completion_chunk,
    build_chat_completion_response,
    build_usage,
    normalize_default_model,
    parse_model_and_session,
    resolve_target_web_model,
)
from media_inputs import (
    FileStore,
    InvalidAttachmentError,
    collect_attachments,
    collect_rebuild_attachments,
    has_any_attachment_parts,
    historical_image_markers,
    reference_historical_images,
    compact_messages_for_store,
    decode_base64_payload,
    parse_multipart_form,
    resolve_mime_and_name,
)
from image_outputs import generate_images
from media_outputs import format_artifacts_markdown, generate_videos, persist_browser_outputs
from responses_api import (
    ResponseStore,
    ResponsesError,
    prepare_request,
    translate_response,
)
from streaming_utils import ClosingStreamingResponse, with_keepalive
from usage_ledger import UsageLedger, classify_turn_task, estimate_attachment_input_tokens, identify_client
from schemas import extract_text_content
from tool_calling import (
    ToolStreamProcessor,
    ToolProtocolError,
    IncompleteReplyError,
    BrowserTaskFailure,
    build_sse_tool_call_deltas,
    build_tool_system_instructions,
    build_response_format_instructions,
    is_tool_generation_enabled,
    normalize_request_tools,
    normalize_tool_choice,
    parse_assistant_output,
    split_text_slices,
)

reconfigure_stdio_utf8()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gemini_bridge.server")


def _classify_failed_turn_kind(exc: BaseException) -> str:
    if isinstance(exc, IncompleteReplyError):
        return "interrupted"
    if isinstance(exc, ToolProtocolError):
        return "protocol_error"
    if isinstance(exc, BrowserTaskFailure):
        return "upstream_task_failure"
    return "interrupted"


_PRE_SUBMIT_RECOVERABLE_BRIDGE_MARKERS = (
    "工作页驱动未就绪",
    "Receiving end does not exist",
    "页面消息响应超时",
    "等待历史会话输入框就绪超时",
    "历史会话页面未加载出任何历史对话记录",
)

_NON_RETRYABLE_BRIDGE_ERROR_MARKERS = (
    "ERR_GEMINI_SUBMISSION_UNCERTAIN",
    "等待 Gemini Enterprise 页面回复超时",
    "网页回复在时限内未完成",
    "提交后仍有附件留在输入框",
    "生成回复的 Gemini 工作页已关闭",
)


def _is_recoverable_pre_submit_bridge_error(exc: BaseException) -> bool:
    if not isinstance(exc, BridgeExecutionError):
        return False
    text = str(exc or "")
    return any(marker in text for marker in _PRE_SUBMIT_RECOVERABLE_BRIDGE_MARKERS)


def _is_non_retryable_bridge_error(exc: BaseException) -> bool:
    if isinstance(exc, (BridgeConnectionLostError, BridgeTimeoutError)):
        return True
    if isinstance(exc, BridgeExecutionError):
        text = str(exc or "")
        return any(marker in text for marker in _NON_RETRYABLE_BRIDGE_ERROR_MARKERS)
    return False


def _trim_continuation_overlap(already_sent: str, continuation: str) -> str:
    if not continuation:
        return ""
    cleaned = re.sub(
        r"^\s*<already_sent_tail>.*?</already_sent_tail>\s*",
        "",
        continuation,
        count=1,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not already_sent or not cleaned:
        return cleaned
    max_overlap = min(len(already_sent), len(cleaned), 240)
    for k in range(max_overlap, 3, -1):
        suffix = already_sent[-k:]
        if suffix.strip() and cleaned.startswith(suffix):
            return cleaned[k:]
    return cleaned


def _local_client(peer_port: int, gateway_port: int) -> str:
    """Resolve only the exact loopback connection, without storing process details."""
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{peer_port}", "-sTCP:ESTABLISHED", "-Fcn"],
            capture_output=True, text=True, errors="replace", timeout=0.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    process = ""
    for line in result.stdout.splitlines():
        if line.startswith("c"):
            process = line[1:]
        elif line == f"n127.0.0.1:{peer_port}->127.0.0.1:{gateway_port}":
            return identify_client(process)
    return "unknown"


def _openai_error_response(
    status_code: int,
    message: str,
    error_type: str = "bridge_error",
    code: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={
            "detail": message,
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": code,
            },
        },
    )


def create_app(
    settings: Optional[BridgeSettings] = None,
    *,
    startup_browser_grace_seconds: float = 0.0,
) -> FastAPI:
    cfg = settings or BridgeSettings.from_env()
    cb_host = "127.0.0.1" if cfg.host in {"0.0.0.0", "::"} else cfg.host
    cb_host_url = f"[{cb_host}]" if (":" in cb_host and not cb_host.startswith("[")) else cb_host
    hub = BrowserBridgeHub(
        include_citations=cfg.include_citations,
        callback_base_url=f"http://{cb_host_url}:{cfg.port}",
        max_parallel_tabs=cfg.max_parallel_tabs,
        auto_spawn_tabs=cfg.auto_spawn_tabs,
        session_affinity_ttl_seconds=cfg.session_affinity_ttl_seconds,
        startup_grace_seconds=startup_browser_grace_seconds,
    )
    context_builder = ConversationContextBuilder(
        default_mode=cfg.context_mode,
        auto_reset_new_chat=cfg.auto_reset_new_chat,
        archive_path=cfg.session_archive_path,
    )
    gcloud = GCloudVertexProvider(cfg)
    price_overrides: Dict[str, Any] = {}
    if cfg.price_overrides_json:
        try:
            loaded_ov = json.loads(cfg.price_overrides_json)
            if isinstance(loaded_ov, dict):
                price_overrides = loaded_ov
        except Exception as exc:
            logger.warning("解析 BRIDGE_PRICE_OVERRIDES_JSON 失败，使用默认参考单价: %s", exc)
    ledger_file = cfg.usage_ledger_path or (str(Path(cfg.generated_dir) / "usage_ledger.json") if cfg.generated_dir else None)
    usage_ledger = UsageLedger(
        storage_path=ledger_file,
        usd_to_cny_rate=cfg.usd_to_cny_rate,
        price_overrides=price_overrides,
    )
    dist_file = cfg.distribution_path or (
        str(Path(cfg.generated_dir) / "client_distribution.json")
        if cfg.generated_dir
        else str(Path(__file__).resolve().parent / "generated" / "client_distribution.json")
    )
    distribution = DistributionManager(
        storage_path=dist_file,
        default_host_reserved_slots=cfg.host_reserved_slots,
    )
    tunnel_file = cfg.tunnel_state_path or str(Path(dist_file).parent / "tunnel_state.json")
    tunnel_manager = PublicTunnelManager(
        target_port=cfg.port,
        state_path=tunnel_file,
        on_url_changed=lambda url: distribution.update_policy(public_base_url=url),
    )
    status_history_file = str(Path(dist_file).parent / "public_status_history.json")
    public_status_monitor = PublicStatusMonitor(storage_path=status_history_file)
    init_tun = tunnel_manager.snapshot()
    if init_tun.get("running") and init_tun.get("active_url") and tunnel_manager.auto_sync_public_url and not distribution.public_base_url:
        distribution.update_policy(public_base_url=str(init_tun["active_url"]))
    _client_var = contextvars.ContextVar("ledger_client", default="unknown")
    _principal_var: contextvars.ContextVar[Optional[RequestPrincipal]] = contextvars.ContextVar(
        "bridge_principal", default=None
    )
    _public_base_url_var: contextvars.ContextVar[str] = contextvars.ContextVar(
        "bridge_public_base_url", default=""
    )
    _permit_held_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
        "bridge_permit_held", default=False
    )
    hub.on_slot_removed = context_builder.drop_slot
    hub.on_slot_migrated = context_builder.migrate_slot_key
    hub.on_slot_evicted = lambda s: context_builder.evict_slot_to_archive(
        s.slot_key,
        fallback_url=s.tab_url or "",
        fallback_explicit_session_id=s.pinned_session_id,
    )
    hub.has_slot_conversation = context_builder.has_active_conversation
    hub.is_slot_ephemeral_probe = context_builder.is_ephemeral_probe_slot
    hub.is_slot_session_active = lambda s: context_builder.is_slot_session_active(s.slot_key, s.to_public_dict())
    _ledger_task_var: contextvars.ContextVar[str] = contextvars.ContextVar("bridge_ledger_task", default="chat")
    _consumed_compactions_var: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
        "bridge_consumed_compactions", default=()
    )
    _latest_compaction_rec_var: contextvars.ContextVar[Optional[PendingCompactionCleanup]] = contextvars.ContextVar(
        "bridge_latest_compaction_rec", default=None
    )
    _inflight_compaction_resets: set[tuple[str, int]] = set()
    _bg_tasks: set[asyncio.Task[Any]] = set()
    context_diagnostics: Dict[str, Any] = {}
    diagnostic_request: Optional[ChatCompletionRequest] = None

    def _extract_input_compaction_tokens(raw_input: Any) -> tuple[str, ...]:
        if not isinstance(raw_input, list):
            return ()
        tokens: list[str] = []
        for item in raw_input:
            if isinstance(item, dict) and item.get("type") == "compaction":
                enc = item.get("encrypted_content")
                if isinstance(enc, str) and enc.strip():
                    tokens.append(enc.strip())
        return tuple(tokens)

    async def _auto_reset_compaction_slot(rec: PendingCompactionCleanup) -> None:
        key = (rec.slot_key, rec.compaction_seq)
        try:
            slot_obj = hub._slots.get(rec.slot_key)
            if slot_obj is None:
                claimed_missing = context_builder.claim_compaction_for_reset(rec.slot_key, rec.compaction_seq)
                if claimed_missing is not None:
                    context_builder.delete_archived_by_vertex_session_id(claimed_missing.vertex_session_id)
                return
            if slot_obj.is_busy or slot_obj.waiting_count > 0 or slot_obj.lock.locked():
                return
            claimed = context_builder.claim_compaction_for_reset(rec.slot_key, rec.compaction_seq)
            if claimed is None:
                return
            context_builder.delete_archived_by_vertex_session_id(claimed.vertex_session_id)
            label = f"#{slot_obj.tab_id}" if slot_obj.tab_id is not None else claimed.slot_key
            try:
                await hub.reset_worker_slot(
                    claimed.slot_key,
                    reason=f"新会话已接管压缩记录，自动重置临时压缩席位 {label}",
                    on_reset_locked=lambda: context_builder.invalidate_session(claimed.slot_key),
                )
            except KeyError:
                context_builder.invalidate_session(claimed.slot_key)
        except RuntimeError as exc:
            logger.debug("Skipped auto-reset on busy compaction slot %s: %s", rec.slot_key, exc)
        except Exception as exc:
            logger.warning("Auto-reset on compaction slot %s failed: %s", rec.slot_key, exc)
        finally:
            _inflight_compaction_resets.discard(key)

    def schedule_compaction_resets(
        records: Sequence[PendingCompactionCleanup],
        *,
        exclude_slot_key: Optional[str] = None,
    ) -> None:
        if not records:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for rec in records:
            if exclude_slot_key and rec.slot_key == exclude_slot_key:
                continue
            key = (rec.slot_key, rec.compaction_seq)
            if key in _inflight_compaction_resets:
                continue
            _inflight_compaction_resets.add(key)
            task = loop.create_task(_auto_reset_compaction_slot(rec))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)

    def _active_model_hint(hub_snap: Dict[str, Any], ctx_mon: Dict[str, Any]) -> str:
        prim_m = str((ctx_mon.get("primary") or {}).get("active_model") or "")
        if prim_m:
            return prim_m
        ac = hub_snap.get("active_client")
        if isinstance(ac, dict) and ac.get("active_model"):
            return str(ac["active_model"])
        for ws_item in hub_snap.get("worker_slots") or []:
            if isinstance(ws_item, dict) and ws_item.get("active_model"):
                return str(ws_item["active_model"])
        return ""

    def sync_and_hydrate_idle_slots() -> bool:
        mutated = False
        for s in list(hub._slots.values()):
            if s.is_busy or s.waiting_count > 0 or s.lock.locked():
                continue
            if context_builder.reconcile_idle_slot_url(
                s.slot_key,
                s.tab_url or "",
                fallback_explicit_session_id=s.pinned_session_id,
            ):
                hub.clear_slot_affinity_only(s)
                mutated = True
        hydrated = context_builder.hydrate_live_slots_from_archive(hub.hydratable_slot_url_map())
        for h_slot_key, h_sid in hydrated.items():
            hub.restore_slot_affinity(
                h_slot_key,
                h_sid,
                last_used_at=context_builder.get_slot_last_updated_at(h_slot_key),
                owner_tenant_id=context_builder.get_slot_tenant_id(h_slot_key),
            )
            mutated = True
        return mutated

    def _effective_pool_capacity() -> int:
        ready_cnt = len(hub.list_ready_slot_keys())
        if ready_cnt > 0:
            return ready_cnt
        if gcloud.is_configured() and cfg.backend_mode in {"auto", "gcloud"}:
            return 8
        return 0

    def _public_gateway_health() -> tuple[bool, bool]:
        if cfg.backend_mode == "gcloud":
            return gcloud.is_configured(), False
        ready_keys = hub.list_ready_slot_keys()
        if ready_keys:
            busy_cnt = sum(
                1
                for k in ready_keys
                if (slot_obj := hub._slots.get(k)) is not None
                and (slot_obj.is_busy or slot_obj.waiting_count > 0)
            )
            return True, (busy_cnt >= len(ready_keys))
        if hub.has_ready_client():
            return True, False
        if cfg.backend_mode == "auto" and gcloud.is_configured():
            return True, False
        return False, False

    def build_live_ledger_snapshot(include_catalog: bool = False, hub_snap: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if sync_and_hydrate_idle_slots():
            hub_snap = hub.status_snapshot()
        snap = hub_snap if hub_snap is not None else hub.status_snapshot()
        ctx_mon = context_builder.get_context_snapshot(snap.get("worker_slots") or [])
        for slot_entry in ctx_mon.get("slots") or []:
            if isinstance(slot_entry, dict):
                slot_entry["tenant_name"] = distribution.get_tenant_label(slot_entry.get("tenant_id"))
        hint = _active_model_hint(snap, ctx_mon)
        pool_cap = len(hub.list_ready_slot_keys())
        return {
            "usage": usage_ledger.snapshot(
                active_model_hint=hint,
                default_model=cfg.default_model,
                include_catalog=include_catalog,
            ),
            "context_monitor": ctx_mon,
            "distribution": distribution.snapshot(include_secrets=True, pool_capacity=pool_cap),
            "tunnel": tunnel_manager.snapshot(),
            "sessions_overview": context_builder.list_sessions_overview(
                snap.get("worker_slots") or [],
                tenant_label_fn=distribution.get_tenant_label,
                limit=100,
            ),
        }

    def prompt_for_usage(request: ChatCompletionRequest) -> str:
        # Count the full logical context, even when only a delta is sent to the web.
        system_text, dialogue = context_builder._normalize_messages(request.messages)
        sections = [system_text, *(text for _, text in dialogue),
                    build_tool_system_instructions(request.tools or [], request.tool_choice, request.parallel_tool_calls),
                    build_response_format_instructions(request.response_format)]
        if (has_coding_tools(request.tools) and is_tool_generation_enabled(request.tools or [], request.tool_choice)
                and "[Coding workflow]" not in system_text):
            sections.append(CODING_WORKFLOW)
        return "\n\n".join(filter(None, sections))

    def record_context(request: ChatCompletionRequest, prepared, attachments=(), historical_images=(), *, text_tokens: int) -> None:
        if not current_principal().is_host:
            return
        nonlocal diagnostic_request
        diagnostic_request = request
        context_diagnostics.clear()
        context_diagnostics.update(
            model=request.model or cfg.default_model, strategy=prepared.strategy_used,
            reset_chat=prepared.reset_chat, web_prompt_characters=len(prepared.prompt),
            estimated_logical_input_tokens=text_tokens,
            uploaded_attachments=sum(att["id"] in prepared.prompt for att in attachments),
            historical_images_referenced=len(historical_images),
            **reading_diagnostics(request.messages),
        )

    def record_reply_protocol(parsed, session_key, request):
        if diagnostic_request is request:
            context_diagnostics["reply_protocol"] = parsed.protocol
        if parsed.has_tool_calls:
            logger.info("Accepted client tool reply: protocol=%s slot=%s calls=%d argument_chars=%d",
                        parsed.protocol, session_key, len(parsed.tool_calls),
                        sum(len(call["function"]["arguments"]) for call in parsed.tool_calls))

    @asynccontextmanager
    async def conversation_slot(
        *,
        request_messages,
        model_name: str,
        explicit_session_id: Optional[str],
        tools_active: bool,
        queue_timeout: float,
        ephemeral_probe: bool = False,
        ephemeral_compaction: bool = False,
        tenant_id: str = HOST_TENANT_ID,
        strict_session_affinity: bool = False,
    ):
        sync_and_hydrate_idle_slots()

        ready_keys = hub.list_ready_slot_keys()
        matching_slots = (
            []
            if (ephemeral_probe or ephemeral_compaction)
            else context_builder.find_matching_slots(
                ready_keys,
                request_messages,
                model=model_name,
                tenant_id=tenant_id,
            )
        )
        if strict_session_affinity:
            matching_slots = [k for k in matching_slots if hub._slots[k].pinned_session_id == explicit_session_id]
        aff_slot = None if (ephemeral_probe or ephemeral_compaction) else hub.get_affinity_slot_key(explicit_session_id)
        aff_has_live_conv = bool(
            aff_slot
            and aff_slot in ready_keys
            and context_builder.has_active_conversation(aff_slot)
        )
        archived_match = None
        if not (ephemeral_probe or ephemeral_compaction) and not aff_has_live_conv and not matching_slots:
            archived_match = context_builder.find_archived_session(
                request_messages,
                model=model_name,
                explicit_session_id=explicit_session_id,
                tenant_id=tenant_id,
                strict_session_affinity=strict_session_affinity,
            )

        ephemeral_aux = bool(
            ephemeral_compaction
            or (
                not strict_session_affinity
                and not tools_active
                and (
                    (aff_slot and context_builder.has_active_tool_session(aff_slot))
                    or any(context_builder.has_active_tool_session(k) for k in matching_slots)
                    or (
                        archived_match is not None
                        and bool(archived_match.tools_fp)
                        and len(archived_match.turns) >= 2
                    )
                )
            )
        )
        if ephemeral_aux:
            matching_slots = [
                k for k in matching_slots if not context_builder.has_active_tool_session(k)
            ]
            archived_match = None

        aff_slot_obj = hub._slots.get(aff_slot) if aff_slot else None
        has_compaction_resume = bool(
            _consumed_compactions_var.get()
            or context_builder.has_compaction_summary(request_messages)
        )
        avoid_affinity_slot = bool(
            not (strict_session_affinity or ephemeral_probe or ephemeral_compaction or ephemeral_aux)
            and tools_active
            and aff_slot_obj is not None
            and aff_slot in ready_keys
            and aff_slot not in matching_slots
            and context_builder.has_active_tool_session(aff_slot)
            and not context_builder.has_pending_recovery(aff_slot)
            and not has_compaction_resume
            and time.time() < aff_slot_obj.pending_tool_call_until
        )

        effective_sid = None if (ephemeral_aux or ephemeral_probe) else explicit_session_id
        async with hub.acquire_slot(
            explicit_session_id=explicit_session_id,
            matching_slot_keys=matching_slots,
            queue_timeout=queue_timeout,
            ephemeral_aux=ephemeral_aux,
            preferred_session_url=archived_match.session_url if archived_match is not None else None,
            ephemeral_probe=ephemeral_probe,
            tenant_id=tenant_id,
            avoid_affinity_slot=avoid_affinity_slot,
            strict_session_affinity=strict_session_affinity and not (ephemeral_probe or ephemeral_compaction),
        ) as slot:
            slot.last_dispatch_submitted = False
            slot.last_dispatch_tab_reset = False
            resumed_from_archive = False
            if ephemeral_probe:
                context_builder.mark_ephemeral_probe_slot(slot.slot_key)
            if strict_session_affinity and effective_sid:
                # The chosen slot and the thread archive may have changed while the request queued.
                bound = context_builder.has_thread_binding(slot.slot_key, effective_sid, tenant_id)
                mounted_vsid = extract_vertex_session_id(context_builder.get_session_url(slot.slot_key))
                live_vsid = extract_vertex_session_id(slot.tab_url or "")
                if archived_match or not bound or mounted_vsid != live_vsid:
                    archived_match = context_builder.find_archived_session(
                        request_messages, model=model_name, explicit_session_id=effective_sid,
                        tenant_id=tenant_id, strict_session_affinity=True,
                    )
                    if context_builder.has_active_conversation(slot.slot_key) and (
                        not bound or mounted_vsid != live_vsid
                        or (archived_match and archived_match.vertex_session_id != mounted_vsid)
                    ):
                        context_builder.evict_slot_to_archive(slot.slot_key)
            if archived_match is not None and not context_builder.has_active_conversation(slot.slot_key):
                resumed_ok = await hub.navigate_slot_to_session(slot, archived_match.session_url)
                if resumed_ok:
                    context_builder.restore_archived_to_slot(
                        slot.slot_key,
                        archived_match,
                        explicit_session_id=effective_sid,
                        session_url=slot.tab_url or archived_match.session_url,
                    )
                    resumed_from_archive = True
                else:
                    if strict_session_affinity and effective_sid:
                        raise BridgeUnavailableError("暂时无法打开此 Codex 会话原有的 Gemini 聊天，请稍后重试。")
                    if slot.last_open_session_redirected:
                        context_builder.delete_archived_session(archived_match.archive_key)
                    context_builder.mark_slot_evicted_vsid(
                        slot.slot_key, archived_match.vertex_session_id
                    )
                    context_builder.invalidate_session(slot.slot_key)
            try:
                yield slot, effective_sid, resumed_from_archive
            except BaseException as exc:
                err_kind = _classify_failed_turn_kind(exc)
                preserved = context_builder.record_failed_turn(
                    slot.slot_key,
                    kind=err_kind,
                    reason=str(exc),
                    submitted=bool(slot.last_dispatch_submitted),
                    tab_reset=bool(slot.last_dispatch_tab_reset),
                    verified_session_id=effective_sid if strict_session_affinity else None,
                    fallback_session_url=slot.tab_url or "",
                )
                if isinstance(exc, (ToolProtocolError, BrowserTaskFailure)):
                    logger.warning(
                        "Rejected browser reply on slot=%s (preserved=%s): %s",
                        slot.slot_key,
                        preserved,
                        exc,
                    )
                    hub.record_reply_error(slot, str(exc))
                slot.pending_tool_call_until = (
                    time.time() + 60.0
                    if preserved and context_builder.has_active_tool_session(slot.slot_key)
                    else 0.0
                )
                raise

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if cfg.auto_export_extension:
            try:
                ext_path = export_extension_bundle(Path(__file__).resolve().parent)
                logger.info("Chrome/Edge MV3 扩展目录已就绪: %s", ext_path)
            except Exception as exc:  # pragma: no cover
                logger.warning("自动导出 extension 目录失败（不影响主目录加载）: %s", exc)
        logger.info(
            "Gemini Enterprise Bridge 已启动: http://%s:%d/ (OpenAI Base URL: http://%s:%d/v1)",
            cfg.host,
            cfg.port,
            cfg.host,
            cfg.port,
        )
        async def _status_heartbeat_loop() -> None:
            while True:
                try:
                    is_up, is_busy = _public_gateway_health()
                    ledger_stats = public_status_monitor._extract_sanitized_ledger_metrics(
                        usage_ledger, time.time()
                    )
                    public_status_monitor.record_sample(
                        online=is_up,
                        busy=is_busy,
                        latest_chat_ms=ledger_stats.get("gateway_chat_ms"),
                    )
                except Exception:
                    pass
                await asyncio.sleep(60.0)

        heartbeat_task = asyncio.create_task(_status_heartbeat_loop())
        try:
            yield
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            response_store.close()
            context_builder.close()

    app = FastAPI(
        title="Gemini Enterprise Web-to-API Bridge",
        version="1.0.0",
        description="Browser-in-the-loop OpenAI-compatible proxy for Google Cloud Vertex AI Search / Agentspace",
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.hub = hub
    app.state.context_builder = context_builder
    app.state.gcloud = gcloud
    app.state.usage_ledger = usage_ledger
    app.state.distribution = distribution
    app.state.tunnel = tunnel_manager
    app.state.tunnel_manager = tunnel_manager
    app.state.public_status_monitor = public_status_monitor
    image_output_dir = Path(cfg.generated_dir) if cfg.generated_dir else (Path(__file__).resolve().parent / "generated")
    file_store = FileStore(image_output_dir)
    response_store = ResponseStore(file_store=file_store, directory=cfg.response_store_dir,
                                   ttl_seconds=cfg.response_store_ttl_seconds)
    app.state.image_output_dir = image_output_dir
    app.state.file_store = file_store
    app.state.response_store = response_store
    callback_origin = f"http://{cb_host_url}:{cfg.port}"

    def current_principal() -> RequestPrincipal:
        return _principal_var.get() or RequestPrincipal()

    def current_public_base_url() -> str:
        return _public_base_url_var.get() or callback_origin

    def _unscope_session_header(scoped_sid: Optional[str], principal_obj: RequestPrincipal) -> Optional[str]:
        if not scoped_sid:
            return None
        if principal_obj.is_host:
            return scoped_sid
        prefix = f"{principal_obj.tenant_id}::"
        return scoped_sid[len(prefix):] if scoped_sid.startswith(prefix) else scoped_sid

    class _StreamPermitLease:
        def __init__(self, principal_obj: RequestPrincipal, model_req: Optional[str]) -> None:
            self._principal = principal_obj
            self._model = model_req
            self._cm = None
            self._entered = False
            self._prev_held = False

        async def enter(self) -> "_StreamPermitLease":
            if _permit_held_var.get():
                return self
            self._cm = distribution.acquire_execution_permit(
                self._principal,
                requested_model=self._model,
                capacity_provider=_effective_pool_capacity,
                queue_timeout=cfg.queue_timeout_seconds,
            )
            await self._cm.__aenter__()
            self._prev_held = _permit_held_var.get()
            _permit_held_var.set(True)
            self._entered = True
            return self

        async def close(self) -> None:
            if not self._entered or self._cm is None:
                return
            self._entered = False
            _permit_held_var.set(self._prev_held)
            await self._cm.__aexit__(None, None, None)

    @asynccontextmanager
    async def acquire_request_permit(
        principal_obj: RequestPrincipal,
        requested_model: Optional[str] = None,
    ) -> AsyncIterator[None]:
        lease = _StreamPermitLease(principal_obj, requested_model)
        await lease.enter()
        try:
            yield
        finally:
            await lease.close()

    def _record_request_with_tenant(
        principal_obj: RequestPrincipal,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        t_label = "本机直连" if principal_obj.is_host else f"客户端 · {principal_obj.name}"
        clean_sid = _unscope_session_header(kwargs.pop("session_id", None), principal_obj) or ""
        rec = usage_ledger.record_request(
            client=_client_var.get(),
            tenant_id=principal_obj.tenant_id,
            tenant_name=t_label,
            client_ip=principal_obj.client_ip,
            session_id=clean_sid,
            **kwargs,
        )
        distribution.record_usage(
            principal_obj,
            prompt_tokens=int(kwargs.get("prompt_tokens") or 0),
            completion_tokens=int(kwargs.get("completion_tokens") or 0),
            cost_usd=float(rec.get("cached_equivalent_cost_usd") or 0.0),
            model=str(kwargs.get("requested_model") or ""),
            session_id=clean_sid,
            error=False,
        )
        return rec

    def _extract_messages_preview(messages: Sequence[ChatMessage]) -> str:
        for msg in reversed(list(messages or ())):
            role = (msg.role or "").strip().lower()
            if role == "user":
                raw = msg.text_content().strip()
                if not raw:
                    continue
                title = extract_dialogue_title([("user", raw)])
                if title:
                    return title[:140]
                cleaned = re.sub(r"\s+", " ", raw).strip()
                return cleaned[:140]
            if role == "tool":
                t_name = (msg.name or "工具").strip()
                raw_t = re.sub(r"\s+", " ", msg.text_content().strip())
                return f"[{t_name} 返回结果] {raw_t[:110]}"
        return ""

    def _extract_reply_preview(content: Optional[str], tool_calls: Optional[Sequence[Dict[str, Any]]] = None) -> str:
        parts: list[str] = []
        if tool_calls:
            names = [
                str((tc.get("function") or {}).get("name") or "tool")
                for tc in tool_calls[:3]
                if isinstance(tc, dict)
            ]
            suffix = "..." if len(tool_calls) > 3 else ""
            parts.append(f"[调用 {len(tool_calls)} 项工具: {', '.join(names)}{suffix}]")
        txt = re.sub(r"\s+", " ", (content or "").strip())
        if txt:
            parts.append(txt[:150])
        return " ".join(parts)[:180]

    def _should_audit_rejected_path(path: str) -> bool:
        p = (path or "").lower()
        if not p:
            return False
        return any(
            p.endswith(seg) or seg in p
            for seg in ("/chat/completions", "/responses", "/images/", "/videos/", "/audio/")
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def private_network_access_middleware(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        if request.headers.get("access-control-request-private-network") == "true":
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

    async def verify_api_key(
        http_request: Request,
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> RequestPrincipal:
        principal = distribution.authenticate_request(
            http_request,
            master_api_key=cfg.api_key,
            authorization=authorization,
            x_api_key=x_api_key,
        )
        _principal_var.set(principal)
        # Keep source independent of endpoint, model and permission checks.
        headers = http_request.headers
        client = identify_client(principal.name) if not principal.is_host else "unknown"
        if client == "unknown":
            explicit = headers.get("x-bridge-client", "").strip().lower()
            client = "dashboard" if explicit == "dashboard" else identify_client(explicit)
        if client == "unknown":
            client = identify_client(headers.get("originator", "") + " " + headers.get("user-agent", ""))
        peer = http_request.client
        server_addr = http_request.scope.get("server")
        if (client == "unknown" and sys.platform == "darwin" and principal.is_host
                and http_request.method == "POST" and peer and peer.host == "127.0.0.1"
                and peer.port and server_addr and server_addr[1]):
            client = await asyncio.to_thread(_local_client, peer.port, server_addr[1])
        _client_var.set(client)
        _public_base_url_var.set(
            resolve_public_base_url(http_request, distribution.public_base_url, callback_origin)
        )
        return principal

    async def require_local_admin(http_request: Request) -> None:
        if not is_direct_local_connection(http_request):
            raise DistributionAuthError(
                "主机管理控制台与内部桥接端点仅限本机直连访问，已拦截外部代理或隧道请求。",
                status_code=403,
                code="local_admin_only",
            )
        caller_tok = extract_bearer_or_api_key(
            http_request.headers.get("authorization"),
            http_request.headers.get("x-api-key"),
        )
        if caller_tok.startswith("sk-geb-"):
            raise DistributionAuthError(
                "客户端共享密钥无权访问主机管理端点。",
                status_code=403,
                code="client_key_forbidden_on_admin",
            )

    @app.exception_handler(DistributionAuthError)
    async def distribution_auth_exception_handler(req: Request, exc: DistributionAuthError) -> JSONResponse:
        if _should_audit_rejected_path(req.url.path):
            p_obj = _principal_var.get() or getattr(exc, "principal", None)
            if p_obj is not None and not p_obj.is_host:
                distribution.record_usage(p_obj, error=True)
            t_id = p_obj.tenant_id if p_obj else "external_unauth"
            t_name = ("本机直连" if p_obj.is_host else f"客户端 · {p_obj.name}") if p_obj else "未授权外部请求"
            usage_ledger.record_failed_request(
                client=_client_var.get(),
                task_type="responses" if "/responses" in req.url.path else "chat",
                tenant_id=t_id,
                tenant_name=t_name,
                client_ip=p_obj.client_ip if p_obj else extract_client_ip(req),
                status="forbidden",
                status_code=exc.status_code,
                error_code=exc.code,
                error_message=exc.message,
            )
        return _openai_error_response(
            status_code=exc.status_code,
            message=exc.message,
            error_type="authentication_error" if exc.status_code == 401 else "permission_error",
            code=exc.code,
        )

    @app.exception_handler(DistributionQuotaError)
    async def distribution_quota_exception_handler(req: Request, exc: DistributionQuotaError) -> JSONResponse:
        if _should_audit_rejected_path(req.url.path):
            p_obj = _principal_var.get() or RequestPrincipal()
            t_name = "本机直连" if p_obj.is_host else f"客户端 · {p_obj.name}"
            distribution.record_usage(p_obj, error=True)
            usage_ledger.record_failed_request(
                client=_client_var.get(),
                task_type="responses" if "/responses" in req.url.path else "chat",
                tenant_id=p_obj.tenant_id,
                tenant_name=t_name,
                client_ip=p_obj.client_ip,
                status="rate_limited",
                status_code=exc.status_code,
                error_code=exc.code,
                error_message=exc.message,
            )
        hdrs = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return _openai_error_response(
            status_code=exc.status_code,
            message=exc.message,
            error_type="rate_limit_error",
            code=exc.code,
            headers=hdrs,
        )

    @app.exception_handler(PermissionError)
    async def permission_exception_handler(_req: Request, _exc: PermissionError) -> JSONResponse:
        return _openai_error_response(
            status_code=401,
            message="API Key 校验未通过，请检查客户端 Authorization Bearer 配置。",
            error_type="invalid_request_error",
            code="invalid_api_key",
        )

    # ------------------------------------------------------------------
    # Dashboard & Health Endpoints
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, include_in_schema=False, dependencies=[Depends(require_local_admin)])
    async def root_dashboard() -> HTMLResponse:
        return HTMLResponse(content=get_dashboard_html())

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "browser_connected": hub.has_ready_client(),
            "gcloud_configured": gcloud.is_configured(),
            "backend_mode": cfg.backend_mode,
        }

    @app.get("/status", response_class=HTMLResponse, include_in_schema=False)
    async def public_status_page() -> HTMLResponse:
        return HTMLResponse(
            content=get_public_status_html(),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.api_route("/status/ping", methods=["GET", "HEAD"], include_in_schema=False)
    async def public_status_ping(http_request: Request) -> JSONResponse:
        if not is_direct_local_connection(http_request):
            req_orig = resolve_public_base_url(http_request, distribution.public_base_url, callback_origin)
            tunnel_manager.note_verified_external_traffic(req_orig)
        online, busy = _public_gateway_health()
        code = 200 if online else 503
        return JSONResponse(
            status_code=code,
            content={
                "status": "ok" if online else "offline",
                "online": online,
                "busy": busy,
                "ts": int(time.time()),
            },
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Access-Control-Allow-Origin": "*",
            },
        )

    def _resolve_effective_public_origin(http_request: Request) -> str:
        tun_snap = tunnel_manager.snapshot()
        active_tun_url = str(tun_snap.get("active_url") or "").strip() if tun_snap.get("running") else ""
        req_origin = resolve_public_base_url(http_request, distribution.public_base_url, callback_origin)
        if is_direct_local_connection(http_request) and (active_tun_url or distribution.public_base_url):
            return active_tun_url or distribution.public_base_url
        return req_origin

    @app.get("/api/public/status", include_in_schema=False)
    async def api_public_status(http_request: Request) -> JSONResponse:
        online, busy = _public_gateway_health()
        is_local_req = is_direct_local_connection(http_request)
        eff_origin = _resolve_effective_public_origin(http_request)
        if not is_local_req:
            tunnel_manager.note_verified_external_traffic(eff_origin)
        tun_snap = tunnel_manager.snapshot()
        last_probe = tun_snap.get("last_probe") if isinstance(tun_snap.get("last_probe"), dict) else None
        probe_matches_origin = bool(
            last_probe
            and eff_origin
            and str(last_probe.get("public_url") or "").rstrip("/") == eff_origin.rstrip("/")
        )
        srv_probe_ms = (
            int(last_probe["latency_ms"])
            if (probe_matches_origin and last_probe.get("health_ok") and last_probe.get("latency_ms"))
            else None
        )
        local_only_view = bool(
            is_local_req and not tun_snap.get("running") and not (distribution.public_base_url or "").strip()
        )
        tunnel_probe_failed = bool(
            is_local_req and probe_matches_origin and (last_probe.get("health_ok") is False)
        )
        payload = public_status_monitor.build_public_snapshot(
            online=online,
            busy=busy,
            public_origin=eff_origin,
            usage_ledger=usage_ledger,
            server_probe_ms=srv_probe_ms,
            local_only_view=local_only_view,
            tunnel_probe_failed=tunnel_probe_failed,
        )
        return JSONResponse(
            status_code=200,
            content=payload,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Access-Control-Allow-Origin": "*",
            },
        )

    @app.post("/api/public/network-map", include_in_schema=False)
    async def api_public_network_map(http_request: Request) -> JSONResponse:
        eff_origin = _resolve_effective_public_origin(http_request)
        # Only allow force-bypassing the 90s cache from local host admin
        allow_force = is_direct_local_connection(http_request) and (
            http_request.query_params.get("force") == "1"
        )
        try:
            res = await public_status_monitor.run_network_map_probe(eff_origin, force=allow_force)
        except Exception as exc:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "detail": f"分布式硬件节点拨测暂时繁忙：{exc}"},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            status_code=200 if res.get("ok") else 400,
            content=res,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Access-Control-Allow-Origin": "*",
            },
        )

    @app.get("/api/status", dependencies=[Depends(require_local_admin)])
    async def api_status() -> Dict[str, Any]:
        hub_snap = hub.status_snapshot()
        live_ledger = build_live_ledger_snapshot(include_catalog=False, hub_snap=hub_snap)
        oob_compactions = context_builder.find_out_of_band_superseded_compactions()
        if oob_compactions:
            schedule_compaction_resets(oob_compactions)
        ctx_mon = live_ledger.get("context_monitor") or {}
        ctx_slots = ctx_mon.get("slots") or []
        working_tab_ids = [
            int(s["tab_id"])
            for s in ctx_slots
            if isinstance(s, dict)
            and s.get("tab_id") is not None
            and (bool(s.get("busy")) or bool(s.get("session_active")) or int(s.get("waiting_count") or 0) > 0)
        ]
        hub_snap["working_slots"] = int(ctx_mon.get("working_session_count") or 0)
        await hub.push_working_tabs_if_changed(working_tab_ids)
        return {
            "status": "ok",
            "server_pid": os.getpid(),
            "backend_mode": cfg.backend_mode,
            "context_mode": cfg.context_mode,
            "default_model": cfg.default_model,
            "api_key_required": bool(cfg.api_key),
            "context": {"carbon_model_capacity": CARBON_CONTEXT_WINDOW,
                        "carbon_checkpoint_budget": CARBON_AUTO_COMPACT_TOKENS,
                        "checkpoint_policy": "Local coding stability budget; Enterprise web threshold unpublished",
                        "token_count_source": "local_estimate_not_google_usage",
                        "last_request": dict(context_diagnostics)},
            "gcloud_configured": gcloud.is_configured(),
            "hub": hub_snap,
            "usage": live_ledger["usage"],
            "context_monitor": live_ledger["context_monitor"],
            "distribution": live_ledger["distribution"],
            "tunnel": live_ledger["tunnel"],
            "sessions_overview": live_ledger["sessions_overview"],
        }

    @app.get("/api/usage", dependencies=[Depends(require_local_admin)])
    async def api_usage() -> Dict[str, Any]:
        live_ledger = build_live_ledger_snapshot(include_catalog=True)
        return {
            "status": "ok",
            "usage": live_ledger["usage"],
            "context_monitor": live_ledger["context_monitor"],
            "distribution": live_ledger["distribution"],
            "tunnel": live_ledger["tunnel"],
            "sessions_overview": live_ledger["sessions_overview"],
        }

    @app.post("/api/slots/reset", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_reset_worker_slot(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        slot_key = str((body or {}).get("slot_key") or "").strip()
        if not slot_key:
            return JSONResponse(status_code=400, content={"ok": False, "detail": "缺少席位标识 slot_key"})
        existing_slot = hub._slots.get(slot_key)
        if existing_slot is not None:
            if (
                existing_slot.is_busy
                or existing_slot.waiting_count > 0
                or context_builder.is_slot_session_active(slot_key, existing_slot.to_public_dict())
            ):
                return JSONResponse(
                    status_code=409,
                    content={
                        "ok": False,
                        "detail": "该工作席位正在执行任务中，请等待本轮任务完成后再开启新对话",
                    },
                )
            context_builder.evict_slot_to_archive(
                slot_key,
                fallback_url=existing_slot.tab_url or "",
                fallback_explicit_session_id=existing_slot.pinned_session_id,
            )
        try:
            result = await hub.reset_worker_slot(
                slot_key,
                on_reset_locked=lambda: context_builder.invalidate_session(slot_key),
            )
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "detail": str(exc)})
        context_builder.invalidate_session(slot_key)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/extension/reload", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_reload_extension() -> JSONResponse:
        try:
            result = await hub.reload_connected_extensions()
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "detail": str(exc)})
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/seats/limit", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_set_seats_limit(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_limit = (body or {}).get("max_parallel_tabs")
        if raw_limit is None:
            return JSONResponse(status_code=400, content={"ok": False, "detail": "缺少参数 max_parallel_tabs"})
        if isinstance(raw_limit, bool):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "max_parallel_tabs 必须为 1~200 的整数"})
        try:
            if isinstance(raw_limit, str):
                trimmed = raw_limit.strip()
                if not trimmed or not trimmed.lstrip("-").isdigit():
                    raise ValueError("not integer")
                parsed = int(trimmed)
            elif isinstance(raw_limit, int):
                parsed = raw_limit
            elif isinstance(raw_limit, float) and raw_limit.is_integer():
                parsed = int(raw_limit)
            else:
                raise ValueError("not integer")
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "max_parallel_tabs 必须为 1~200 的整数"})
        if parsed < 1 or parsed > 200:
            return JSONResponse(status_code=400, content={"ok": False, "detail": "席位上限范围应为 1~200"})
        result = await hub.set_max_parallel_tabs(parsed)
        return JSONResponse(status_code=200, content={**result, "hub": hub.status_snapshot()})

    # ------------------------------------------------------------------
    # Public API Distribution & Multi-Client Admin Endpoints (Local Only)
    # ------------------------------------------------------------------

    @app.get("/api/distribution", dependencies=[Depends(require_local_admin)])
    async def api_get_distribution() -> Dict[str, Any]:
        return {
            "status": "ok",
            "tunnel": tunnel_manager.snapshot(),
            **distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
        }

    @app.get("/api/tunnel", dependencies=[Depends(require_local_admin)])
    async def api_get_tunnel() -> Dict[str, Any]:
        return {
            "ok": True,
            "tunnel": tunnel_manager.snapshot(),
            "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
        }

    @app.post("/api/tunnel/start", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_start_tunnel(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            snap = await tunnel_manager.start(
                mode=str(body.get("mode") or "quick") if "mode" in body else None,
                named_tunnel_token=str(body.get("named_tunnel_token") or "") if "named_tunnel_token" in body else None,
                named_public_url=str(body.get("named_public_url") or "") if "named_public_url" in body else None,
                auto_sync_public_url=bool(body["auto_sync_public_url"]) if "auto_sync_public_url" in body else None,
                restart=bool(body.get("restart", False)),
            )
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "detail": str(exc),
                    "tunnel": tunnel_manager.snapshot(),
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "tunnel": snap,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/tunnel/stop", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_stop_tunnel(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        clear_url = bool((body or {}).get("clear_public_url", False)) if isinstance(body, dict) else False
        snap = await asyncio.to_thread(tunnel_manager.stop, clear_public_url=clear_url)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "tunnel": snap,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/tunnel/probe", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_probe_tunnel(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        pub_url = str(body.get("public_url") or "").strip() or distribution.public_base_url
        sample_key = str(body.get("sample_api_key") or "").strip() or None
        if not sample_key:
            dist_snap = distribution.snapshot(include_secrets=True)
            for c_item in dist_snap.get("clients") or []:
                if c_item.get("enabled") and not c_item.get("expired") and c_item.get("api_key"):
                    sample_key = str(c_item["api_key"])
                    break
        try:
            probe_res = await tunnel_manager.probe_and_recover(
                pub_url or None,
                sample_api_key=sample_key,
                can_restart=lambda: not any(
                    hub.status_snapshot().get(key)
                    for key in ("in_flight_requests", "queued_requests")
                ),
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "detail": str(exc)})
        return JSONResponse(
            status_code=200,
            content={
                "ok": bool(probe_res.get("ok")),
                "probe": probe_res,
                "tunnel": tunnel_manager.snapshot(),
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.get("/api/sessions", dependencies=[Depends(require_local_admin)])
    async def api_list_sessions(tenant_id: Optional[str] = None) -> Dict[str, Any]:
        hub_snap = hub.status_snapshot()
        items = context_builder.list_sessions_overview(
            hub_snap.get("worker_slots") or [],
            tenant_label_fn=distribution.get_tenant_label,
            limit=150,
        )
        if tenant_id and tenant_id.strip():
            items = [x for x in items if x.get("tenant_id") == tenant_id.strip()]
        return {"ok": True, "sessions": items}

    @app.post("/api/sessions/delete", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_delete_session(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "请求格式错误"})
        session_ref = str(body.get("session_ref") or "").strip()
        tenant_purge = str(body.get("purge_tenant_id") or "").strip()
        if tenant_purge:
            ev_res = hub.evict_tenant_slots(tenant_purge, abort_inflight=bool(body.get("abort_inflight", False)))
            pg_res = context_builder.purge_tenant_sessions(tenant_purge, include_archive=True)
            return JSONResponse(status_code=200, content={"ok": True, **ev_res, **pg_res})
        if session_ref.startswith("archive:"):
            akey = session_ref[len("archive:"):]
            context_builder.delete_archived_session(akey)
            return JSONResponse(status_code=200, content={"ok": True, "deleted": session_ref})
        if session_ref.startswith("slot:"):
            skey = session_ref[len("slot:"):]
            slot_obj = hub._slots.get(skey)
            if slot_obj is not None and slot_obj.is_busy and not body.get("force"):
                return JSONResponse(status_code=409, content={"ok": False, "detail": "该席位正在执行任务中，请稍后再试或使用强制中断。"})
            try:
                await hub.reset_worker_slot(
                    skey,
                    on_reset_locked=lambda: context_builder.invalidate_session(skey),
                )
            except KeyError:
                context_builder.invalidate_session(skey)
            except RuntimeError as exc:
                return JSONResponse(status_code=409, content={"ok": False, "detail": str(exc)})
            context_builder.invalidate_session(skey)
            return JSONResponse(status_code=200, content={"ok": True, "deleted": session_ref})
        return JSONResponse(status_code=400, content={"ok": False, "detail": "缺少有效的 session_ref"})
    @app.patch("/api/distribution/policy", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    @app.post("/api/distribution/policy", dependencies=[Depends(require_local_admin), Depends(verify_api_key)], include_in_schema=False)
    async def api_update_distribution_policy(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "请求体格式错误"})
        distribution.update_policy(
            external_access_enabled=body.get("external_access_enabled") if "external_access_enabled" in body else None,
            host_reserved_slots=body.get("host_reserved_slots") if "host_reserved_slots" in body else None,
            external_queue_timeout_seconds=body.get("external_queue_timeout_seconds") if "external_queue_timeout_seconds" in body else None,
            public_base_url=body.get("public_base_url") if "public_base_url" in body else None,
        )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/distribution/clients", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_create_distribution_client(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "请求体格式错误"})
        raw_models = body.get("allowed_models")
        if isinstance(raw_models, str):
            allowed_models = [m.strip() for m in raw_models.split(",") if m.strip()]
        elif isinstance(raw_models, list):
            allowed_models = [str(m).strip() for m in raw_models if str(m).strip()]
        else:
            allowed_models = []
        raw_ips = body.get("allowed_ips")
        if isinstance(raw_ips, str):
            allowed_ips = [ip.strip() for ip in raw_ips.split(",") if ip.strip()]
        elif isinstance(raw_ips, list):
            allowed_ips = [str(ip).strip() for ip in raw_ips if str(ip).strip()]
        else:
            allowed_ips = []
        try:
            created = distribution.create_client(
                name=str(body.get("name") or ""),
                note=str(body.get("note") or ""),
                max_concurrency=int(body.get("max_concurrency") if body.get("max_concurrency") is not None else 2),
                rpm_limit=int(body.get("rpm_limit") if body.get("rpm_limit") is not None else 30),
                daily_request_limit=int(body.get("daily_request_limit") or 0),
                daily_token_limit=int(body.get("daily_token_limit") or 0),
                daily_cost_limit_usd=float(body.get("daily_cost_limit_usd") or 0.0),
                total_token_limit=int(body.get("total_token_limit") or 0),
                expires_at=int(body.get("expires_at") or 0),
                allowed_models=allowed_models,
                allowed_ips=allowed_ips,
            )
        except (ValueError, TypeError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "detail": str(exc)})
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "client": created,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.patch("/api/distribution/clients/{client_id}", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_update_distribution_client(client_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"ok": False, "detail": "请求体格式错误"})
        allowed_models: Optional[list[str]] = None
        if "allowed_models" in body:
            raw_models = body.get("allowed_models")
            if isinstance(raw_models, str):
                allowed_models = [m.strip() for m in raw_models.split(",") if m.strip()]
            elif isinstance(raw_models, list):
                allowed_models = [str(m).strip() for m in raw_models if str(m).strip()]
            else:
                allowed_models = []
        allowed_ips: Optional[list[str]] = None
        if "allowed_ips" in body:
            raw_ips = body.get("allowed_ips")
            if isinstance(raw_ips, str):
                allowed_ips = [ip.strip() for ip in raw_ips.split(",") if ip.strip()]
            elif isinstance(raw_ips, list):
                allowed_ips = [str(ip).strip() for ip in raw_ips if str(ip).strip()]
            else:
                allowed_ips = []
        try:
            updated = distribution.update_client(
                client_id,
                name=str(body["name"]) if "name" in body and body["name"] is not None else None,
                note=str(body["note"]) if "note" in body and body["note"] is not None else None,
                enabled=bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else None,
                max_concurrency=int(body["max_concurrency"]) if "max_concurrency" in body and body["max_concurrency"] is not None else None,
                rpm_limit=int(body["rpm_limit"]) if "rpm_limit" in body and body["rpm_limit"] is not None else None,
                daily_request_limit=int(body["daily_request_limit"]) if "daily_request_limit" in body and body["daily_request_limit"] is not None else None,
                daily_token_limit=int(body["daily_token_limit"]) if "daily_token_limit" in body and body["daily_token_limit"] is not None else None,
                daily_cost_limit_usd=float(body["daily_cost_limit_usd"]) if "daily_cost_limit_usd" in body and body["daily_cost_limit_usd"] is not None else None,
                total_token_limit=int(body["total_token_limit"]) if "total_token_limit" in body and body["total_token_limit"] is not None else None,
                expires_at=int(body["expires_at"]) if "expires_at" in body and body["expires_at"] is not None else None,
                allowed_models=allowed_models,
                allowed_ips=allowed_ips,
            )
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})
        except (ValueError, TypeError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "detail": str(exc)})
        if body.get("enabled") is False:
            await distribution.abort_client_waiters(client_id)
            hub.evict_tenant_slots(f"client:{client_id}", abort_inflight=bool(body.get("abort_inflight", False)))
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "client": updated,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/distribution/clients/{client_id}/rotate-key", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_rotate_distribution_client_key(client_id: str) -> JSONResponse:
        try:
            rotated = distribution.rotate_client_key(client_id)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "client": rotated,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/distribution/clients/{client_id}/reset-quota", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_reset_distribution_client_quota(client_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        reset_total = bool((body or {}).get("reset_total", False)) if isinstance(body, dict) else False
        try:
            updated = distribution.reset_client_quota(client_id, reset_total=reset_total)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "client": updated,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.post("/api/distribution/clients/{client_id}/disconnect", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_disconnect_distribution_client(client_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        purge_archive = bool((body or {}).get("purge_archive", False)) if isinstance(body, dict) else False
        aborted_waiters = await distribution.abort_client_waiters(client_id)
        tenant_tag = f"client:{client_id}"
        ev_res = hub.evict_tenant_slots(tenant_tag, abort_inflight=True)
        pg_res = context_builder.purge_tenant_sessions(tenant_tag, include_archive=purge_archive)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "aborted_waiters": aborted_waiters,
                **ev_res,
                **pg_res,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    @app.delete("/api/distribution/clients/{client_id}", dependencies=[Depends(require_local_admin), Depends(verify_api_key)])
    async def api_delete_distribution_client(client_id: str) -> JSONResponse:
        if not distribution.delete_client(client_id):
            return JSONResponse(status_code=404, content={"ok": False, "detail": f"未找到客户端：{client_id}"})
        await distribution.abort_client_waiters(client_id)
        tenant_tag = f"client:{client_id}"
        hub.evict_tenant_slots(tenant_tag, abort_inflight=True)
        context_builder.purge_tenant_sessions(tenant_tag, include_archive=True)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "deleted_client_id": client_id,
                "distribution": distribution.snapshot(include_secrets=True, pool_capacity=_effective_pool_capacity()),
            },
        )

    # ------------------------------------------------------------------
    # Browser Extension WebSocket Endpoint
    # ------------------------------------------------------------------

    @app.websocket("/ws/browser")
    async def websocket_browser_endpoint(websocket: WebSocket) -> None:
        if not is_direct_local_connection(websocket):
            await websocket.close(code=1008, reason="Local loopback connection required")
            return
        await websocket.accept()
        query_cid = websocket.query_params.get("client_id")
        query_ext_id = websocket.query_params.get("extension_id") or ""
        client = await hub.register_websocket(
            websocket,
            client_id=query_cid,
            extension_id=query_ext_id,
            worker_id=(websocket.query_params.get("worker_id") or "")[:128],
        )
        logger.info("浏览器扩展前端已挂载 (%s)", client.client_id)
        try:
            while True:
                data = await websocket.receive_json()
                if isinstance(data, dict):
                    await hub.handle_websocket_event(client, websocket, data)
        except WebSocketDisconnect:
            logger.info("浏览器扩展前端已断开连接 (%s)", client.client_id)
        except Exception as exc:
            logger.warning("WebSocket 连接异常结束 (%s): %s", client.client_id, exc)
        finally:
            hub.unregister_client(client.client_id, reason="ws_closed", websocket=websocket)

    # ------------------------------------------------------------------
    # Tampermonkey HTTP Long-Poll Fallback Bridge Endpoints (CSP-immune)
    # ------------------------------------------------------------------

    @app.post("/api/bridge/register", dependencies=[Depends(require_local_admin)])
    async def register_http_bridge(payload: BridgeRegisterRequest) -> Dict[str, Any]:
        state = hub.register_http_client(
            client_id=payload.client_id,
            user_agent=payload.user_agent or "",
            tab_id=payload.tab_id,
            tab_url=payload.tab_url or "",
            tab_title=payload.tab_title or "",
            driver_mode=payload.driver_mode,
            active_model=payload.active_model or "",
        )
        return {"ok": True, "client_id": state.client_id}

    @app.get("/api/bridge/poll", dependencies=[Depends(require_local_admin)])
    async def poll_http_bridge(client_id: str, timeout: float = 18.0) -> Dict[str, Any]:
        bounded = max(1.0, min(timeout, 25.0))
        command = await hub.poll_http_command(client_id=client_id, timeout=bounded)
        return {"ok": True, "command": command}

    @app.post("/api/bridge/event", dependencies=[Depends(require_local_admin)])
    async def receive_http_bridge_event(payload: BridgeEventPayload) -> Dict[str, Any]:
        raw = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        raw["type"] = payload.event
        ack = await hub.handle_browser_event(payload.client_id, raw)
        return {"ok": True, "ack": ack}

    @app.post("/api/bridge/callback", dependencies=[Depends(require_local_admin)])
    async def receive_async_bridge_callback(payload: BridgeCallbackPayload) -> Dict[str, Any]:
        """Unlimited-body HTTP callback endpoint for 100KB+ tool calls & long completions."""
        cid = payload.client_id or ""
        if not cid:
            active = hub.select_active_client()
            cid = active.client_id if active else "http_callback"
        if payload.error:
            await hub.handle_browser_event(
                cid,
                {
                    "type": "request_error",
                    "request_id": payload.request_id,
                    "error": payload.error,
                },
            )
        else:
            await hub.handle_browser_event(
                cid,
                {
                    "type": "request_complete",
                    "request_id": payload.request_id,
                    "tab_id": payload.tab_id,
                    "tab_url": payload.tab_url,
                    "tab_title": payload.tab_title,
                    "reply": payload.reply or "",
                    "output_images": payload.output_images or [],
                    "output_files": payload.output_files or [],
                    "citations": payload.citations or [],
                    "source": payload.source or "http_callback",
                    "active_model": payload.active_model,
                },
            )
        return {"ok": True}

    @app.get("/api/bridge/attachments/{file_id}", dependencies=[Depends(require_local_admin)])
    async def fetch_staged_bridge_attachment(file_id: str) -> Any:
        try:
            meta = file_store.get_meta(file_id)
        except FileNotFoundError:
            return _openai_error_response(404, "附件缓存不存在或已过期。", "invalid_request_error", "file_not_found")
        return FileResponse(meta["path"], media_type=meta["mime_type"], filename=meta["filename"])

    # ------------------------------------------------------------------
    # Agentic Loop & Tool Calling Support
    # ------------------------------------------------------------------

    @app.post("/v1/chat/completions/tools", dependencies=[Depends(verify_api_key)])
    async def chat_tools(
        request: ChatCompletionRequest,
        raw_request: Request,
        x_session_id: Optional[str] = Header(default=None),
        x_bridge_session: Optional[str] = Header(default=None),
    ) -> Any:
        return await chat_completions(
            request=request,
            raw_request=raw_request,
            x_session_id=x_session_id,
            x_bridge_session=x_bridge_session,
        )

    # ------------------------------------------------------------------
    # OpenAI-Compatible /v1/models & /v1/chat/completions
    # ------------------------------------------------------------------

    @app.get("/v1/models", dependencies=[Depends(verify_api_key)])
    @app.get("/models", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def list_models() -> Dict[str, Any]:
        return {
            "object": "list",
            "data": distribution.filter_models_for_principal(current_principal(), AVAILABLE_MODELS),
        }

    def _select_upstream(model_name: str) -> str:
        """Decide between 'browser' and 'gcloud' upstream."""
        lowered = (model_name or "").strip().lower()
        if lowered == "gemini-enterprise-gcloud" or cfg.backend_mode == "gcloud":
            return "gcloud"
        if cfg.backend_mode == "auto":
            if hub.has_ready_client():
                return "browser"
            if gcloud.is_configured():
                return "gcloud"
        return "browser"

    @app.post("/v1/files", dependencies=[Depends(verify_api_key)])
    @app.post("/files", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def upload_file(raw_request: Request) -> Any:
        principal = current_principal()
        ctype = raw_request.headers.get("content-type", "")
        body = await raw_request.body()
        try:
            if "multipart/form-data" in ctype.lower():
                fields, uploaded = parse_multipart_form(ctype, body)
                if not uploaded:
                    raise InvalidAttachmentError("未在表单中找到上传文件字段（file）。")
                item = uploaded[0]
                meta = file_store.save(
                    item["data"],
                    filename=fields.get("filename") or item.get("filename"),
                    declared_mime=item.get("content_type"),
                    purpose=fields.get("purpose") or "user_data",
                    tenant_id=principal.tenant_id,
                )
            else:
                payload = json.loads(body or b"{}")
                raw_data = payload.get("file_data") or payload.get("data") or payload.get("content") or ""
                declared_mime, raw_bytes = decode_base64_payload(raw_data)
                meta = file_store.save(
                    raw_bytes,
                    filename=payload.get("filename"),
                    declared_mime=payload.get("mime_type") or declared_mime,
                    purpose=payload.get("purpose") or "user_data",
                    tenant_id=principal.tenant_id,
                )
            return {k: v for k, v in meta.items() if k not in {"path", "tenant_id"}}
        except (InvalidAttachmentError, ValueError, json.JSONDecodeError) as exc:
            code = getattr(exc, "error_code", "invalid_file_upload")
            return _openai_error_response(400, str(exc), "invalid_request_error", code)

    @app.get("/v1/files", dependencies=[Depends(verify_api_key)])
    @app.get("/files", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def list_uploaded_files(purpose: Optional[str] = None) -> Dict[str, Any]:
        return {
            "object": "list",
            "data": file_store.list_files(purpose=purpose, tenant_id=current_principal().tenant_id),
        }

    @app.get("/v1/files/{file_id}", dependencies=[Depends(verify_api_key)])
    @app.get("/files/{file_id}", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def retrieve_uploaded_file(file_id: str) -> Any:
        try:
            meta = file_store.get_meta(file_id, tenant_id=current_principal().tenant_id)
            return {k: v for k, v in meta.items() if k not in {"path", "tenant_id"}}
        except FileNotFoundError as exc:
            return _openai_error_response(404, str(exc), "invalid_request_error", "file_not_found")

    @app.get("/v1/files/{file_id}/content", dependencies=[Depends(verify_api_key)])
    @app.get("/files/{file_id}/content", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def download_uploaded_file(file_id: str) -> Any:
        try:
            meta = file_store.get_meta(file_id, tenant_id=current_principal().tenant_id)
            return FileResponse(meta["path"], media_type=meta["mime_type"], filename=meta["filename"])
        except FileNotFoundError as exc:
            return _openai_error_response(404, str(exc), "invalid_request_error", "file_not_found")

    @app.delete("/v1/files/{file_id}", dependencies=[Depends(verify_api_key)])
    @app.delete("/files/{file_id}", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def delete_uploaded_file(file_id: str) -> Any:
        if not file_store.delete(file_id, tenant_id=current_principal().tenant_id):
            return _openai_error_response(404, f"文件不存在：{file_id}", "invalid_request_error", "file_not_found")
        return {"id": file_id, "object": "file", "deleted": True}

    async def _run_tracked_image_gen(
        img_payload: Dict[str, Any],
        img_attachments: list[dict[str, Any]],
        explicit_task: Optional[str] = None,
    ) -> Dict[str, Any]:
        principal = current_principal()
        pub_base = current_public_base_url()
        img_model = normalize_default_model(img_payload.get("model"), cfg.default_model)
        img_prompt_prev = str(img_payload.get("prompt") or "").strip()[:140]
        t_kind = explicit_task or ("image_edit" if img_attachments else "image_gen")
        task_id = f"img_{uuid.uuid4().hex[:12]}"
        started = time.monotonic()
        distribution.register_live_task(
            task_id,
            principal,
            model=img_model,
            task_type=t_kind,
            prompt_preview=img_prompt_prev,
            state="queued",
        )
        try:
            async with acquire_request_permit(principal, img_model):
                distribution.update_live_task(task_id, state="running")
                res = await generate_images(
                    img_payload,
                    hub,
                    context_builder,
                    cfg,
                    image_output_dir,
                    img_attachments,
                    file_store=file_store,
                    tenant_id=principal.tenant_id,
                    public_base_url=pub_base,
                )
        finally:
            distribution.finish_live_task(task_id)
        p_toks = estimate_tokens(str(img_payload.get("prompt") or "")) + estimate_attachment_input_tokens(img_attachments)
        _record_request_with_tenant(
            principal,
            request_id=task_id,
            requested_model=img_model,
            prompt_tokens=p_toks,
            completion_tokens=0,
            browser_active_model=resolve_target_web_model(img_model),
            task_type=t_kind,
            strategy="browser_image",
            images_generated=max(1, len(res.get("data") or [])),
            prompt_preview=img_prompt_prev,
            reply_preview=f"[生成图片 {max(1, len(res.get('data') or []))} 张]",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return res

    @app.post("/v1/images/generations", dependencies=[Depends(verify_api_key)])
    async def image_generations(payload: Dict[str, Any]) -> Any:
        principal = current_principal()
        try:
            images = payload.get("images") or []
            if not isinstance(images, list):
                raise ValueError("images 必须是图片 data URL 或 file_id 数组。")
            attachments = collect_attachments(
                [ChatMessage(role="user", content=[{"type": "image_url", "image_url": {"url": image}} for image in images])],
                file_store=file_store,
                callback_base_url=callback_origin,
                image_output_dir=image_output_dir,
                tenant_id=principal.tenant_id,
            )
            return await _run_tracked_image_gen(payload, attachments)
        except (InvalidAttachmentError, ValueError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_image_request")
        except (BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError, ToolProtocolError) as exc:
            distribution.record_usage(principal, error=True)
            return _openai_error_response(502, str(exc), "bridge_error", "image_generation_failed")

    @app.post("/v1/images/edits", dependencies=[Depends(verify_api_key)])
    async def image_edits(raw_request: Request) -> Any:
        principal = current_principal()
        ctype = raw_request.headers.get("content-type", "")
        body = await raw_request.body()
        try:
            if "multipart/form-data" in ctype.lower():
                fields, uploaded = parse_multipart_form(ctype, body)
                if not uploaded:
                    raise ValueError("请上传需要编辑的图片（image 字段）。")
                parts = []
                for item in uploaded:
                    if item["field"] == "mask":
                        continue
                    saved = file_store.save(
                        item["data"],
                        filename=item["filename"],
                        declared_mime=item["content_type"],
                        purpose="vision",
                        expected_category="image",
                        tenant_id=principal.tenant_id,
                    )
                    parts.append({"type": "image_url", "image_url": {"url": saved["id"]}})
                payload = {
                    "prompt": fields.get("prompt", ""),
                    "model": normalize_default_model(fields.get("model"), cfg.default_model),
                    "n": int(fields.get("n", "1") or "1"),
                    "size": fields.get("size", "auto"),
                    "response_format": fields.get("response_format", "b64_json"),
                }
                attachments = collect_attachments(
                    [ChatMessage(role="user", content=parts)],
                    file_store=file_store,
                    callback_base_url=callback_origin,
                    image_output_dir=image_output_dir,
                    tenant_id=principal.tenant_id,
                )
            else:
                payload = json.loads(body or b"{}")
                images = payload.get("images") or ([payload["image"]] if payload.get("image") else [])
                if not isinstance(images, list) or not images:
                    raise ValueError("请提供需要编辑的图片（image 或 images）。")
                attachments = collect_attachments(
                    [ChatMessage(role="user", content=[{"type": "image_url", "image_url": {"url": img}} for img in images])],
                    file_store=file_store,
                    callback_base_url=callback_origin,
                    image_output_dir=image_output_dir,
                    tenant_id=principal.tenant_id,
                )
            return await _run_tracked_image_gen(payload, attachments, explicit_task="image_edit")
        except (InvalidAttachmentError, ValueError, json.JSONDecodeError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_image_request")
        except (BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError, ToolProtocolError) as exc:
            distribution.record_usage(principal, error=True)
            return _openai_error_response(502, str(exc), "bridge_error", "image_generation_failed")

    @app.get("/v1/images/files/{filename}")
    async def image_file(
        filename: str,
        http_request: Request,
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> Any:
        if authorization or x_api_key or cfg.api_key:
            await verify_api_key(http_request, authorization=authorization, x_api_key=x_api_key)
        if not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp|gif|bmp|svg|avif|ico)", filename) or not (image_output_dir / filename).is_file():
            return _openai_error_response(404, "图片文件不存在。", "invalid_request_error", "image_not_found")
        caller_p = _principal_var.get()
        if caller_p is not None and not caller_p.is_host:
            owner_meta_file = image_output_dir / ".img_owners" / f"{filename}.json"
            img_owner = "host"
            if owner_meta_file.is_file():
                try:
                    img_owner = str(json.loads(owner_meta_file.read_text(encoding="utf-8")).get("tenant_id") or "host")
                except Exception:
                    img_owner = "host"
            if img_owner != caller_p.tenant_id:
                return _openai_error_response(404, "图片文件不存在或无权访问。", "invalid_request_error", "image_not_found")
        return FileResponse(image_output_dir / filename)

    @app.post("/v1/videos/generations", dependencies=[Depends(verify_api_key)])
    async def video_generations(payload: Dict[str, Any]) -> Any:
        principal = current_principal()
        pub_base = current_public_base_url()
        v_model = normalize_default_model(payload.get("model"), cfg.default_model)
        try:
            raw_refs = payload.get("images") or payload.get("files") or []
            if not isinstance(raw_refs, list):
                raise ValueError("images/files 必须是数组。")
            attachments = collect_attachments(
                [ChatMessage(role="user", content=[{"type": "input_file", "file_data": ref} for ref in raw_refs])],
                file_store=file_store,
                callback_base_url=callback_origin,
                image_output_dir=image_output_dir,
                tenant_id=principal.tenant_id,
            ) if raw_refs else []
            v_started = time.monotonic()
            v_task_id = f"vid_{uuid.uuid4().hex[:12]}"
            v_prompt_prev = str(payload.get("prompt") or "").strip()[:140]
            distribution.register_live_task(
                v_task_id,
                principal,
                model=v_model,
                task_type="video_gen",
                prompt_preview=v_prompt_prev,
                state="queued",
            )
            try:
                async with acquire_request_permit(principal, v_model):
                    distribution.update_live_task(v_task_id, state="running")
                    v_res = await generate_videos(
                        payload,
                        hub,
                        context_builder,
                        cfg,
                        image_output_dir,
                        file_store,
                        attachments,
                        tenant_id=principal.tenant_id,
                        public_base_url=pub_base,
                    )
            finally:
                distribution.finish_live_task(v_task_id)
            _record_request_with_tenant(
                principal,
                request_id=v_task_id,
                requested_model=v_model,
                prompt_tokens=estimate_tokens(str(payload.get("prompt") or "")) + estimate_attachment_input_tokens(attachments),
                completion_tokens=0,
                browser_active_model=resolve_target_web_model(v_model),
                task_type="video_gen",
                strategy="browser_video",
                videos_generated=max(1, len(v_res.get("data") or [])),
                prompt_preview=v_prompt_prev,
                reply_preview=f"[生成视频 {max(1, len(v_res.get('data') or []))} 段]",
                duration_ms=int((time.monotonic() - v_started) * 1000),
            )
            return v_res
        except (InvalidAttachmentError, ValueError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_video_request")
        except (BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError, ToolProtocolError) as exc:
            distribution.record_usage(principal, error=True)
            return _openai_error_response(502, str(exc), "bridge_error", "video_generation_failed")

    async def _handle_audio_task(raw_request: Request, translate_to_english: bool = False) -> Any:
        principal = current_principal()
        audio_started = time.monotonic()
        ctype = raw_request.headers.get("content-type", "")
        body = await raw_request.body()
        try:
            if "multipart/form-data" in ctype.lower():
                fields, uploaded = parse_multipart_form(ctype, body)
                if not uploaded:
                    raise InvalidAttachmentError("请上传音频文件（file 字段）。", error_code="invalid_audio_input")
                saved = file_store.save(
                    uploaded[0]["data"],
                    filename=uploaded[0]["filename"],
                    declared_mime=uploaded[0]["content_type"],
                    purpose="audio",
                    expected_category="audio",
                    tenant_id=principal.tenant_id,
                )
                fid = saved["id"]
                model_req = normalize_default_model(fields.get("model"), cfg.default_model)
                hint = fields.get("prompt", "").strip()
                lang = fields.get("language", "").strip()
                resp_fmt = (fields.get("response_format") or "json").strip().lower()
            else:
                payload = json.loads(body or b"{}")
                fid = payload.get("file_id")
                if not fid:
                    raw_audio = payload.get("audio") or payload.get("data") or payload.get("file_data") or ""
                    decl_mime, raw_bytes = decode_base64_payload(raw_audio, error_code="invalid_audio_input")
                    saved = file_store.save(
                        raw_bytes,
                        filename=payload.get("filename"),
                        declared_mime=payload.get("mime_type") or decl_mime,
                        purpose="audio",
                        expected_category="audio",
                        tenant_id=principal.tenant_id,
                    )
                    fid = saved["id"]
                model_req = normalize_default_model(payload.get("model"), cfg.default_model)
                hint = str(payload.get("prompt") or "").strip()
                lang = str(payload.get("language") or "").strip()
                resp_fmt = str(payload.get("response_format") or "json").strip().lower()

            if resp_fmt not in {"json", "text", "verbose_json", "srt", "vtt"}:
                raise ValueError("response_format 仅支持 json、text、verbose_json、srt、vtt。")

            if translate_to_english:
                instruction = "Listen carefully to the attached audio and translate the spoken content into accurate English. Output ONLY the translated transcript text without commentary or markdown fences."
            elif resp_fmt in {"srt", "vtt"}:
                instruction = f"Transcribe the attached audio accurately in {resp_fmt.upper()} subtitle format. Output ONLY valid {resp_fmt.upper()} content without markdown fences or commentary."
            else:
                lang_clause = f" Language hint: {lang}." if lang else ""
                instruction = f"Transcribe the attached audio verbatim.{lang_clause} Output ONLY the exact spoken transcript without commentary, prefixes, or markdown fences."
            if hint:
                instruction += f" Context/spelling hint: {hint}"

            msg = ChatMessage(role="user", content=[
                {"type": "input_text", "text": instruction},
                {"type": "input_audio", "file_id": fid},
            ])
            attachments = collect_attachments(
                [msg],
                file_store=file_store,
                callback_base_url=callback_origin,
                image_output_dir=image_output_dir,
                tenant_id=principal.tenant_id,
            )
            aud_task_id = f"aud_{uuid.uuid4().hex[:12]}"
            aud_preview = ("[语音翻译] " if translate_to_english else "[语音转写] ") + (hint or lang or "音频文件")
            distribution.register_live_task(
                aud_task_id,
                principal,
                model=model_req,
                task_type="audio",
                prompt_preview=aud_preview,
                state="queued",
            )
            try:
                async with acquire_request_permit(principal, model_req):
                    if not hub.has_ready_client():
                        raise BridgeUnavailableError("没有连接可用的 Gemini Enterprise 页面。")
                    aud_sid = principal.scope_session_id("audio_" + uuid.uuid4().hex)
                    async with hub.acquire_slot(
                        explicit_session_id=aud_sid,
                        queue_timeout=cfg.queue_timeout_seconds,
                        tenant_id=principal.tenant_id,
                    ) as slot:
                        distribution.update_live_task(
                            aud_task_id,
                            state="running",
                            slot_key=slot.slot_key,
                            tab_id=slot.tab_id,
                        )
                        context_builder.clear_session(slot.slot_key)
                        try:
                            raw_reply = await hub.dispatch_complete_on_slot(
                                slot=slot,
                                prompt=msg.text_content(),
                                target_model=resolve_target_web_model(model_req),
                                reset_chat=True,
                                suppress_citations=True,
                                request_timeout=cfg.request_timeout_seconds,
                                attachments=attachments,
                            )
                        finally:
                            context_builder.clear_session(slot.slot_key)
            finally:
                distribution.finish_live_task(aud_task_id)
            cleaned_text = parse_assistant_output(raw_reply).content.strip()
            _record_request_with_tenant(
                principal,
                request_id=aud_task_id,
                requested_model=model_req,
                prompt_tokens=estimate_tokens(instruction) + estimate_attachment_input_tokens(attachments),
                completion_tokens=estimate_tokens(cleaned_text),
                browser_active_model=resolve_target_web_model(model_req),
                task_type="audio",
                strategy="audio_translate" if translate_to_english else "audio_transcribe",
                audio_requests=1,
                duration_ms=int((time.monotonic() - audio_started) * 1000),
                prompt_preview=aud_preview,
                reply_preview=cleaned_text[:150],
            )
            if resp_fmt in {"text", "srt", "vtt"}:
                from fastapi.responses import PlainTextResponse
                return PlainTextResponse(cleaned_text)
            if resp_fmt == "verbose_json":
                return {"task": "translate" if translate_to_english else "transcribe", "language": lang or "auto", "text": cleaned_text}
            return {"text": cleaned_text}
        except (InvalidAttachmentError, ValueError, json.JSONDecodeError) as exc:
            code = getattr(exc, "error_code", "invalid_audio_input")
            return _openai_error_response(400, str(exc), "invalid_request_error", code)
        except (BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError, ToolProtocolError) as exc:
            distribution.record_usage(principal, error=True)
            return _openai_error_response(502, str(exc), "bridge_error", "audio_processing_failed")

    @app.post("/v1/audio/transcriptions", dependencies=[Depends(verify_api_key)])
    async def audio_transcriptions(raw_request: Request) -> Any:
        return await _handle_audio_task(raw_request, translate_to_english=False)

    @app.post("/v1/audio/translations", dependencies=[Depends(verify_api_key)])
    async def audio_translations(raw_request: Request) -> Any:
        return await _handle_audio_task(raw_request, translate_to_english=True)

    @app.post("/v1/responses", dependencies=[Depends(verify_api_key)])
    @app.post("/responses", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def responses(payload: Dict[str, Any], raw_request: Request) -> Any:
        principal = current_principal()
        try:
            request, mapping, history = prepare_request(
                payload,
                response_store,
                tenant_id=principal.tenant_id,
                headers=raw_request.headers,
            )
        except (ResponsesError, ValidationError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_responses_request")
        try:
            forwarded_x_sid = None if request._bridge_thread_id else raw_request.headers.get("x-session-id")
            tok = _ledger_task_var.set("responses")
            cmp_in_tok = _consumed_compactions_var.set(
                _extract_input_compaction_tokens(payload.get("input"))
            )
            try:
                upstream = await chat_completions(
                    request, raw_request, x_session_id=forwarded_x_sid,
                    x_bridge_session=raw_request.headers.get("x-bridge-session"))
            finally:
                _consumed_compactions_var.reset(cmp_in_tok)
                _ledger_task_var.reset(tok)
            def _responses_gen_images() -> list[dict[str, Any]]:
                pending = [
                    a for a in collect_attachments(
                        request.messages,
                        file_store=file_store,
                        callback_base_url=callback_origin,
                        image_output_dir=image_output_dir,
                        pending_only=True,
                        tenant_id=principal.tenant_id,
                    )
                    if a["category"] == "image"
                ]
                if pending:
                    return pending
                req_tools = normalize_request_tools(request.tools, request.functions)
                if has_coding_tools(req_tools) or has_tool_history(request.messages):
                    return []
                rebuilt, _ = collect_rebuild_attachments(
                    request.messages,
                    [],
                    file_store=file_store,
                    callback_base_url=callback_origin,
                    image_output_dir=image_output_dir,
                    tenant_id=principal.tenant_id,
                )
                return [a for a in rebuilt if a["category"] == "image"]

            eff_resp_model = normalize_default_model(request.model, cfg.default_model)
            return await translate_response(upstream, payload, eff_resp_model, mapping, history, response_store,
                image_generator=lambda prompt: _run_tracked_image_gen(
                    {"prompt": prompt, "model": eff_resp_model},
                    _responses_gen_images(),
                ),
                tenant_id=principal.tenant_id,
                headers=raw_request.headers)
        except (ResponsesError, BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError) as exc:
            return _openai_error_response(502, str(exc), "bridge_error", "response_execution_failed")

    @app.get("/v1/responses/{response_id}", dependencies=[Depends(verify_api_key)])
    async def retrieve_response(response_id: str) -> Any:
        try:
            stored = response_store.get(response_id, tenant_id=current_principal().tenant_id)[0]
            return {k: v for k, v in stored.items() if not str(k).startswith("_")}
        except ResponsesError as exc:
            return _openai_error_response(404, str(exc), "invalid_request_error", "response_not_found")

    @app.delete("/v1/responses/{response_id}", dependencies=[Depends(verify_api_key)])
    async def delete_response(response_id: str) -> Any:
        if not response_store.delete(response_id, tenant_id=current_principal().tenant_id):
            return _openai_error_response(404, "会话记录不存在。", "invalid_request_error", "response_not_found")
        return {"id": response_id, "object": "response.deleted", "deleted": True}

    @app.post("/v1/responses/input_tokens", dependencies=[Depends(verify_api_key)])
    async def response_input_tokens(payload: Dict[str, Any]) -> Any:
        try:
            request, _, _ = prepare_request(
                payload, response_store, tenant_id=current_principal().tenant_id
            )
            text = prompt_for_usage(request)
            return {"object": "response.input_tokens", "input_tokens": estimate_tokens(text)}
        except (ResponsesError, ValidationError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_token_request")

    @app.post("/v1/responses/compact", dependencies=[Depends(verify_api_key)])
    async def compact_response(payload: Dict[str, Any], raw_request: Request) -> Any:
        principal = current_principal()
        try:
            request, _, _ = prepare_request(
                {**payload, "tools": [], "stream": False},
                response_store,
                tenant_id=principal.tenant_id,
                headers=raw_request.headers,
            )
            request.messages, recent_tool_rounds = split_checkpoint_history(request.messages)
            request.messages.append(ChatMessage(role="user", content=COMPACTION_INSTRUCTIONS))
            cmp_tok = _ledger_task_var.set("compaction")
            rec_tok = _latest_compaction_rec_var.set(None)
            try:
                result = await chat_completions(request, raw_request, x_session_id=None, x_bridge_session=None)
                comp_rec = _latest_compaction_rec_var.get()
            finally:
                _latest_compaction_rec_var.reset(rec_tok)
                _ledger_task_var.reset(cmp_tok)
            if isinstance(result, JSONResponse):
                if result.status_code >= 400:
                    return result
                result = json.loads(result.body)
            summary = result["choices"][0]["message"].get("content") or ""
            if not summary.strip():
                return _openai_error_response(502, "压缩结果为空。", "upstream_error", "empty_compaction")
            token = "bridge_compact_" + uuid.uuid4().hex
            summaries = [m for m in request.messages if m.role in {"system", "developer"}]
            summaries.append(ChatMessage(role="user", content="[Previous session summary]\n" + summary))
            summaries.extend(recent_tool_rounds)
            response_store.put(
                token,
                {},
                compact_messages_for_store(
                    [m.model_dump(exclude_none=True) for m in summaries],
                    file_store,
                    tenant_id=principal.tenant_id,
                ),
                tenant_id=principal.tenant_id,
            )
            if comp_rec is not None:
                context_builder.mark_compaction_delivered(
                    comp_rec.slot_key,
                    comp_rec.compaction_seq,
                    compaction_token=token,
                )
            return {"id": "cmp_" + uuid.uuid4().hex, "object": "response.compaction", "created_at": int(time.time()),
                    "output": [{"id": "cmpitem_" + uuid.uuid4().hex, "type": "compaction", "encrypted_content": token}],
                    "usage": {"input_tokens": result.get("usage", {}).get("prompt_tokens", 0),
                              "output_tokens": result.get("usage", {}).get("completion_tokens", 0),
                              "total_tokens": result.get("usage", {}).get("total_tokens", 0)}}
        except (ResponsesError, ValidationError) as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_compaction_request")

    @app.post("/v1/chat/completions", dependencies=[Depends(verify_api_key)])
    @app.post("/chat/completions", dependencies=[Depends(verify_api_key)], include_in_schema=False)
    async def chat_completions(
        request: ChatCompletionRequest,
        raw_request: Request,
        x_session_id: Optional[str] = Header(default=None),
        x_bridge_session: Optional[str] = Header(default=None),
        x_bridge_probe: Optional[str] = Header(default=None),
        x_thread_id: Optional[str] = Header(default=None),
        thread_id: Optional[str] = Header(default=None, alias="thread-id"),
    ) -> Any:
        if _client_var.get() == "unknown":
            for message in request.messages:
                if message.role not in ("system", "developer"):
                    break
                system = extract_text_content(message.content)
                if "商汤小浣熊" in system and ("Box-Agent" in system or "RaccoonWork" in system):
                    _client_var.set("raccoon")
                    break
                if "TraeCode" in system and "TraeWork" in system:
                    _client_var.set("trae")
                    break
                if system.lstrip().startswith("You are Codex,"):
                    _client_var.set("codex")
                    break
        args = (request, x_session_id, x_bridge_session, x_bridge_probe, x_thread_id, thread_id)
        if request.stream:
            # StreamingResponse owns receive while streaming.
            return await _complete_chat(*args)

        async def work():
            result = await _complete_chat(*args)
            return result, _latest_compaction_rec_var.get()

        # FastAPI has consumed the entire JSON body. Only an explicit disconnect
        # cancels this request, including time spent queued or awaiting a retry.
        job = asyncio.create_task(work())
        disconnect = asyncio.create_task(raw_request.receive())
        try:
            done, _ = await asyncio.wait((job, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if job not in done and not disconnect.cancelled() and disconnect.exception() is None:
                if disconnect.result()["type"] == "http.disconnect":
                    logger.info("Client disconnected before completion; cancelling pending work")
                    return JSONResponse(status_code=499, content={"error": "client disconnected"})
            result, record = await job
            # The compact endpoint consumes this context variable in its caller.
            _latest_compaction_rec_var.set(record)
            return result
        finally:
            for task in (job, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(job, disconnect, return_exceptions=True)

    async def _complete_chat(
        request: ChatCompletionRequest,
        x_session_id: Optional[str],
        x_bridge_session: Optional[str],
        x_bridge_probe: Optional[str],
        x_thread_id: Optional[str],
        thread_id: Optional[str],
    ) -> Any:
        if not request.messages:
            return _openai_error_response(
                status_code=400,
                message="messages 不能为空。",
                error_type="invalid_request_error",
                code="empty_messages",
            )

        principal = current_principal()
        pub_base_url = current_public_base_url()
        raw_model_name = normalize_default_model(request.model, cfg.default_model)
        distribution.preflight_check(principal, requested_model=raw_model_name)
        base_model_name, model_session_tag = parse_model_and_session(raw_model_name)
        model_name = normalize_default_model(base_model_name, cfg.default_model)
        clean_x_bridge = x_bridge_session.strip() if isinstance(x_bridge_session, str) and x_bridge_session.strip() else None
        clean_thread_hdr = (
            (x_thread_id.strip() if isinstance(x_thread_id, str) and x_thread_id.strip() else None)
            or (thread_id.strip() if isinstance(thread_id, str) and thread_id.strip() else None)
        )
        clean_x_sid = x_session_id.strip() if isinstance(x_session_id, str) and x_session_id.strip() else None
        clean_req_sid = request.session_id.strip() if isinstance(request.session_id, str) and request.session_id.strip() else None
        verified_thread_id = request._bridge_thread_id or clean_thread_hdr
        raw_explicit_session_id = (
            verified_thread_id
            or model_session_tag
            or clean_x_bridge
            or clean_x_sid
            or clean_req_sid
        )
        is_probe_req = bool(
            (isinstance(x_bridge_probe, str) and x_bridge_probe.strip() == "1")
            or context_builder.is_probe_messages(request.messages)
        )
        explicit_session_id = None if is_probe_req else principal.scope_session_id(raw_explicit_session_id)

        upstream = _select_upstream(model_name)
        target_web_model = resolve_target_web_model(model_name)
        norm_tools = normalize_request_tools(request.tools, request.functions)
        norm_tool_choice = normalize_tool_choice(request.tool_choice, request.function_call)
        tools_active = is_tool_generation_enabled(norm_tools, norm_tool_choice)
        request_task_type = _ledger_task_var.get()
        translating_responses = request_task_type == "responses"
        is_compaction_req = bool(
            request_task_type == "compaction"
            or context_builder.is_compaction_messages(request.messages)
        )
        if is_compaction_req:
            request_task_type = "compaction"
        if (upstream == 'browser' and request_task_type == 'responses' and not is_probe_req
                and not request.response_format and norm_tool_choice in (None, 'auto')
                and needs_workspace_recheck(request.messages, norm_tools)):
            norm_tool_choice = 'required'
        coding_tools_mode = has_coding_tools(norm_tools) or has_tool_history(request.messages)
        skip_historical_attachments = upstream == "browser" and (
            is_compaction_req
            or coding_tools_mode
        )
        old_image_markers = (
            historical_image_markers(
                request.messages,
                compaction=is_compaction_req,
                include_all_attachments=True,
            )
            if skip_historical_attachments
            else set()
        )
        pending_skipped_markers: set[str] = set()
        try:
            input_attachments = collect_attachments(
                request.messages,
                file_store=file_store,
                callback_base_url=callback_origin,
                image_output_dir=image_output_dir,
                pending_only=True,
                compaction=is_compaction_req,
                tenant_id=principal.tenant_id,
                skipped_markers_out=pending_skipped_markers,
            )
        except InvalidAttachmentError as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", exc.error_code)
        except ValueError as exc:
            return _openai_error_response(400, str(exc), "invalid_request_error", "invalid_attachment")

        input_attachment_ids = {
            str(a.get("id")) for a in (input_attachments or ()) if isinstance(a, dict) and a.get("id")
        }

        def _filter_and_count_outputs(
            raw_saved: Sequence[Dict[str, Any]],
            *,
            turn_atts: Sequence[Dict[str, Any]],
            has_tool_calls: bool,
        ) -> tuple[list[Dict[str, Any]], int, int]:
            known_ids = input_attachment_ids | {
                str(a.get("id")) for a in (turn_atts or ()) if isinstance(a, dict) and a.get("id")
            }
            cleaned = [a for a in (raw_saved or ()) if a.get("file_id") not in known_ids]
            if has_tool_calls:
                return cleaned, 0, 0
            img_cnt = sum(1 for a in cleaned if a.get("category") == "image" and a.get("mime_type") != "image/svg+xml")
            vid_cnt = sum(1 for a in cleaned if a.get("category") == "video")
            return cleaned, img_cnt, vid_cnt

        completion_id = uuid.uuid4().hex
        created_ts = int(time.time())

        def client_stream(source: AsyncIterator[str], wire_model: str) -> AsyncIterator[str]:
            # Count silence at the client boundary, including time spent buffering
            # tool arguments. Task classification (e.g. compaction) is independent.
            if translating_responses:
                # The Responses adapter turns SSE comments into response.in_progress.
                return with_keepalive(source)
            # Trae and other Chat clients may drop comments before their idle timer.
            chunk = build_chat_completion_chunk(
                request_id=completion_id, model=wire_model,
                delta={"content": ""}, created=created_ts,
            )
            return with_keepalive(source, frame=f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")

        req_started_mono = time.monotonic()
        prompt_preview_text = "[一键模型连通体检]" if is_probe_req else ("[上下文压缩归档]" if is_compaction_req else _extract_messages_preview(request.messages))
        clean_visible_sid = _unscope_session_header(explicit_session_id, principal) or ""
        t_label_for_err = "本机直连" if principal.is_host else f"客户端 · {principal.name}"
        superseded_compactions: list[PendingCompactionCleanup] = (
            []
            if is_compaction_req
            else context_builder.find_superseded_compactions(
                request.messages,
                explicit_session_id=explicit_session_id,
                consumed_tokens=_consumed_compactions_var.get(),
                tenant_id=principal.tenant_id,
            )
        )
        include_usage = bool(request.stream_options and request.stream_options.include_usage)

        json_mode_active = isinstance(request.response_format, dict) and str(
            request.response_format.get("type") or ""
        ).lower() in {"json_object", "json_schema"}
        suppress_citations = tools_active or json_mode_active

        # ---------------- Option 1: Official GCloud Upstream ----------------
        usage_prompt = prompt_for_usage(request)
        input_att_tokens = estimate_attachment_input_tokens(input_attachments)
        usage_text_tokens = estimate_tokens(usage_prompt)
        logical_in_tokens = usage_text_tokens + input_att_tokens

        def _resolve_turn_attachments(prepared) -> tuple[list[dict[str, Any]], set[str]]:
            base_skipped = old_image_markers | pending_skipped_markers
            if skip_historical_attachments or prepared.strategy_used not in {"smart_packed_context", "transcript"}:
                return input_attachments, base_skipped
            rebuilt_atts, rebuild_skipped = collect_rebuild_attachments(
                request.messages,
                input_attachments,
                file_store=file_store,
                callback_base_url=callback_origin,
                image_output_dir=image_output_dir,
                tenant_id=principal.tenant_id,
            )
            kept_ids = {str(a.get("id")) for a in rebuilt_atts if isinstance(a, dict) and a.get("id")}
            return rebuilt_atts, (rebuild_skipped | pending_skipped_markers) - kept_ids

        if upstream == "gcloud":
            if input_attachments or has_any_attachment_parts(request.messages):
                return _openai_error_response(400, "多模态附件输入目前需要浏览器模式。", "invalid_request_error", "image_backend_unsupported")
            if not gcloud.is_configured():
                return _openai_error_response(
                    status_code=503,
                    message=f"未配置 GCP_PROJECT_ID，无法使用 gemini-enterprise-gcloud 模式。请在 .env 中配置或改用 {DEFAULT_MODEL_ID}。",
                    error_type="service_unavailable_error",
                    code="gcloud_not_configured",
                )
            max_out = request.max_completion_tokens or request.max_tokens

            if not request.stream:
                try:
                    async with acquire_request_permit(principal, raw_model_name):
                        raw_reply = await gcloud.complete_chat(
                            request.messages,
                            temperature=request.temperature,
                            max_tokens=max_out,
                            tools=norm_tools,
                            tool_choice=norm_tool_choice,
                            parallel_tool_calls=request.parallel_tool_calls,
                            response_format=request.response_format,
                        )
                except GCloudUpstreamError as exc:
                    distribution.record_usage(principal, error=True)
                    usage_ledger.record_failed_request(
                        client=_client_var.get(),
                        request_id=completion_id,
                        requested_model=model_name,
                        task_type=request_task_type,
                        tenant_id=principal.tenant_id,
                        tenant_name=t_label_for_err,
                        client_ip=principal.client_ip,
                        session_id=clean_visible_sid,
                        prompt_preview=prompt_preview_text,
                        status="error",
                        status_code=502,
                        error_code="gcloud_failed",
                        error_message=str(exc),
                        slot_key="gcloud",
                        duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                    )
                    return _openai_error_response(502, str(exc), "upstream_error", "gcloud_failed")

                parsed = parse_assistant_output(
                    raw_reply,
                    tools=norm_tools,
                    tool_choice=norm_tool_choice,
                    parallel_tool_calls=request.parallel_tool_calls,
                    response_format=request.response_format,
                )
                resp_gcloud = build_chat_completion_response(
                    request_id=completion_id,
                    model=model_name,
                    reply_text=parsed.content,
                    prompt_text=usage_prompt,
                    created=created_ts,
                    tool_calls=parsed.tool_calls or None,
                    finish_reason=parsed.finish_reason,
                )
                gc_usage = resp_gcloud.get("usage") or {}
                gc_task_type, gc_audio_cnt = classify_turn_task(
                    request_task_type,
                    is_compaction=is_compaction_req,
                    input_attachments=input_attachments,
                    coding_tools_active=coding_tools_mode,
                )
                _record_request_with_tenant(
                    principal,
                    request_id=completion_id,
                    requested_model=model_name,
                    prompt_tokens=logical_in_tokens,
                    completion_tokens=int(gc_usage.get("completion_tokens") or 0),
                    gcloud_fallback_model=cfg.gcp_vertex_model,
                    task_type=gc_task_type,
                    strategy="gcloud_direct",
                    audio_requests=gc_audio_cnt,
                    slot_key="gcloud",
                    session_id=explicit_session_id,
                    prompt_preview=prompt_preview_text,
                    reply_preview=_extract_reply_preview(parsed.content, parsed.tool_calls),
                    tool_calls_count=len(parsed.tool_calls or []),
                    duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                )
                return resp_gcloud

            gc_stream_lease = await _StreamPermitLease(principal, raw_model_name).enter()

            async def gcloud_sse() -> AsyncIterator[str]:
                initial = build_chat_completion_chunk(
                    request_id=completion_id,
                    model=model_name,
                    delta={"role": "assistant", "content": ""},
                    created=created_ts,
                )
                yield f"data: {json.dumps(initial, ensure_ascii=False)}\n\n"
                processor = ToolStreamProcessor(
                    tools=norm_tools,
                    tool_choice=norm_tool_choice,
                    parallel_tool_calls=request.parallel_tool_calls,
                    response_format=request.response_format,
                )
                finish_reason = "stop"
                completion_usage_str = ""
                try:
                    async for delta in gcloud.stream_chat(
                        request.messages,
                        temperature=request.temperature,
                        max_tokens=max_out,
                        tools=norm_tools,
                        tool_choice=norm_tool_choice,
                        parallel_tool_calls=request.parallel_tool_calls,
                        response_format=request.response_format,
                    ):
                        for safe_piece in processor.feed(delta):
                            chunk = build_chat_completion_chunk(
                                request_id=completion_id,
                                model=model_name,
                                delta={"content": safe_piece},
                                created=created_ts,
                            )
                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    tail_pieces, parsed = processor.finalize()
                    for raw_piece in tail_pieces:
                        for safe_piece in split_text_slices(raw_piece):
                            chunk = build_chat_completion_chunk(
                                request_id=completion_id,
                                model=model_name,
                                delta={"content": safe_piece},
                                created=created_ts,
                            )
                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    if parsed.has_tool_calls:
                        finish_reason = "tool_calls"
                        for tc_batch in build_sse_tool_call_deltas(parsed.tool_calls):
                            tc_chunk = build_chat_completion_chunk(
                                request_id=completion_id,
                                model=model_name,
                                delta={"tool_calls": tc_batch},
                                created=created_ts,
                            )
                            yield f"data: {json.dumps(tc_chunk, ensure_ascii=False)}\n\n"
                        completion_usage_str = json.dumps(parsed.tool_calls, ensure_ascii=False)
                    else:
                        completion_usage_str = parsed.content or ""
                    gc_s_task_type, gc_s_audio_cnt = classify_turn_task(
                        request_task_type,
                        is_compaction=is_compaction_req,
                        input_attachments=input_attachments,
                        coding_tools_active=coding_tools_mode,
                    )
                    _record_request_with_tenant(
                        principal,
                        request_id=completion_id,
                        requested_model=model_name,
                        prompt_tokens=logical_in_tokens,
                        completion_tokens=estimate_tokens(completion_usage_str),
                        gcloud_fallback_model=cfg.gcp_vertex_model,
                        task_type=gc_s_task_type,
                        strategy="gcloud_stream",
                        audio_requests=gc_s_audio_cnt,
                        slot_key="gcloud",
                        session_id=explicit_session_id,
                        prompt_preview=prompt_preview_text,
                        reply_preview=_extract_reply_preview(parsed.content, parsed.tool_calls),
                        tool_calls_count=len(parsed.tool_calls or []),
                        duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                    )
                except GCloudUpstreamError as exc:
                    distribution.record_usage(principal, error=True)
                    yield "data: " + json.dumps({"error": {"message": str(exc), "type": "upstream_error", "code": "gcloud_failed"}}, ensure_ascii=False) + "\n\n"
                    return
                finally:
                    await gc_stream_lease.close()

                stop_chunk = build_chat_completion_chunk(
                    request_id=completion_id,
                    model=model_name,
                    delta={},
                    finish_reason=finish_reason,
                    created=created_ts,
                )
                yield f"data: {json.dumps(stop_chunk, ensure_ascii=False)}\n\n"
                if include_usage:
                    usage_chunk = build_chat_completion_chunk(
                        request_id=completion_id,
                        model=model_name,
                        delta={},
                        created=created_ts,
                        usage=build_usage(usage_prompt, completion_usage_str),
                    )
                    yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                client_stream(gcloud_sse(), model_name),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        # ---------------- Option 2: Parallel Browser-in-the-loop Worker Pool ----------------
        if not await hub.wait_for_ready_client():
            return _openai_error_response(
                status_code=503,
                message=(
                    "未检测到挂载的 Gemini Enterprise 浏览器页面。请确保已在 Chrome/Edge 打开并登录 "
                    "https://vertexaisearch.cloud.google.com ，且已启用 Gemini Enterprise Bridge 扩展或油猴脚本。"
                ),
                error_type="bridge_unavailable_error",
                code="browser_not_connected",
            )

        if not request.stream:
            completed_compaction_rec: Optional[PendingCompactionCleanup] = None
            if not is_probe_req:
                distribution.register_live_task(
                    completion_id,
                    principal,
                    model=model_name,
                    task_type=request_task_type,
                    session_id=clean_visible_sid,
                    prompt_preview=prompt_preview_text,
                    stream=False,
                    state="queued",
                )
            try:
                async with (
                    acquire_request_permit(principal, raw_model_name),
                    conversation_slot(
                        request_messages=request.messages,
                        model_name=model_name,
                        explicit_session_id=explicit_session_id,
                        tools_active=tools_active,
                        queue_timeout=cfg.queue_timeout_seconds,
                        ephemeral_probe=is_probe_req,
                        ephemeral_compaction=is_compaction_req,
                        tenant_id=principal.tenant_id,
                        strict_session_affinity=bool(verified_thread_id),
                    ) as (slot, effective_sid, resumed_from_archive),
                ):
                    session_key = slot.slot_key
                    if not is_probe_req:
                        distribution.update_live_task(
                            completion_id,
                            state="running",
                            slot_key=session_key,
                            tab_id=slot.tab_id,
                        )
                    max_auto_retries = max(0, int(cfg.max_auto_retries))
                    for auto_retry_idx in range(max_auto_retries + 1):
                        try:
                            prepared = context_builder.build(
                                messages=request.messages,
                                model=model_name,
                                session_key=session_key,
                                verified_session_id=effective_sid if verified_thread_id else None,
                                tools=norm_tools,
                                tool_choice=norm_tool_choice,
                                parallel_tool_calls=request.parallel_tool_calls,
                                response_format=request.response_format,
                            )
                            turn_attachments, turn_skipped_markers = _resolve_turn_attachments(prepared)
                            prepared.prompt = reference_historical_images(prepared.prompt, turn_skipped_markers)
                            sent_attachments = [att for att in turn_attachments if att["id"] in prepared.prompt]
                            turn_logical_in_tokens = usage_text_tokens + estimate_attachment_input_tokens(turn_attachments)
                            record_context(request, prepared, turn_attachments, turn_skipped_markers, text_tokens=usage_text_tokens)
                            if resumed_from_archive and principal.is_host:
                                context_diagnostics["resumed_archived_session"] = True
                            raw_out_images: list[dict[str, Any]] = []
                            raw_out_files: list[dict[str, Any]] = []
                            raw_reply = ""
                            for delta_attempt in range(2):
                                expected_vsid = (
                                    extract_vertex_session_id(
                                        context_builder.get_session_url(session_key) or slot.tab_url or ""
                                    )
                                    if prepared.strategy_used == "smart_incremental_delta"
                                    else ""
                                )
                                require_existing_history = bool(
                                    prepared.strategy_used == "smart_incremental_delta"
                                )
                                raw_out_images = []
                                raw_out_files = []
                                try:
                                    raw_reply = await hub.dispatch_complete_on_slot(
                                        slot=slot,
                                        prompt=prepared.prompt,
                                        target_model=target_web_model,
                                        reset_chat=prepared.reset_chat,
                                        suppress_citations=suppress_citations,
                                        request_timeout=cfg.request_timeout_seconds,
                                        attachments=sent_attachments,
                                        output_images=raw_out_images,
                                        output_files=raw_out_files,
                                        require_existing_history=require_existing_history,
                                        expected_session_id=expected_vsid or None,
                                    )
                                    break
                                except BridgeExecutionError as exc:
                                    if (
                                        delta_attempt == 0
                                        and not slot.last_dispatch_submitted
                                        and "ERR_EMPTY_SESSION_FOR_DELTA" in str(exc)
                                    ):
                                        if verified_thread_id and effective_sid:
                                            context_builder.evict_slot_to_archive(session_key)
                                            raise BridgeUnavailableError("原 Gemini 聊天的记录尚未加载，请稍后重试。") from exc
                                        logger.warning(
                                            "Slot %s empty history detected before incremental submit; rebuilding packed context",
                                            session_key,
                                        )
                                        resumed_from_archive = False
                                        context_diagnostics.pop("resumed_archived_session", None)
                                        if expected_vsid:
                                            context_builder.mark_slot_evicted_vsid(session_key, expected_vsid)
                                        context_builder.invalidate_session(session_key)
                                        prepared = context_builder.build(
                                            messages=request.messages,
                                            model=model_name,
                                            session_key=session_key,
                                            tools=norm_tools,
                                            tool_choice=norm_tool_choice,
                                            parallel_tool_calls=request.parallel_tool_calls,
                                            response_format=request.response_format,
                                        )
                                        turn_attachments, turn_skipped_markers = _resolve_turn_attachments(prepared)
                                        prepared.prompt = reference_historical_images(prepared.prompt, turn_skipped_markers)
                                        sent_attachments = [att for att in turn_attachments if att["id"] in prepared.prompt]
                                        turn_logical_in_tokens = usage_text_tokens + estimate_attachment_input_tokens(turn_attachments)
                                        record_context(request, prepared, turn_attachments, turn_skipped_markers, text_tokens=usage_text_tokens)
                                        continue
                                    raise
                            if superseded_compactions:
                                schedule_compaction_resets(superseded_compactions, exclude_slot_key=session_key)
                                superseded_compactions = []
                            saved_outputs = persist_browser_outputs(
                                raw_out_images,
                                raw_out_files,
                                image_output_dir,
                                file_store,
                                pub_base_url,
                                tenant_id=principal.tenant_id,
                            )
                            parsed = parse_assistant_output(
                                raw_reply, tools=norm_tools, tool_choice=norm_tool_choice,
                                parallel_tool_calls=request.parallel_tool_calls,
                                response_format=request.response_format,
                            )
                            record_reply_protocol(parsed, session_key, request)
                            saved_outputs, billable_img_cnt, billable_vid_cnt = _filter_and_count_outputs(
                                saved_outputs,
                                turn_atts=turn_attachments,
                                has_tool_calls=parsed.has_tool_calls,
                            )
                            if saved_outputs and not parsed.has_tool_calls and not json_mode_active:
                                md_links = format_artifacts_markdown(saved_outputs, parsed.content or "")
                                if md_links and (not tools_active or not (parsed.content or "").strip()):
                                    parsed.content = ((parsed.content or "").rstrip() + "\n\n" + md_links).strip()
                            if (
                                not parsed.has_tool_calls
                                and not (parsed.content or "").strip()
                                and not saved_outputs
                                and not json_mode_active
                                and bool((raw_reply or "").strip())
                            ):
                                raise ToolProtocolError("网页端仅返回内部控制标记或空白，未交付有效答复。")
                            break
                        except (BridgeExecutionError, BridgeTimeoutError, ToolProtocolError, BrowserTaskFailure) as exc:
                            slot_client = hub._clients.get(slot.client_id)
                            was_submitted = bool(slot.last_dispatch_submitted)
                            pre_submit_recoverable = (
                                not was_submitted
                                and _is_recoverable_pre_submit_bridge_error(exc)
                            )
                            can_auto_retry = (
                                auto_retry_idx < max_auto_retries
                                and not _is_non_retryable_bridge_error(exc)
                                and ((was_submitted and bool(slot.tab_ready)) or pre_submit_recoverable)
                                and bool(slot_client and slot_client.is_alive())
                            )
                            if not can_auto_retry:
                                raise
                            err_kind = _classify_failed_turn_kind(exc)
                            preserved = context_builder.record_failed_turn(
                                session_key,
                                kind=err_kind,
                                reason=str(exc),
                                submitted=was_submitted,
                                tab_reset=bool(slot.last_dispatch_tab_reset),
                                verified_session_id=effective_sid if verified_thread_id else None,
                                fallback_session_url=slot.tab_url or "",
                            )
                            if (
                                verified_thread_id
                                and not preserved
                                and prepared.strategy_used == "smart_incremental_delta"
                                and not context_builder.is_poisoned_reset_slot(session_key)
                            ):
                                raise BridgeUnavailableError("原 Gemini 聊天暂时中断，请稍后重试。") from exc
                            if isinstance(exc, (ToolProtocolError, BrowserTaskFailure)):
                                hub.record_reply_error(slot, str(exc))
                            logger.warning(
                                "Auto-retrying browser completion (%d/%d, kind=%s, preserved=%s) on slot=%s: %s",
                                auto_retry_idx + 1,
                                max_auto_retries,
                                err_kind,
                                preserved,
                                session_key,
                                exc,
                            )
                            resumed_from_archive = False
                            slot.last_dispatch_submitted = False
                            slot.last_dispatch_tab_reset = False
                            if pre_submit_recoverable:
                                await asyncio.sleep(1.0 if "历史会话" in str(exc) else 0.35)
                            continue
                    slot.pending_tool_call_until = (
                        time.time() + 60.0 if parsed.has_tool_calls else 0.0
                    )
                    effective_slot_model = slot.active_model or target_web_model
                    sent_att_toks = estimate_attachment_input_tokens(sent_attachments)
                    web_sent_toks = estimate_tokens(prepared.prompt) + sent_att_toks
                    reused_toks = (
                        max(0, turn_logical_in_tokens - web_sent_toks)
                        if prepared.strategy_used == "smart_incremental_delta"
                        else 0
                    )
                    comp_for_ledger = (parsed.content or "") + (
                        " " + json.dumps(parsed.tool_calls, ensure_ascii=False)
                        if parsed.has_tool_calls
                        else ""
                    )
                    if is_compaction_req:
                        # Compaction is a one-shot summary pass; clear the worker slot so it never
                        # masquerades as an uncompacted active conversation in the remaining-pool bar.
                        context_builder.record_completed_turn(
                            session_key=session_key,
                            sent_history=prepared.normalized_history,
                            assistant_reply=parsed.content or "",
                            active_model=effective_slot_model,
                            tools_fingerprint=prepared.tools_fingerprint,
                            system_fingerprint=prepared.system_fingerprint,
                            logical_prompt_tokens=turn_logical_in_tokens,
                            web_prompt_tokens=web_sent_toks,
                            last_strategy=prepared.strategy_used,
                            session_url=slot.tab_url or None,
                            explicit_session_id=None,
                            is_compaction=True,
                            tenant_id=principal.tenant_id,
                        )
                        if (parsed.content or "").strip():
                            completed_compaction_rec = context_builder.register_completed_compaction(
                                session_key,
                                session_url=slot.tab_url or None,
                                origin_session_id=explicit_session_id,
                                summary_text=parsed.content or "",
                                pre_compact_turn_count=len(prepared.normalized_history),
                                tenant_id=principal.tenant_id,
                            )
                            if request_task_type == "compaction":
                                _latest_compaction_rec_var.set(completed_compaction_rec)
                        slot_ctx = {
                            "total_context_tokens": turn_logical_in_tokens + estimate_tokens(comp_for_ledger),
                            "context_limit_tokens": CARBON_CONTEXT_WINDOW,
                        }
                    else:
                        context_builder.record_completed_turn(
                            session_key=session_key,
                            sent_history=prepared.normalized_history,
                            assistant_reply=parsed.content or "",
                            assistant_tool_calls=parsed.tool_calls or None,
                            active_model=effective_slot_model,
                            tools_fingerprint=prepared.tools_fingerprint,
                            system_fingerprint=prepared.system_fingerprint,
                            logical_prompt_tokens=turn_logical_in_tokens,
                            web_prompt_tokens=web_sent_toks,
                            last_strategy=prepared.strategy_used,
                            session_url=slot.tab_url or None,
                            explicit_session_id=effective_sid,
                            tenant_id=principal.tenant_id,
                        )
                        slot_ctx = context_builder.get_slot_context_metrics(session_key) or {}
                    eff_task_type, eff_audio_cnt = classify_turn_task(
                        request_task_type,
                        is_compaction=is_compaction_req,
                        images_generated=billable_img_cnt,
                        videos_generated=billable_vid_cnt,
                        input_attachments=turn_attachments,
                        coding_tools_active=coding_tools_mode,
                    )
                    _record_request_with_tenant(
                        principal,
                        request_id=completion_id,
                        requested_model=model_name,
                        prompt_tokens=turn_logical_in_tokens,
                        completion_tokens=estimate_tokens(comp_for_ledger),
                        browser_active_model=effective_slot_model,
                        task_type=eff_task_type,
                        strategy=prepared.strategy_used,
                        cached_tokens=reused_toks,
                        delta_prompt_tokens=max(0, turn_logical_in_tokens - reused_toks),
                        images_generated=billable_img_cnt,
                        videos_generated=billable_vid_cnt,
                        audio_requests=eff_audio_cnt,
                        slot_key=session_key,
                        tab_id=slot.tab_id,
                        session_id=effective_sid or explicit_session_id,
                        session_title=context_builder.get_session_title(session_key),
                        prompt_preview=prompt_preview_text,
                        reply_preview=_extract_reply_preview(parsed.content, parsed.tool_calls),
                        tool_calls_count=len(parsed.tool_calls or []),
                        context_tokens=slot_ctx.get("total_context_tokens"),
                        context_limit=slot_ctx.get("context_limit_tokens"),
                        duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                        first_response_ms=slot.last_first_work_ms,
                    )
                    slot_header_val = slot.slot_key
            except BridgeUnavailableError as exc:
                distribution.record_usage(principal, error=True)
                usage_ledger.record_failed_request(
                    client=_client_var.get(),
                    request_id=completion_id, requested_model=model_name, task_type=request_task_type,
                    tenant_id=principal.tenant_id, tenant_name=t_label_for_err, client_ip=principal.client_ip,
                    session_id=clean_visible_sid, prompt_preview=prompt_preview_text,
                    status="error", status_code=503, error_code="browser_not_connected", error_message=str(exc),
                    duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                )
                return _openai_error_response(503, str(exc), "bridge_unavailable_error", "browser_not_connected")
            except BridgeTimeoutError as exc:
                distribution.record_usage(principal, error=True)
                usage_ledger.record_failed_request(
                    client=_client_var.get(),
                    request_id=completion_id, requested_model=model_name, task_type=request_task_type,
                    tenant_id=principal.tenant_id, tenant_name=t_label_for_err, client_ip=principal.client_ip,
                    session_id=clean_visible_sid, prompt_preview=prompt_preview_text,
                    status="timeout", status_code=504, error_code="browser_timeout", error_message=str(exc),
                    duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                )
                return _openai_error_response(504, str(exc), "timeout_error", "browser_timeout")
            except (BridgeExecutionError, ToolProtocolError, BrowserTaskFailure) as exc:
                distribution.record_usage(principal, error=True)
                usage_ledger.record_failed_request(
                    client=_client_var.get(),
                    request_id=completion_id, requested_model=model_name, task_type=request_task_type,
                    tenant_id=principal.tenant_id, tenant_name=t_label_for_err, client_ip=principal.client_ip,
                    session_id=clean_visible_sid, prompt_preview=prompt_preview_text,
                    status="error", status_code=502, error_code="dom_execution_failed", error_message=str(exc),
                    duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                )
                return _openai_error_response(502, str(exc), "bridge_execution_error", "dom_execution_failed")
            finally:
                if not is_probe_req:
                    distribution.finish_live_task(completion_id)

            resp_payload = build_chat_completion_response(
                request_id=completion_id,
                model=raw_model_name,
                reply_text=parsed.content,
                prompt_text=usage_prompt,
                created=created_ts,
                tool_calls=parsed.tool_calls or None,
                finish_reason=parsed.finish_reason,
                attachments=saved_outputs or None,
            )
            resp_headers = {"X-Bridge-Slot": slot_header_val}
            client_visible_sid = _unscope_session_header(explicit_session_id, principal)
            if client_visible_sid:
                resp_headers["X-Bridge-Session-Id"] = client_visible_sid
            if completed_compaction_rec is not None and request_task_type != "compaction":
                context_builder.mark_compaction_delivered(
                    completed_compaction_rec.slot_key,
                    completed_compaction_rec.compaction_seq,
                )
            return JSONResponse(content=resp_payload, headers=resp_headers)

        browser_stream_lease = await _StreamPermitLease(principal, raw_model_name).enter()
        if not is_probe_req:
            distribution.register_live_task(
                completion_id,
                principal,
                model=model_name,
                task_type=request_task_type,
                session_id=clean_visible_sid,
                prompt_preview=prompt_preview_text,
                stream=True,
                state="queued",
            )

        async def close_browser_stream():
            if not is_probe_req:
                distribution.finish_live_task(completion_id)
            await browser_stream_lease.close()

        async def browser_sse() -> AsyncIterator[str]:
            initial = build_chat_completion_chunk(
                request_id=completion_id,
                model=raw_model_name,
                delta={"role": "assistant", "content": ""},
                created=created_ts,
            )
            yield f"data: {json.dumps(initial, ensure_ascii=False)}\n\n"

            processor = ToolStreamProcessor(
                tools=norm_tools,
                tool_choice=norm_tool_choice,
                parallel_tool_calls=request.parallel_tool_calls,
                response_format=request.response_format,
            )
            finish_reason = "stop"
            completion_usage_str = ""
            prompt_for_usage_str = usage_prompt
            emitted_content: list[str] = []

            try:
                handoff_cleanup_triggered = False
                stream_compaction_rec: Optional[PendingCompactionCleanup] = None
                async with (
                    conversation_slot(
                        request_messages=request.messages,
                        model_name=model_name,
                        explicit_session_id=explicit_session_id,
                        tools_active=tools_active,
                        queue_timeout=cfg.queue_timeout_seconds,
                        ephemeral_probe=is_probe_req,
                        ephemeral_compaction=is_compaction_req,
                        tenant_id=principal.tenant_id,
                        strict_session_affinity=bool(verified_thread_id),
                    ) as (slot, effective_sid, resumed_from_archive),
                    AsyncExitStack() as stream_cleanup,
                ):
                    session_key = slot.slot_key
                    if not is_probe_req:
                        distribution.update_live_task(
                            completion_id,
                            state="running",
                            slot_key=session_key,
                            tab_id=slot.tab_id,
                        )
                    max_auto_retries = max(0, int(cfg.max_auto_retries))
                    continuation_mode = False
                    for auto_retry_idx in range(max_auto_retries + 1):
                        processor = ToolStreamProcessor(
                            tools=norm_tools,
                            tool_choice=norm_tool_choice,
                            parallel_tool_calls=request.parallel_tool_calls,
                            response_format=request.response_format,
                        )
                        cont_overlap_trimmed = not continuation_mode
                        cont_overlap_buf = ""
                        active_reset_chat = False
                        try:
                            if not continuation_mode:
                                prepared = context_builder.build(
                                    messages=request.messages,
                                    model=model_name,
                                    session_key=session_key,
                                    verified_session_id=effective_sid if verified_thread_id else None,
                                    tools=norm_tools,
                                    tool_choice=norm_tool_choice,
                                    parallel_tool_calls=request.parallel_tool_calls,
                                    response_format=request.response_format,
                                )
                                turn_attachments, turn_skipped_markers = _resolve_turn_attachments(prepared)
                                prepared.prompt = reference_historical_images(prepared.prompt, turn_skipped_markers)
                                sent_attachments = [att for att in turn_attachments if att["id"] in prepared.prompt]
                                turn_logical_in_tokens = usage_text_tokens + estimate_attachment_input_tokens(turn_attachments)
                                record_context(request, prepared, turn_attachments, turn_skipped_markers, text_tokens=usage_text_tokens)
                                if resumed_from_archive and principal.is_host:
                                    context_diagnostics["resumed_archived_session"] = True
                                active_prompt = prepared.prompt
                                active_reset_chat = prepared.reset_chat
                                active_sent_attachments = sent_attachments
                                allow_delta_check = prepared.strategy_used == "smart_incremental_delta"
                            else:
                                already_prefix = "".join(emitted_content)
                                tail_anchor = already_prefix[-160:]
                                active_prompt = (
                                    "[Seamless Continuation — Previous Reply Cut Off Mid-Stream]\n"
                                    "Your immediately preceding reply in this chat was interrupted and cut off partway through.\n"
                                    "The client has ALREADY received everything up to and including this exact ending snippet:\n"
                                    f"<already_sent_tail>{tail_anchor}</already_sent_tail>\n"
                                    "Continue writing ONLY the remaining text starting immediately from the very next character after `<already_sent_tail>`.\n"
                                    "Do NOT repeat any already-sent text, do NOT add any preamble or apology, and complete the response cleanly."
                                )
                                active_reset_chat = False
                                active_sent_attachments = []
                                allow_delta_check = bool(verified_thread_id and prepared.strategy_used == "smart_incremental_delta")

                            stream_out_images: list[dict[str, Any]] = []
                            stream_out_files: list[dict[str, Any]] = []
                            for delta_attempt in range(2):
                                expected_vsid = (
                                    extract_vertex_session_id(
                                        context_builder.get_session_url(session_key) or slot.tab_url or ""
                                    )
                                    if allow_delta_check
                                    else ""
                                )
                                require_existing_history = bool(allow_delta_check)
                                stream_out_images = []
                                stream_out_files = []
                                dispatch_stream = hub.dispatch_stream_on_slot(
                                    slot=slot,
                                    prompt=active_prompt,
                                    target_model=target_web_model,
                                    reset_chat=active_reset_chat,
                                    suppress_citations=suppress_citations,
                                    request_timeout=cfg.request_timeout_seconds,
                                    attachments=active_sent_attachments,
                                    output_images=stream_out_images,
                                    output_files=stream_out_files,
                                    require_existing_history=require_existing_history,
                                    expected_session_id=expected_vsid or None,
                                )
                                stream_cleanup.push_async_callback(dispatch_stream.aclose)
                                try:
                                    async for delta in dispatch_stream:
                                        if (
                                            not handoff_cleanup_triggered
                                            and superseded_compactions
                                            and (slot.last_dispatch_submitted or bool(delta))
                                        ):
                                            handoff_cleanup_triggered = True
                                            schedule_compaction_resets(
                                                superseded_compactions, exclude_slot_key=session_key
                                            )
                                        if not delta:
                                            continue
                                        for safe_piece in processor.feed(delta):
                                            if not cont_overlap_trimmed:
                                                cont_overlap_buf += safe_piece
                                                if len(cont_overlap_buf) < 240:
                                                    continue
                                                safe_piece = _trim_continuation_overlap(
                                                    "".join(emitted_content), cont_overlap_buf
                                                )
                                                cont_overlap_buf = ""
                                                cont_overlap_trimmed = True
                                                if not safe_piece:
                                                    continue
                                            emitted_content.append(safe_piece)
                                            chunk = build_chat_completion_chunk(
                                                request_id=completion_id,
                                                model=raw_model_name,
                                                delta={"content": safe_piece},
                                                created=created_ts,
                                            )
                                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                                    break
                                except BridgeExecutionError as exc:
                                    if (
                                        not continuation_mode
                                        and delta_attempt == 0
                                        and not emitted_content
                                        and not slot.last_dispatch_submitted
                                        and "ERR_EMPTY_SESSION_FOR_DELTA" in str(exc)
                                    ):
                                        await dispatch_stream.aclose()
                                        if verified_thread_id and effective_sid:
                                            context_builder.evict_slot_to_archive(session_key)
                                            raise BridgeUnavailableError("原 Gemini 聊天的记录尚未加载，请稍后重试。") from exc
                                        logger.warning(
                                            "Slot %s empty history detected before streaming incremental submit; rebuilding packed context",
                                            session_key,
                                        )
                                        resumed_from_archive = False
                                        context_diagnostics.pop("resumed_archived_session", None)
                                        if expected_vsid:
                                            context_builder.mark_slot_evicted_vsid(session_key, expected_vsid)
                                        context_builder.invalidate_session(session_key)
                                        prepared = context_builder.build(
                                            messages=request.messages,
                                            model=model_name,
                                            session_key=session_key,
                                            tools=norm_tools,
                                            tool_choice=norm_tool_choice,
                                            parallel_tool_calls=request.parallel_tool_calls,
                                            response_format=request.response_format,
                                        )
                                        turn_attachments, turn_skipped_markers = _resolve_turn_attachments(prepared)
                                        prepared.prompt = reference_historical_images(prepared.prompt, turn_skipped_markers)
                                        sent_attachments = [att for att in turn_attachments if att["id"] in prepared.prompt]
                                        turn_logical_in_tokens = usage_text_tokens + estimate_attachment_input_tokens(turn_attachments)
                                        record_context(request, prepared, turn_attachments, turn_skipped_markers, text_tokens=usage_text_tokens)
                                        active_prompt = prepared.prompt
                                        active_reset_chat = prepared.reset_chat
                                        active_sent_attachments = sent_attachments
                                        allow_delta_check = prepared.strategy_used == "smart_incremental_delta"
                                        continue
                                    raise

                            tail_pieces, parsed = processor.finalize()
                            saved_stream_outputs = persist_browser_outputs(
                                stream_out_images,
                                stream_out_files,
                                image_output_dir,
                                file_store,
                                pub_base_url,
                                tenant_id=principal.tenant_id,
                            )
                            saved_stream_outputs, stream_img_cnt, stream_vid_cnt = _filter_and_count_outputs(
                                saved_stream_outputs,
                                turn_atts=turn_attachments,
                                has_tool_calls=parsed.has_tool_calls,
                            )
                            if (
                                not continuation_mode
                                and not parsed.has_tool_calls
                                and not (parsed.content or "").strip()
                                and not saved_stream_outputs
                                and not json_mode_active
                                and bool("".join(processor._raw_parts).strip())
                            ):
                                raise ToolProtocolError("网页端仅返回内部控制标记或空白，未交付有效答复。")

                            if not handoff_cleanup_triggered and superseded_compactions:
                                handoff_cleanup_triggered = True
                                schedule_compaction_resets(
                                    superseded_compactions, exclude_slot_key=session_key
                                )
                            record_reply_protocol(parsed, session_key, request)
                            pending_tail_str = "".join(tail_pieces)
                            if not cont_overlap_trimmed:
                                pending_tail_str = _trim_continuation_overlap(
                                    "".join(emitted_content),
                                    cont_overlap_buf + pending_tail_str,
                                )
                                cont_overlap_buf = ""
                                cont_overlap_trimmed = True
                            if pending_tail_str:
                                for safe_piece in split_text_slices(pending_tail_str):
                                    emitted_content.append(safe_piece)
                                    chunk = build_chat_completion_chunk(
                                        request_id=completion_id,
                                        model=raw_model_name,
                                        delta={"content": safe_piece},
                                        created=created_ts,
                                    )
                                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                            if continuation_mode:
                                merged_text = "".join(emitted_content).strip()
                                parsed.content = merged_text or (None if parsed.has_tool_calls else "")
                            break
                        except (BridgeExecutionError, BridgeTimeoutError, ToolProtocolError, BrowserTaskFailure) as exc:
                            slot_client = hub._clients.get(slot.client_id)
                            was_submitted = bool(slot.last_dispatch_submitted)
                            pre_submit_recoverable = (
                                not was_submitted
                                and not emitted_content
                                and _is_recoverable_pre_submit_bridge_error(exc)
                            )
                            can_auto_retry = (
                                auto_retry_idx < max_auto_retries
                                and not _is_non_retryable_bridge_error(exc)
                                and ((was_submitted and bool(slot.tab_ready)) or pre_submit_recoverable)
                                and bool(slot_client and slot_client.is_alive())
                            )
                            if can_auto_retry and not emitted_content:
                                err_kind = _classify_failed_turn_kind(exc)
                                preserved = context_builder.record_failed_turn(
                                    session_key,
                                    kind=err_kind,
                                    reason=str(exc),
                                    submitted=was_submitted,
                                    tab_reset=bool(slot.last_dispatch_tab_reset),
                                    verified_session_id=effective_sid if verified_thread_id else None,
                                    fallback_session_url=slot.tab_url or "",
                                )
                                if (
                                    verified_thread_id
                                    and not preserved
                                    and prepared.strategy_used == "smart_incremental_delta"
                                    and not context_builder.is_poisoned_reset_slot(session_key)
                                ):
                                    raise BridgeUnavailableError("原 Gemini 聊天暂时中断，请稍后重试。") from exc
                                if isinstance(exc, (ToolProtocolError, BrowserTaskFailure)):
                                    hub.record_reply_error(slot, str(exc))
                                logger.warning(
                                    "Auto-retrying browser stream (%d/%d, kind=%s, preserved=%s) on slot=%s: %s",
                                    auto_retry_idx + 1,
                                    max_auto_retries,
                                    err_kind,
                                    preserved,
                                    session_key,
                                    exc,
                                )
                                resumed_from_archive = False
                                slot.last_dispatch_submitted = False
                                slot.last_dispatch_tab_reset = False
                                if pre_submit_recoverable:
                                    await asyncio.sleep(1.0 if "历史会话" in str(exc) else 0.35)
                                continue
                            unexpected_tab_wipe = bool(slot.last_dispatch_tab_reset and not active_reset_chat)
                            if (
                                can_auto_retry
                                and emitted_content
                                and not processor._capturing_tool
                                and not unexpected_tab_wipe
                                and isinstance(exc, (BridgeExecutionError, BridgeTimeoutError, IncompleteReplyError))
                            ):
                                logger.warning(
                                    "Auto-continuing interrupted browser stream (%d/%d, emitted_chars=%d) on slot=%s: %s",
                                    auto_retry_idx + 1,
                                    max_auto_retries,
                                    sum(len(p) for p in emitted_content),
                                    session_key,
                                    exc,
                                )
                                continuation_mode = True
                                slot.last_dispatch_submitted = False
                                continue
                            raise
                    if saved_stream_outputs:
                        if not parsed.has_tool_calls and not json_mode_active:
                            md_links = format_artifacts_markdown(saved_stream_outputs, parsed.content or "")
                            if md_links and (not tools_active or not (parsed.content or "").strip()):
                                extra = ("\n\n" if (parsed.content or "").strip() else "") + md_links
                                parsed.content = (parsed.content or "") + extra
                                chunk = build_chat_completion_chunk(
                                    request_id=completion_id,
                                    model=raw_model_name,
                                    delta={"content": extra, "attachments": saved_stream_outputs},
                                    created=created_ts,
                                )
                                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                            else:
                                chunk = build_chat_completion_chunk(
                                    request_id=completion_id,
                                    model=raw_model_name,
                                    delta={"attachments": saved_stream_outputs},
                                    created=created_ts,
                                )
                                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    slot.pending_tool_call_until = (
                        time.time() + 60.0 if parsed.has_tool_calls else 0.0
                    )

                    effective_slot_model = slot.active_model or target_web_model
                    sent_att_toks = estimate_attachment_input_tokens(sent_attachments)
                    web_sent_toks = estimate_tokens(prepared.prompt) + sent_att_toks
                    reused_toks = (
                        max(0, turn_logical_in_tokens - web_sent_toks)
                        if prepared.strategy_used == "smart_incremental_delta"
                        else 0
                    )
                    turn_completed = False
                    if parsed.has_tool_calls:
                        finish_reason = "tool_calls"
                        for tc_batch in build_sse_tool_call_deltas(parsed.tool_calls):
                            tc_chunk = build_chat_completion_chunk(
                                request_id=completion_id,
                                model=raw_model_name,
                                delta={"tool_calls": tc_batch},
                                created=created_ts,
                            )
                            yield f"data: {json.dumps(tc_chunk, ensure_ascii=False)}\n\n"
                        completion_usage_str = (parsed.content or "") + " " + json.dumps(
                            parsed.tool_calls, ensure_ascii=False
                        )
                        context_builder.record_completed_turn(
                            session_key=session_key,
                            sent_history=prepared.normalized_history,
                            assistant_reply=parsed.content or "",
                            assistant_tool_calls=parsed.tool_calls,
                            active_model=effective_slot_model,
                            tools_fingerprint=prepared.tools_fingerprint,
                            system_fingerprint=prepared.system_fingerprint,
                            logical_prompt_tokens=turn_logical_in_tokens,
                            web_prompt_tokens=web_sent_toks,
                            last_strategy=prepared.strategy_used,
                            session_url=slot.tab_url or None,
                            explicit_session_id=effective_sid,
                            is_compaction=is_compaction_req,
                            tenant_id=principal.tenant_id,
                        )
                        turn_completed = True
                    else:
                        full_reply = (parsed.content or "").strip()
                        completion_usage_str = full_reply
                        if full_reply or saved_stream_outputs:
                            context_builder.record_completed_turn(
                                session_key=session_key,
                                sent_history=prepared.normalized_history,
                                assistant_reply=full_reply,
                                active_model=effective_slot_model,
                                tools_fingerprint=prepared.tools_fingerprint,
                                system_fingerprint=prepared.system_fingerprint,
                                logical_prompt_tokens=turn_logical_in_tokens,
                                web_prompt_tokens=web_sent_toks,
                                last_strategy=prepared.strategy_used,
                                session_url=slot.tab_url or None,
                                explicit_session_id=effective_sid,
                                is_compaction=is_compaction_req,
                                tenant_id=principal.tenant_id,
                            )
                            if is_compaction_req and full_reply:
                                stream_compaction_rec = context_builder.register_completed_compaction(
                                    session_key,
                                    session_url=slot.tab_url or None,
                                    origin_session_id=explicit_session_id,
                                    summary_text=full_reply,
                                    pre_compact_turn_count=len(prepared.normalized_history),
                                    tenant_id=principal.tenant_id,
                                )
                            turn_completed = True
                    if turn_completed:
                        slot_ctx = context_builder.get_slot_context_metrics(session_key) or {}
                        s_eff_task_type, s_eff_audio_cnt = classify_turn_task(
                            request_task_type,
                            is_compaction=is_compaction_req,
                            images_generated=stream_img_cnt,
                            videos_generated=stream_vid_cnt,
                            input_attachments=turn_attachments,
                            coding_tools_active=coding_tools_mode,
                        )
                        _record_request_with_tenant(
                            principal,
                            request_id=completion_id,
                            requested_model=model_name,
                            prompt_tokens=turn_logical_in_tokens,
                            completion_tokens=estimate_tokens(completion_usage_str),
                            browser_active_model=effective_slot_model,
                            task_type=s_eff_task_type,
                            strategy=prepared.strategy_used,
                            cached_tokens=reused_toks,
                            delta_prompt_tokens=max(0, turn_logical_in_tokens - reused_toks),
                            images_generated=stream_img_cnt,
                            videos_generated=stream_vid_cnt,
                            audio_requests=s_eff_audio_cnt,
                            slot_key=session_key,
                            tab_id=slot.tab_id,
                            session_id=effective_sid or explicit_session_id,
                            session_title=context_builder.get_session_title(session_key),
                            prompt_preview=prompt_preview_text,
                            reply_preview=_extract_reply_preview(parsed.content, parsed.tool_calls),
                            tool_calls_count=len(parsed.tool_calls or []),
                            context_tokens=slot_ctx.get("total_context_tokens"),
                            context_limit=slot_ctx.get("context_limit_tokens"),
                            duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                            first_response_ms=slot.last_first_work_ms,
                        )
            except (BridgeUnavailableError, BridgeTimeoutError, BridgeExecutionError, ToolProtocolError, BrowserTaskFailure) as exc:
                distribution.record_usage(principal, error=True)
                usage_ledger.record_failed_request(
                    client=_client_var.get(),
                    request_id=completion_id, requested_model=model_name, task_type=request_task_type,
                    tenant_id=principal.tenant_id, tenant_name=t_label_for_err, client_ip=principal.client_ip,
                    session_id=clean_visible_sid, prompt_preview=prompt_preview_text,
                    status="timeout" if isinstance(exc, BridgeTimeoutError) else "error",
                    status_code=504 if isinstance(exc, BridgeTimeoutError) else 502,
                    error_code="browser_stream_failed", error_message=str(exc),
                    duration_ms=int((time.monotonic() - req_started_mono) * 1000),
                )
                yield "data: " + json.dumps({"error": {"message": str(exc), "type": "bridge_error", "code": "browser_failed"}}, ensure_ascii=False) + "\n\n"
                return
            finally:
                await close_browser_stream()

            stop_chunk = build_chat_completion_chunk(
                request_id=completion_id,
                model=raw_model_name,
                delta={},
                finish_reason=finish_reason,
                created=created_ts,
            )
            yield f"data: {json.dumps(stop_chunk, ensure_ascii=False)}\n\n"

            if include_usage:
                usage_chunk = build_chat_completion_chunk(
                    request_id=completion_id,
                    model=raw_model_name,
                    delta={},
                    created=created_ts,
                    usage=build_usage(prompt_for_usage_str, completion_usage_str),
                )
                yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"

            if stream_compaction_rec is not None:
                context_builder.mark_compaction_delivered(
                    stream_compaction_rec.slot_key,
                    stream_compaction_rec.compaction_seq,
                )
            yield "data: [DONE]\n\n"

        sse_headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        client_visible_sid = _unscope_session_header(explicit_session_id, principal)
        if client_visible_sid:
            sse_headers["X-Bridge-Session-Id"] = client_visible_sid

        return ClosingStreamingResponse(
            client_stream(browser_sse(), raw_model_name),
            media_type="text/event-stream",
            headers=sse_headers,
            on_close=close_browser_stream,
        )

    return app


_default_app: Optional[FastAPI] = None


def __getattr__(name: str) -> Any:
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    import uvicorn

    runtime_cfg = BridgeSettings.from_env()
    uvicorn.run(
        create_app(runtime_cfg, startup_browser_grace_seconds=15.0),
        host=runtime_cfg.host,
        port=runtime_cfg.port,
        ws_max_size=16 * 1024 * 1024,
        h11_max_incomplete_event_size=16 * 1024 * 1024,
        timeout_graceful_shutdown=5,
    )
