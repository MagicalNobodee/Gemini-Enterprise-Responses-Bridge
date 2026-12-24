"""Independent local token, multimodal & official API cost-equivalence ledger.

Design guarantees:
- Single source of truth by day -> (by_model, by_task) plus an optional archive bucket,
  so resetting `today` or `session` never causes drift or double-counting in `all_time`
  or `by_model`.
- Uses the local `schemas.estimate_tokens` ruler without altering compaction thresholds.
- Covers chat, Codex/Responses, conversation compaction, image gen/edit, video gen, and audio.
- Configurable exchange rate and per-model/media reference rates (no date time-bombs).
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from platform_compat import atomic_write_json, resolve_timezone
from schemas import resolve_target_web_model

logger = logging.getLogger("gemini_bridge.ledger")

DEFAULT_CONTEXT_WINDOW = 1_048_576
DEFAULT_COMPACT_BUDGET = 300_000
DEFAULT_USD_TO_CNY = 6.8
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_IMAGE_UNIT_USD = 0.04
DEFAULT_VIDEO_UNIT_USD = 0.35
MAX_RECENT_REQUESTS = 300
MAX_STORED_DAYS = 180
CLIENT_CALIBRATION_VERSION = 1

# Targeted local-ledger evidence anchors (never blanket date rules across installs).
# Each anchor fires only when a ledger's tenant/task totals match a verified local audit.
_LOCAL_LEDGER_EVIDENCE_RULES: tuple[Dict[str, Any], ...] = (
    {
        "day": "2026-12-19",
        "tenant_id": "host",
        "task_type": "chat",
        "client": "raccoon",
        "all_unattributed_host_task": True,
        "require_tenant_id": "client:cli_d11219c07b45",
        "require_host_task": {
            "requests": 142,
            "prompt_tokens": 19_646_130,
            "completion_tokens": 419_065,
            "total_tokens": 20_065_195,
        },
        "require_direct_client_requests": {"raccoon": 3},
        "max_ts": 1_797_695_297,
    },
)

TASK_LABELS: Dict[str, str] = {
    "chat": "Chat 接口",
    "responses": "Responses 接口",
    "compaction": "长对话浓缩",
    "image_gen": "图片生成",
    "image_edit": "图片修改",
    "video_gen": "视频生成",
    "audio": "语音转写/翻译",
}


def classify_turn_task(
    base_task_type: str = "chat",
    *,
    is_compaction: bool = False,
    images_generated: int = 0,
    videos_generated: int = 0,
    input_attachments: Optional[Sequence[Dict[str, Any]]] = None,
    coding_tools_active: bool = False,
) -> tuple[str, int]:
    """Resolve effective ledger task_type and audio_requests count for a chat/responses turn."""
    atts = [a for a in (input_attachments or ()) if isinstance(a, dict)]
    has_audio_in = any(str(a.get("category") or "").lower() == "audio" for a in atts)
    audio_cnt = 1 if has_audio_in else 0
    if is_compaction or base_task_type == "compaction":
        return "compaction", 0
    if videos_generated > 0:
        return "video_gen", audio_cnt
    if images_generated > 0:
        has_image_in = any(str(a.get("category") or "").lower() == "image" for a in atts)
        return ("image_edit" if has_image_in else "image_gen"), audio_cnt
    if has_audio_in and (
        not coding_tools_active
        or all(str(a.get("category") or "").lower() == "audio" for a in atts)
    ):
        return "audio", audio_cnt
    norm_base = base_task_type if base_task_type in TASK_LABELS else "chat"
    return norm_base, audio_cnt


@dataclass(frozen=True)
class ModelPricingRate:
    canonical_model: str
    display_name: str
    context_window: int
    input_per_1m: float
    cached_input_per_1m: float
    output_per_1m: float
    rate_note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "canonical_model": self.canonical_model,
            "display_name": self.display_name,
            "context_window": self.context_window,
            "input_rate_per_1m": self.input_per_1m,
            "cached_input_rate_per_1m": self.cached_input_per_1m,
            "output_rate_per_1m": self.output_per_1m,
            "rate_note": self.rate_note,
        }


_WEB_KEY_TO_CANONICAL: Dict[str, str] = {
    "4-carbon": "gemini-4-carbon",
    "4-argon": "gemini-4-argon",
    "helium": "gemini-4-helium",
    "neon": "gemini-4-neon",
    "hydrogen": "gemini-4-hydrogen",
    "3.1-pro": "gemini-3.1-pro",
    "3.8-flash": "gemini-3.8-flash",
    "3.7-flash": "gemini-3.7-flash",
    "3.5-flash": "gemini-3.5-flash",
    "2.5-pro": "gemini-2.5-pro",
    "2.5-flash": "gemini-2.5-flash",
}


def _match_label_to_canonical(raw_label: Optional[str]) -> Optional[str]:
    if not raw_label:
        return None
    cleaned = raw_label.strip()
    if not cleaned:
        return None
    via_alias = resolve_target_web_model(cleaned)
    if via_alias in _WEB_KEY_TO_CANONICAL:
        return _WEB_KEY_TO_CANONICAL[via_alias]
    low = cleaned.lower()
    if "carbon" in low:
        return "gemini-4-carbon"
    if "argon" in low:
        return "gemini-4-argon"
    for name in ("helium", "neon", "hydrogen"):
        if name in low:
            return _WEB_KEY_TO_CANONICAL[name]
    if "3.1" in low:
        return "gemini-3.1-pro"
    for version in ("3.8", "3.7", "3.5"):
        if version in low:
            return f"gemini-{version}-flash"
    if "2.5" in low and "pro" in low:
        return "gemini-2.5-pro"
    if "2.5" in low and "flash" in low:
        return "gemini-2.5-flash"
    return None


def resolve_canonical_billing_model(
    requested_model: Optional[str],
    browser_active_model: Optional[str] = None,
    gcloud_fallback_model: Optional[str] = None,
) -> str:
    """Resolve requested OpenAI model + live browser model into a canonical billing key."""
    # A status snapshot can supply just the active tab. Avoid synthesizing Carbon before reading it.
    req_target = resolve_target_web_model(requested_model) if requested_model else None
    if req_target in _WEB_KEY_TO_CANONICAL:
        return _WEB_KEY_TO_CANONICAL[req_target]

    from_browser = _match_label_to_canonical(browser_active_model)
    if from_browser:
        return from_browser

    if requested_model and "gcloud" in requested_model.lower():
        from_gcloud = _match_label_to_canonical(gcloud_fallback_model)
        return from_gcloud or "gemini-2.5-pro"

    from_fuzzy = _match_label_to_canonical(requested_model)
    if from_fuzzy:
        return from_fuzzy

    return "gemini-4-carbon"


def get_model_pricing(
    canonical_model: str,
    prompt_tokens: int = 0,
    overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> ModelPricingRate:
    """Return reference Google Gemini API pricing (USD per 1M tokens) with optional overrides."""
    key = (canonical_model or "").strip().lower()
    if key in _WEB_KEY_TO_CANONICAL:
        key = _WEB_KEY_TO_CANONICAL[key]

    if key == "gemini-4-carbon":
        base = ModelPricingRate(
            canonical_model="gemini-4-carbon",
            display_name="Gemini 4 Carbon",
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=2.00,
            cached_input_per_1m=0.10,
            output_per_1m=10.00,
            rate_note="参考单价 ($2.00 / $0.10 / $10.00 per 1M)",
        )
    elif key == "gemini-4-argon":
        base = ModelPricingRate(
            canonical_model="gemini-4-argon",
            display_name="Gemini 4 Argon",
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=2.00,
            cached_input_per_1m=0.10,
            output_per_1m=10.00,
            rate_note="参考单价 ($2.00 / $0.10 / $10.00 per 1M)",
        )
    elif key == "gemini-3.1-pro":
        if prompt_tokens > 200_000:
            base = ModelPricingRate(
                canonical_model="gemini-3.1-pro",
                display_name="Gemini 3.1 Pro",
                context_window=DEFAULT_CONTEXT_WINDOW,
                input_per_1m=4.00,
                cached_input_per_1m=0.40,
                output_per_1m=18.00,
                rate_note=">200K 长上下文阶梯价 ($4 / $0.40 / $18)",
            )
        else:
            base = ModelPricingRate(
                canonical_model="gemini-3.1-pro",
                display_name="Gemini 3.1 Pro",
                context_window=DEFAULT_CONTEXT_WINDOW,
                input_per_1m=2.00,
                cached_input_per_1m=0.20,
                output_per_1m=12.00,
                rate_note="<=200K 标准价 (>200K 为 $4/$18)",
            )
    elif key == "gemini-3.8-flash":
        base = ModelPricingRate(
            canonical_model="gemini-3.8-flash",
            display_name="Gemini 3.8 Flash",
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=0.75,
            cached_input_per_1m=0.075,
            output_per_1m=3.75,
            rate_note="参考单价 ($0.75 / $0.075 / $3.75 per 1M)",
        )
    elif key in ("gemini-3.7-flash", "gemini-3.5-flash", "gemini-4-helium", "gemini-4-neon", "gemini-4-hydrogen"):
        base = ModelPricingRate(
            canonical_model=key,
            display_name=key.replace("gemini-4-", "gemini-").replace("-", " ").title(),
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=0,
            cached_input_per_1m=0,
            output_per_1m=0,
            rate_note="暂无参考价，仅统计用量",
        )
    elif key == "gemini-2.5-pro":
        if prompt_tokens > 200_000:
            base = ModelPricingRate(
                canonical_model="gemini-2.5-pro",
                display_name="Gemini 2.5 Pro",
                context_window=DEFAULT_CONTEXT_WINDOW,
                input_per_1m=2.50,
                cached_input_per_1m=0.25,
                output_per_1m=15.00,
                rate_note=">200K 长上下文阶梯价 ($2.50 / $0.25 / $15)",
            )
        else:
            base = ModelPricingRate(
                canonical_model="gemini-2.5-pro",
                display_name="Gemini 2.5 Pro",
                context_window=DEFAULT_CONTEXT_WINDOW,
                input_per_1m=1.25,
                cached_input_per_1m=0.125,
                output_per_1m=10.00,
                rate_note="<=200K 标准价 (>200K 为 $2.50/$15)",
            )
    elif key == "gemini-2.5-flash":
        base = ModelPricingRate(
            canonical_model="gemini-2.5-flash",
            display_name="Gemini 2.5 Flash",
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=0.30,
            cached_input_per_1m=0.03,
            output_per_1m=2.50,
            rate_note="官方标准价 ($0.30 / $0.03 / $2.50 per 1M)",
        )
    else:
        base = ModelPricingRate(
            canonical_model="gemini-enterprise-auto",
            display_name="Auto (按 Frontier 默认折算)",
            context_window=DEFAULT_CONTEXT_WINDOW,
            input_per_1m=2.00,
            cached_input_per_1m=0.10,
            output_per_1m=10.00,
            rate_note="网页 Auto 模式默认参考 Frontier 单价",
        )

    if overrides and isinstance(overrides.get(base.canonical_model), dict):
        ov = overrides[base.canonical_model]
        return ModelPricingRate(
            canonical_model=base.canonical_model,
            display_name=str(ov.get("display_name") or base.display_name),
            context_window=int(ov.get("context_window") or base.context_window),
            input_per_1m=float(ov.get("input_per_1m", base.input_per_1m)),
            cached_input_per_1m=float(ov.get("cached_input_per_1m", base.cached_input_per_1m)),
            output_per_1m=float(ov.get("output_per_1m", base.output_per_1m)),
            rate_note=str(ov.get("rate_note") or "自定义覆盖单价"),
        )
    return base


def list_pricing_catalog(
    overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    ordered = [
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-4-helium",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.1-pro",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-2.5-pro",
    ]
    return [get_model_pricing(m, prompt_tokens=0, overrides=overrides).to_dict() for m in ordered]


def estimate_attachment_input_tokens(attachments: Optional[Sequence[Dict[str, Any]]]) -> int:
    """Estimate multimodal input token equivalent for ledger accounting only."""
    if not attachments:
        return 0
    total = 0
    for att in attachments:
        if not isinstance(att, dict):
            continue
        cat = str(att.get("category") or "").lower()
        size_b = int(att.get("size_bytes") or att.get("bytes") or att.get("size") or 0)
        if cat == "image":
            total += 258
        elif cat == "audio":
            total += min(4096, max(64, (size_b or 32_000) // 500))
        elif cat == "video":
            total += min(8192, max(258, (size_b or 128_000) // 2000))
        else:
            total += min(4096, max(128, (size_b or 16_000) // 1200))
    return total


_BUCKET_INT_KEYS = (
    "requests",
    "prompt_tokens",
    "cached_tokens",
    "delta_prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "images_generated",
    "videos_generated",
    "audio_requests",
    "compactions",
)
_BUCKET_FLOAT_KEYS = (
    "equivalent_cost_usd",
    "cached_equivalent_cost_usd",
)


def empty_bucket() -> Dict[str, Any]:
    out: Dict[str, Any] = {k: 0 for k in _BUCKET_INT_KEYS}
    for fk in _BUCKET_FLOAT_KEYS:
        out[fk] = 0.0
    return out


def sanitize_bucket(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    b = empty_bucket()
    if not isinstance(raw, dict):
        return b
    for k in _BUCKET_INT_KEYS:
        try:
            b[k] = max(0, int(raw.get(k) or 0))
        except (TypeError, ValueError):
            b[k] = 0
    for fk in _BUCKET_FLOAT_KEYS:
        try:
            b[fk] = round(max(0.0, float(raw.get(fk) or 0.0)), 8)
        except (TypeError, ValueError):
            b[fk] = 0.0
    return b


def merge_bucket_into(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    for k in _BUCKET_INT_KEYS:
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    for fk in _BUCKET_FLOAT_KEYS:
        dst[fk] = round(float(dst.get(fk) or 0.0) + float(src.get(fk) or 0.0), 8)


def _subtract_bucket(lhs: Optional[Dict[str, Any]], rhs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    a = sanitize_bucket(lhs)
    b = sanitize_bucket(rhs)
    out = empty_bucket()
    for k in _BUCKET_INT_KEYS:
        out[k] = max(0, int(a[k]) - int(b[k]))
    for fk in _BUCKET_FLOAT_KEYS:
        out[fk] = round(max(0.0, float(a[fk]) - float(b[fk])), 8)
    return out


def _min_bucket(lhs: Optional[Dict[str, Any]], rhs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    a = sanitize_bucket(lhs)
    b = sanitize_bucket(rhs)
    out = empty_bucket()
    for k in _BUCKET_INT_KEYS:
        out[k] = min(int(a[k]), int(b[k]))
    for fk in _BUCKET_FLOAT_KEYS:
        out[fk] = round(min(float(a[fk]), float(b[fk])), 8)
    return out


def _scale_bucket_by_requests(bucket: Optional[Dict[str, Any]], target_requests: int) -> Dict[str, Any]:
    src = sanitize_bucket(bucket)
    total_req = int(src["requests"])
    req = max(0, min(int(target_requests or 0), total_req))
    if req <= 0 or total_req <= 0:
        return empty_bucket()
    if req >= total_req:
        return dict(src)
    ratio = req / float(total_req)
    out = empty_bucket()
    for k in _BUCKET_INT_KEYS:
        out[k] = req if k == "requests" else min(int(src[k]), int(round(int(src[k]) * ratio)))
    out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    for fk in _BUCKET_FLOAT_KEYS:
        out[fk] = round(min(float(src[fk]), float(src[fk]) * ratio), 8)
    return out


def _shift_unknown_client_bucket(group: Dict[str, Any], target_client: str, needed: Dict[str, Any]) -> bool:
    if target_client not in CLIENT_LABELS or target_client == "unknown":
        return False
    by_client = group.setdefault("by_client", {})
    unknown_b = by_client.get("unknown")
    if not isinstance(unknown_b, dict) or int(unknown_b.get("requests") or 0) <= 0:
        return False
    delta = _min_bucket(unknown_b, needed)
    if int(delta.get("requests") or 0) <= 0:
        return False
    for k in _BUCKET_INT_KEYS:
        unknown_b[k] = max(0, int(unknown_b.get(k) or 0) - int(delta[k]))
    for fk in _BUCKET_FLOAT_KEYS:
        unknown_b[fk] = round(max(0.0, float(unknown_b.get(fk) or 0.0) - float(delta[fk])), 8)
    if int(unknown_b.get("requests") or 0) == 0 and not any(int(unknown_b.get(k) or 0) for k in _BUCKET_INT_KEYS):
        for fk in _BUCKET_FLOAT_KEYS:
            residue = float(unknown_b.get(fk) or 0.0)
            if 0.0 < residue <= 1e-6:
                delta[fk] = round(float(delta[fk]) + residue, 8)
                unknown_b[fk] = 0.0
        if all(float(unknown_b.get(fk) or 0.0) == 0.0 for fk in _BUCKET_FLOAT_KEYS):
            by_client.pop("unknown", None)
    merge_bucket_into(by_client.setdefault(target_client, empty_bucket()), delta)
    merge_bucket_into(group.setdefault("inferred_by_client", {}).setdefault(target_client, empty_bucket()), delta)
    return True


CLIENT_LABELS = {
    "codex": "Codex", "raccoon": "商汤小浣熊", "trae": "Trae",
    "dashboard": "网关控制台", "unknown": "未识别",
}


def identify_client(identity: str) -> str:
    """Attribution only. Never use for authentication or quotas."""
    for key, pattern in (
        ("trae", r"trae(?:cn|code|work)?"),
        ("raccoon", r"商汤小浣熊|小浣熊|raccoon(?:work|code)?|box[-_]agent"),
        ("codex", r"codex"),
    ):
        if re.search(r"(?<![a-z0-9])(?:" + pattern + r")(?![a-z0-9])", identity, re.I):
            return key
    return "unknown"


def _legacy_clients(group: Dict[str, Any]) -> Dict[str, Any]:
    # Older days may predate tenant accounting. Attribute only named clients.
    remainder = dict(group["summary"])
    clients = {}
    for tenant in group["by_tenant"].values():
        client = identify_client(tenant["tenant_name"])
        bucket = tenant["summary"]
        if client == "unknown" or not bucket["requests"]:
            continue
        if any(bucket[k] > remainder[k] + 1e-8 for k in remainder):
            continue
        merge_bucket_into(clients.setdefault(client, empty_bucket()), bucket)
        for k in remainder:
            remainder[k] = max(0, round(remainder[k] - bucket[k], 8))
    if any(remainder.values()):
        clients["unknown"] = remainder
    return clients


def _read_clients(raw: Dict[str, Any], group: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw.get("by_client"), dict):
        if "by_tenant" in group:
            return _legacy_clients(group)
        return ({identify_client(group["tenant_name"]): dict(group["summary"])}
                if group["summary"]["requests"] else {})
    clients = {}
    for key, bucket in raw["by_client"].items():
        client = key if key in CLIENT_LABELS else "unknown"
        merge_bucket_into(clients.setdefault(client, empty_bucket()), sanitize_bucket(bucket))
    return clients


def _read_inferred_clients(raw: Dict[str, Any], by_client: Dict[str, Any]) -> Dict[str, Any]:
    raw_inf = raw.get("inferred_by_client")
    if not isinstance(raw_inf, dict):
        return {}
    inferred: Dict[str, Any] = {}
    for key, bucket in raw_inf.items():
        if key not in CLIENT_LABELS or key == "unknown" or key not in by_client:
            continue
        clamped = _min_bucket(by_client[key], sanitize_bucket(bucket))
        if int(clamped.get("requests") or 0) > 0:
            merge_bucket_into(inferred.setdefault(key, empty_bucket()), clamped)
    return inferred


def empty_group() -> Dict[str, Any]:
    return {
        "summary": empty_bucket(),
        "by_model": {},
        "by_task": {},
        "by_tenant": {},
        "by_client": {},
        "inferred_by_client": {},
    }


def empty_tenant_group(tenant_name: str = "") -> Dict[str, Any]:
    return {
        "tenant_name": tenant_name,
        "by_client": {},
        "inferred_by_client": {},
        "errors": 0,
        "summary": empty_bucket(),
        "by_model": {},
        "by_task": {},
    }


def sanitize_tenant_group(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    tg = empty_tenant_group()
    if not isinstance(raw, dict):
        return tg
    tg["tenant_name"] = str(raw.get("tenant_name") or "")
    try:
        tg["errors"] = max(0, int(raw.get("errors") or 0))
    except (TypeError, ValueError):
        tg["errors"] = 0
    tg["summary"] = sanitize_bucket(raw.get("summary"))
    if isinstance(raw.get("by_model"), dict):
        for mk, mv in raw["by_model"].items():
            if isinstance(mv, dict):
                tg["by_model"][str(mk)] = sanitize_bucket(mv)
    if isinstance(raw.get("by_task"), dict):
        for tk, tv in raw["by_task"].items():
            if isinstance(tv, dict):
                tg["by_task"][str(tk)] = sanitize_bucket(tv)
    tg["by_client"] = _read_clients(raw, tg)
    tg["inferred_by_client"] = _read_inferred_clients(raw, tg["by_client"])
    return tg


def merge_tenant_group_into(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    if src.get("tenant_name"):
        dst["tenant_name"] = str(src["tenant_name"])
    dst["errors"] = int(dst.get("errors") or 0) + int(src.get("errors") or 0)
    for client, bucket in src.get("by_client", {}).items():
        merge_bucket_into(dst["by_client"].setdefault(client, empty_bucket()), bucket)
    for client, bucket in src.get("inferred_by_client", {}).items():
        merge_bucket_into(dst.setdefault("inferred_by_client", {}).setdefault(client, empty_bucket()), bucket)
    merge_bucket_into(dst["summary"], src.get("summary") or empty_bucket())
    for mk, mb in (src.get("by_model") or {}).items():
        target_m = dst["by_model"].setdefault(mk, empty_bucket())
        merge_bucket_into(target_m, mb)
    for tk, tb in (src.get("by_task") or {}).items():
        target_t = dst["by_task"].setdefault(tk, empty_bucket())
        merge_bucket_into(target_t, tb)

def sanitize_group(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    g = empty_group()
    if not isinstance(raw, dict):
        return g
    g["summary"] = sanitize_bucket(raw.get("summary"))
    if isinstance(raw.get("by_model"), dict):
        for mk, mv in raw["by_model"].items():
            if isinstance(mv, dict):
                g["by_model"][str(mk)] = sanitize_bucket(mv)
    if isinstance(raw.get("by_task"), dict):
        for tk, tv in raw["by_task"].items():
            if isinstance(tv, dict):
                g["by_task"][str(tk)] = sanitize_bucket(tv)
    if isinstance(raw.get("by_tenant"), dict):
        for tid, tv in raw["by_tenant"].items():
            if isinstance(tv, dict):
                g["by_tenant"][str(tid)] = sanitize_tenant_group(tv)
    g["by_client"] = _read_clients(raw, g)
    g["inferred_by_client"] = _read_inferred_clients(raw, g["by_client"])
    return g


def merge_group_into(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    merge_bucket_into(dst["summary"], src["summary"])
    for mk, mb in (src.get("by_model") or {}).items():
        target_m = dst["by_model"].setdefault(mk, empty_bucket())
        merge_bucket_into(target_m, mb)
    for tk, tb in (src.get("by_task") or {}).items():
        target_t = dst["by_task"].setdefault(tk, empty_bucket())
        merge_bucket_into(target_t, tb)
    for client, bucket in src.get("by_client", {}).items():
        merge_bucket_into(dst["by_client"].setdefault(client, empty_bucket()), bucket)
    for client, bucket in src.get("inferred_by_client", {}).items():
        merge_bucket_into(dst.setdefault("inferred_by_client", {}).setdefault(client, empty_bucket()), bucket)
    dst_tenants = dst.setdefault("by_tenant", {})
    for tid, tgroup in (src.get("by_tenant") or {}).items():
        target_ten = dst_tenants.setdefault(tid, empty_tenant_group(str(tgroup.get("tenant_name") or "")))
        merge_tenant_group_into(target_ten, tgroup)


def enrich_bucket(bucket: Dict[str, Any], usd_to_cny: float) -> Dict[str, Any]:
    uncached_usd = float(bucket.get("equivalent_cost_usd") or 0.0)
    cached_usd = float(bucket.get("cached_equivalent_cost_usd") or 0.0)
    saved_usd = max(0.0, uncached_usd - cached_usd)
    p_tok = int(bucket.get("prompt_tokens") or 0)
    c_hit = int(bucket.get("cached_tokens") or 0)
    out: Dict[str, Any] = {k: int(bucket.get(k) or 0) for k in _BUCKET_INT_KEYS}
    out.update(
        {
            "equivalent_cost_usd": round(uncached_usd, 6),
            "cached_equivalent_cost_usd": round(cached_usd, 6),
            "saved_cost_usd": round(saved_usd, 6),
            "equivalent_cost_cny": round(uncached_usd * usd_to_cny, 4),
            "cached_equivalent_cost_cny": round(cached_usd * usd_to_cny, 4),
            "saved_cost_cny": round(saved_usd * usd_to_cny, 4),
            "cache_hit_pct": round((c_hit / p_tok) * 100.0, 1) if p_tok > 0 else 0.0,
        }
    )
    return out


class UsageLedger:
    """Thread-safe persistent ledger with day-sourced double-entry consistency."""

    def __init__(
        self,
        storage_path: Optional[Union[Path, str]] = None,
        usd_to_cny_rate: float = DEFAULT_USD_TO_CNY,
        timezone_name: str = DEFAULT_TIMEZONE,
        price_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        image_unit_usd: float = DEFAULT_IMAGE_UNIT_USD,
        video_unit_usd: float = DEFAULT_VIDEO_UNIT_USD,
        calibration_rules: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> None:
        self.storage_path: Optional[Path] = Path(storage_path) if storage_path else None
        self.usd_to_cny_rate = usd_to_cny_rate if usd_to_cny_rate > 0 else DEFAULT_USD_TO_CNY
        self.timezone_name = timezone_name or DEFAULT_TIMEZONE
        self.price_overrides = copy.deepcopy(price_overrides) if isinstance(price_overrides, dict) else {}
        media_ov = self.price_overrides.get("_media") if isinstance(self.price_overrides.get("_media"), dict) else {}
        self.image_unit_usd = max(0.0, float(media_ov.get("image_unit_usd", image_unit_usd)))
        self.video_unit_usd = max(0.0, float(media_ov.get("video_unit_usd", video_unit_usd)))
        self._calibration_rules: List[Dict[str, Any]] = self._resolve_calibration_rules(calibration_rules)

        self._lock = threading.RLock()
        self._started_at = int(time.time())
        self._client_calibration_version: int = CLIENT_CALIBRATION_VERSION
        self._archived: Dict[str, Any] = empty_group()
        self._days: Dict[str, Dict[str, Any]] = {}
        self._session_days: Dict[str, Dict[str, Any]] = {}
        self._recent_requests: List[Dict[str, Any]] = []
        self._load_from_disk()

    def _resolve_calibration_rules(self, explicit_rules: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        rules: List[Dict[str, Any]] = [copy.deepcopy(r) for r in _LOCAL_LEDGER_EVIDENCE_RULES]
        if self.storage_path is not None:
            sidecar = self.storage_path.with_name(self.storage_path.stem + ".calibration.json")
            if sidecar.is_file():
                try:
                    loaded = json.loads(sidecar.read_text(encoding="utf-8"))
                    items = loaded.get("rules") if isinstance(loaded, dict) else loaded
                    if isinstance(items, list):
                        rules.extend(copy.deepcopy(x) for x in items if isinstance(x, dict))
                except Exception as exc:
                    logger.warning("读取账本校准规则 %s 失败: %s", sidecar, exc)
        if explicit_rules is not None:
            rules.extend(copy.deepcopy(x) for x in explicit_rules if isinstance(x, dict))
        return rules

    def _day_key(self, as_of_date: Optional[Union[date, datetime, str]] = None) -> str:
        if isinstance(as_of_date, datetime):
            return as_of_date.date().isoformat()
        if isinstance(as_of_date, date):
            return as_of_date.isoformat()
        if isinstance(as_of_date, str) and as_of_date.strip():
            try:
                return date.fromisoformat(as_of_date.strip()[:10]).isoformat()
            except ValueError:
                pass
        try:
            return datetime.now(resolve_timezone(self.timezone_name)).date().isoformat()
        except Exception:
            return datetime.now().date().isoformat()

    def _load_from_disk(self) -> None:
        if self.storage_path is None or not self.storage_path.is_file():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self._archived = sanitize_group(raw.get("archived"))
            if isinstance(raw.get("days"), dict):
                for dk, dv in raw["days"].items():
                    if isinstance(dv, dict):
                        self._days[str(dk)] = sanitize_group(dv)
            if isinstance(raw.get("recent_requests"), list):
                self._recent_requests = [
                    x for x in raw["recent_requests"][-MAX_RECENT_REQUESTS:] if isinstance(x, dict)
                ]
            for rec in self._recent_requests:
                rec.setdefault("client", identify_client(str(rec.get("tenant_name") or "")))
                if rec.get("task_type") in ("chat", "responses"):
                    rec["task_label"] = TASK_LABELS[rec["task_type"]]
            raw_cal_ver = int(raw.get("client_calibration_version") or 0)
            changed = self._reconcile_misclassified_compactions_unlocked()
            if raw_cal_ver < CLIENT_CALIBRATION_VERSION:
                if self._reconcile_legacy_codex_responses_unlocked():
                    changed = True
                self._client_calibration_version = CLIENT_CALIBRATION_VERSION
                changed = True
            if self._reconcile_evidence_rules_unlocked():
                changed = True
            if changed:
                self._save_to_disk_unlocked()
        except Exception as exc:
            logger.warning("读取本地账本 %s 失败（将重新初始化）: %s", self.storage_path, exc)

    def _reconcile_misclassified_compactions_unlocked(self) -> bool:
        """Reclassify inline compaction records previously logged under responses/chat."""
        changed = False

        def _shift_task_bucket(by_task_map: Dict[str, Dict[str, Any]], old_key: str, rec: Dict[str, Any]) -> bool:
            src_b = by_task_map.get(old_key)
            if not isinstance(src_b, dict) or int(src_b.get("requests") or 0) < 1:
                return False
            dst_b = by_task_map.setdefault("compaction", empty_bucket())
            int_deltas = {
                "requests": 1,
                "prompt_tokens": max(0, int(rec.get("prompt_tokens") or 0)),
                "cached_tokens": max(0, int(rec.get("cached_tokens") or 0)),
                "delta_prompt_tokens": max(0, int(rec.get("delta_prompt_tokens") or 0)),
                "completion_tokens": max(0, int(rec.get("completion_tokens") or 0)),
                "total_tokens": max(0, int(rec.get("total_tokens") or 0)),
            }
            for k, v in int_deltas.items():
                src_b[k] = max(0, int(src_b.get(k) or 0) - v)
                dst_b[k] = int(dst_b.get(k) or 0) + v
            dst_b["compactions"] = int(dst_b.get("compactions") or 0) + 1
            for fk in _BUCKET_FLOAT_KEYS:
                fv = max(0.0, float(rec.get(fk) or 0.0))
                src_b[fk] = round(max(0.0, float(src_b.get(fk) or 0.0) - fv), 8)
                dst_b[fk] = round(float(dst_b.get(fk) or 0.0) + fv, 8)
            if int(src_b.get("requests") or 0) == 0:
                by_task_map.pop(old_key, None)
            return True

        for rec in self._recent_requests:
            if not isinstance(rec, dict):
                continue
            if rec.get("status") != "ok" or rec.get("prompt_preview") != "[上下文压缩归档]":
                continue
            old_task = str(rec.get("task_type") or "")
            if old_task not in {"responses", "chat"} or int(rec.get("compactions") or 0) > 0:
                continue
            dk = str(rec.get("day") or "")
            day_group = self._days.get(dk)
            if isinstance(day_group, dict) and _shift_task_bucket(day_group.setdefault("by_task", {}), old_task, rec):
                day_group["summary"]["compactions"] = int(day_group["summary"].get("compactions") or 0) + 1
                m_key = str(rec.get("model") or "")
                if m_key in day_group.get("by_model", {}):
                    day_group["by_model"][m_key]["compactions"] = (
                        int(day_group["by_model"][m_key].get("compactions") or 0) + 1
                    )
                tid = str(rec.get("tenant_id") or "host")
                t_group = (day_group.get("by_tenant") or {}).get(tid)
                if isinstance(t_group, dict) and _shift_task_bucket(t_group.setdefault("by_task", {}), old_task, rec):
                    t_group["summary"]["compactions"] = int(t_group["summary"].get("compactions") or 0) + 1
                    if m_key in t_group.get("by_model", {}):
                        t_group["by_model"][m_key]["compactions"] = (
                            int(t_group["by_model"][m_key].get("compactions") or 0) + 1
                        )
            rec["task_type"] = "compaction"
            rec["task_label"] = TASK_LABELS["compaction"]
            rec["compactions"] = 1
            changed = True

        return changed

    @staticmethod
    def _local_task_bucket(group: Dict[str, Any], task_key: str) -> Dict[str, Any]:
        day_task = sanitize_bucket((group.get("by_task") or {}).get(task_key))
        non_host_task = empty_bucket()
        for tid, t_group in (group.get("by_tenant") or {}).items():
            if tid == "host" or not isinstance(t_group, dict):
                continue
            merge_bucket_into(non_host_task, sanitize_bucket((t_group.get("by_task") or {}).get(task_key)))
        return _subtract_bucket(day_task, non_host_task)

    @staticmethod
    def _direct_client_bucket(group: Dict[str, Any], client_key: str) -> Dict[str, Any]:
        total_c = sanitize_bucket((group.get("by_client") or {}).get(client_key))
        inferred_c = sanitize_bucket((group.get("inferred_by_client") or {}).get(client_key))
        return _subtract_bucket(total_c, inferred_c)

    @staticmethod
    def _record_bucket_delta(rec: Dict[str, Any]) -> Dict[str, Any]:
        if rec.get("status") != "ok":
            return empty_bucket()
        b = empty_bucket()
        b["requests"] = 1
        for k in _BUCKET_INT_KEYS:
            if k != "requests":
                b[k] = max(0, int(rec.get(k) or 0))
        for fk in _BUCKET_FLOAT_KEYS:
            b[fk] = round(max(0.0, float(rec.get(fk) or 0.0)), 8)
        return b

    def _first_host_tracked_ts_and_day(self) -> tuple[Optional[int], Optional[str]]:
        first_ts: Optional[int] = None
        first_day: Optional[str] = None
        for dk in sorted(self._days.keys()):
            day_group = self._days.get(dk)
            if not isinstance(day_group, dict):
                continue
            host_t = (day_group.get("by_tenant") or {}).get("host")
            host_clients = (host_t.get("by_client") if isinstance(host_t, dict) else None) or {}
            if any(
                ck in CLIENT_LABELS and ck != "unknown" and int((cb or {}).get("requests") or 0) > 0
                for ck, cb in host_clients.items()
                if isinstance(cb, dict)
            ):
                first_day = dk
                break
        for rec in self._recent_requests:
            if not isinstance(rec, dict) or (rec.get("tenant_id") or "host") != "host":
                continue
            c_key = str(rec.get("client") or "unknown")
            if c_key not in CLIENT_LABELS or c_key == "unknown":
                continue
            ts_val = int(rec.get("ts") or 0)
            day_val = str(rec.get("day") or "")
            if ts_val > 0 and (first_ts is None or ts_val < first_ts):
                first_ts = ts_val
                if first_day is None and day_val:
                    first_day = day_val
        return first_ts, first_day

    def _reconcile_codex_responses_in_group(
        self,
        group: Dict[str, Any],
        *,
        preserved_unknown_resp: Optional[Dict[str, Any]] = None,
    ) -> bool:
        changed = False
        keep_unk = sanitize_bucket(preserved_unknown_resp)
        host_t = (group.get("by_tenant") or {}).get("host")
        if isinstance(host_t, dict):
            host_resp = _subtract_bucket(sanitize_bucket((host_t.get("by_task") or {}).get("responses")), keep_unk)
            host_direct = self._direct_client_bucket(host_t, "codex")
            host_target_inf = _subtract_bucket(host_resp, host_direct)
            host_cur_inf = sanitize_bucket((host_t.get("inferred_by_client") or {}).get("codex"))
            if _shift_unknown_client_bucket(host_t, "codex", _subtract_bucket(host_target_inf, host_cur_inf)):
                changed = True

        local_resp = _subtract_bucket(self._local_task_bucket(group, "responses"), keep_unk)
        day_direct = self._direct_client_bucket(group, "codex")
        day_target_inf = _subtract_bucket(local_resp, day_direct)
        day_cur_inf = sanitize_bucket((group.get("inferred_by_client") or {}).get("codex"))
        if _shift_unknown_client_bucket(group, "codex", _subtract_bucket(day_target_inf, day_cur_inf)):
            changed = True
        return changed

    def _reconcile_legacy_codex_responses_unlocked(self) -> bool:
        """One-time idempotent backfill of pre-tracking local Responses into Codex."""
        changed = False
        first_tracked_ts, first_tracked_day = self._first_host_tracked_ts_and_day()

        post_tracking_unknown_by_day: Dict[str, Dict[str, Any]] = {}
        for rec in self._recent_requests:
            if not isinstance(rec, dict) or (rec.get("tenant_id") or "host") != "host":
                continue
            if rec.get("task_type") != "responses" or str(rec.get("client") or "unknown") != "unknown":
                continue
            rec_ts = int(rec.get("ts") or 0)
            rec_day = str(rec.get("day") or "")
            is_post_tracking = (
                (first_tracked_ts is not None and rec_ts >= first_tracked_ts)
                or (first_tracked_day is not None and bool(rec_day) and rec_day > first_tracked_day)
            )
            if is_post_tracking:
                if rec_day:
                    merge_bucket_into(
                        post_tracking_unknown_by_day.setdefault(rec_day, empty_bucket()),
                        self._record_bucket_delta(rec),
                    )
            else:
                rec["client"] = "codex"
                rec["client_inferred"] = True
                changed = True

        if int((self._archived.get("summary") or {}).get("requests") or 0) > 0:
            if self._reconcile_codex_responses_in_group(self._archived):
                changed = True

        for dk, day_group in self._days.items():
            if not isinstance(day_group, dict):
                continue
            if first_tracked_day is not None and dk > first_tracked_day:
                continue
            if self._reconcile_codex_responses_in_group(
                day_group,
                preserved_unknown_resp=post_tracking_unknown_by_day.get(dk),
            ):
                changed = True
        return changed

    def _rule_matches_day_evidence(self, day_group: Dict[str, Any], rule: Dict[str, Any]) -> bool:
        req_tid = str(rule.get("require_tenant_id") or "").strip()
        tenants = day_group.get("by_tenant") or {}
        if req_tid and req_tid not in tenants:
            return False
        req_host_task = rule.get("require_host_task")
        if isinstance(req_host_task, dict):
            host_t = tenants.get("host")
            if not isinstance(host_t, dict):
                return False
            t_key = str(rule.get("task_type") or "chat")
            actual_task = sanitize_bucket((host_t.get("by_task") or {}).get(t_key))
            for k, expected in req_host_task.items():
                if int(actual_task.get(k) or 0) != int(expected or 0):
                    return False
        req_direct = rule.get("require_direct_client_requests")
        if isinstance(req_direct, dict):
            host_t = tenants.get("host")
            if not isinstance(host_t, dict):
                return False
            for c_key, expected_cnt in req_direct.items():
                actual_cnt = int(self._direct_client_bucket(host_t, str(c_key)).get("requests") or 0)
                if actual_cnt != int(expected_cnt or 0):
                    return False
        return True

    def _reconcile_evidence_rules_unlocked(self) -> bool:
        """Apply targeted, evidence-verified client attribution rules without blanket chat guessing."""
        changed = False
        for rule in self._calibration_rules:
            if not isinstance(rule, dict):
                continue
            dk = str(rule.get("day") or "").strip()
            target_client = str(rule.get("client") or "raccoon").strip()
            task_key = str(rule.get("task_type") or "chat").strip()
            tenant_key = str(rule.get("tenant_id") or "host").strip()
            if not dk or target_client not in CLIENT_LABELS or target_client == "unknown" or tenant_key != "host":
                continue
            day_group = self._days.get(dk)
            if not isinstance(day_group, dict) or not self._rule_matches_day_evidence(day_group, rule):
                continue

            ts_ranges: List[tuple[int, int]] = []
            for rng in (rule.get("ts_ranges") or ()):
                if isinstance(rng, (list, tuple)) and len(rng) == 2:
                    lo_raw, hi_raw = rng
                    ts_ranges.append((int(lo_raw), int(hi_raw)))
            max_ts = int(rule["max_ts"]) if rule.get("max_ts") is not None else None
            min_ts = int(rule["min_ts"]) if rule.get("min_ts") is not None else None
            all_unattributed = bool(rule.get("all_unattributed_host_task") or rule.get("all_host_chat"))

            matched_recent = empty_bucket()
            for rec in self._recent_requests:
                if not isinstance(rec, dict) or str(rec.get("day") or "") != dk:
                    continue
                if (rec.get("tenant_id") or "host") != "host" or rec.get("task_type") != task_key:
                    continue
                rec_ts = int(rec.get("ts") or 0)
                if min_ts is not None and rec_ts < min_ts:
                    continue
                if max_ts is not None and rec_ts > max_ts:
                    continue
                if ts_ranges and not any(lo <= rec_ts <= hi for lo, hi in ts_ranges):
                    continue
                if not (all_unattributed or ts_ranges or min_ts is not None or max_ts is not None):
                    continue
                if str(rec.get("client") or "unknown") == "unknown":
                    rec["client"] = target_client
                    rec["client_inferred"] = True
                    changed = True
                if rec.get("client") == target_client and rec.get("client_inferred"):
                    merge_bucket_into(matched_recent, self._record_bucket_delta(rec))

            local_task = self._local_task_bucket(day_group, task_key)
            unattributed_task = _subtract_bucket(local_task, self._direct_client_bucket(day_group, target_client))
            if all_unattributed:
                desired_inf = unattributed_task
            elif isinstance(rule.get("bucket"), dict):
                desired_inf = _min_bucket(unattributed_task, sanitize_bucket(rule["bucket"]))
            elif rule.get("requests") is not None:
                desired_inf = _scale_bucket_by_requests(unattributed_task, int(rule.get("requests") or 0))
            elif ts_ranges or min_ts is not None or max_ts is not None:
                desired_inf = _min_bucket(unattributed_task, matched_recent)
            else:
                desired_inf = empty_bucket()

            if int(desired_inf.get("requests") or 0) <= 0:
                continue

            host_t = (day_group.get("by_tenant") or {}).get("host")
            if isinstance(host_t, dict):
                host_task = sanitize_bucket((host_t.get("by_task") or {}).get(task_key))
                host_cap = _min_bucket(desired_inf, _subtract_bucket(host_task, self._direct_client_bucket(host_t, target_client)))
                host_cur_inf = sanitize_bucket((host_t.get("inferred_by_client") or {}).get(target_client))
                if _shift_unknown_client_bucket(host_t, target_client, _subtract_bucket(host_cap, host_cur_inf)):
                    changed = True

            day_cur_inf = sanitize_bucket((day_group.get("inferred_by_client") or {}).get(target_client))
            if _shift_unknown_client_bucket(day_group, target_client, _subtract_bucket(desired_inf, day_cur_inf)):
                changed = True

        return changed

    def _save_to_disk_unlocked(self) -> None:
        if self.storage_path is None:
            return
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            if len(self._days) > MAX_STORED_DAYS:
                sorted_keys = sorted(self._days.keys())
                to_archive = sorted_keys[:-MAX_STORED_DAYS]
                for old_k in to_archive:
                    old_group = self._days.pop(old_k, None)
                    if old_group:
                        merge_group_into(self._archived, old_group)
            payload = {
                "version": 1,
                "client_calibration_version": self._client_calibration_version,
                "updated_at": int(time.time()),
                "archived": self._archived,
                "days": self._days,
                "recent_requests": self._recent_requests[-MAX_RECENT_REQUESTS:],
            }
            atomic_write_json(self.storage_path, payload, mode=0o600, dir_mode=0o755)
        except Exception as exc:
            logger.warning("写入本地账本 %s 失败: %s", self.storage_path, exc)

    def record_request(
        self,
        requested_model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        browser_active_model: Optional[str] = None,
        gcloud_fallback_model: Optional[str] = None,
        task_type: str = "chat",
        strategy: str = "smart_single_turn",
        cached_tokens: int = 0,
        delta_prompt_tokens: Optional[int] = None,
        images_generated: int = 0,
        videos_generated: int = 0,
        audio_requests: int = 0,
        slot_key: str = "",
        tab_id: Optional[int] = None,
        context_tokens: Optional[int] = None,
        context_limit: Optional[int] = None,
        duration_ms: int = 0,
        first_response_ms: Optional[int] = None,
        as_of_date: Optional[Union[date, datetime, str]] = None,
        tenant_id: str = "host",
        client: str = "unknown",
        tenant_name: str = "本机直连",
        request_id: str = "",
        session_id: str = "",
        session_title: str = "",
        prompt_preview: str = "",
        reply_preview: str = "",
        client_ip: str = "",
        tool_calls_count: int = 0,
    ) -> Dict[str, Any]:
        """Record one completed task into daily, session, model, and task ledgers."""
        p_tokens = max(0, int(prompt_tokens or 0))
        c_tokens = max(0, int(completion_tokens or 0))
        norm_task = task_type if task_type in TASK_LABELS else "chat"
        img_cnt = max(0, int(images_generated or 0))
        vid_cnt = max(0, int(videos_generated or 0))
        aud_cnt = max(0, int(audio_requests or (1 if norm_task == "audio" else 0)))
        cmp_cnt = 1 if norm_task == "compaction" else 0

        if strategy == "smart_incremental_delta" and cached_tokens > 0:
            eff_cached = min(p_tokens, max(0, int(cached_tokens)))
            if delta_prompt_tokens is not None:
                eff_delta = max(0, int(delta_prompt_tokens))
                if eff_cached + eff_delta != p_tokens:
                    eff_delta = max(0, p_tokens - eff_cached)
            else:
                eff_delta = max(0, p_tokens - eff_cached)
        else:
            eff_cached = 0
            eff_delta = p_tokens

        canonical_model = resolve_canonical_billing_model(
            requested_model=requested_model,
            browser_active_model=browser_active_model,
            gcloud_fallback_model=gcloud_fallback_model,
        )
        rate = get_model_pricing(
            canonical_model=canonical_model,
            prompt_tokens=p_tokens,
            overrides=self.price_overrides,
        )

        media_usd = (img_cnt * self.image_unit_usd) + (vid_cnt * self.video_unit_usd)
        uncached_usd = (
            (p_tokens / 1_000_000.0) * rate.input_per_1m
            + (c_tokens / 1_000_000.0) * rate.output_per_1m
            + media_usd
        )
        cached_usd = (
            (eff_cached / 1_000_000.0) * rate.cached_input_per_1m
            + (eff_delta / 1_000_000.0) * rate.input_per_1m
            + (c_tokens / 1_000_000.0) * rate.output_per_1m
            + media_usd
        )
        saved_usd = max(0.0, uncached_usd - cached_usd)

        ctx_limit = int(context_limit or rate.context_window or DEFAULT_CONTEXT_WINDOW)
        ctx_tokens = int(context_tokens if context_tokens is not None else (p_tokens + c_tokens))
        util_pct = round(min(100.0, (ctx_tokens / max(ctx_limit, 1)) * 100.0), 2)
        day_key = self._day_key(as_of_date)
        now_ts = int(time.time())
        eff_tid = (tenant_id or "host").strip() or "host"
        eff_tname = (tenant_name or "本机直连").strip() or "本机直连"

        entry_delta: Dict[str, Any] = {
            "requests": 1,
            "prompt_tokens": p_tokens,
            "cached_tokens": eff_cached,
            "delta_prompt_tokens": eff_delta,
            "completion_tokens": c_tokens,
            "total_tokens": p_tokens + c_tokens,
            "images_generated": img_cnt,
            "videos_generated": vid_cnt,
            "audio_requests": aud_cnt,
            "compactions": cmp_cnt,
            "equivalent_cost_usd": round(uncached_usd, 8),
            "cached_equivalent_cost_usd": round(cached_usd, 8),
        }
        client = client if client in CLIENT_LABELS else "unknown"
        single_tenant_group = {
            "by_client": {client: dict(entry_delta)},
            "tenant_name": eff_tname,
            "errors": 0,
            "summary": dict(entry_delta),
            "by_model": {canonical_model: dict(entry_delta)},
            "by_task": {norm_task: dict(entry_delta)},
        }
        single_group = {
            "by_client": {client: dict(entry_delta)},
            "summary": entry_delta,
            "by_model": {canonical_model: dict(entry_delta)},
            "by_task": {norm_task: dict(entry_delta)},
            "by_tenant": {eff_tid: single_tenant_group},
        }

        record = {
            "request_id": (request_id or "").strip(),
            "ts": now_ts,
            "day": day_key,
            "status": "ok",
            "client": client,
            "status_code": 200,
            "slot_key": slot_key,
            "tab_id": tab_id,
            "tenant_id": eff_tid,
            "tenant_name": eff_tname,
            "client_ip": (client_ip or "").strip(),
            "session_id": (session_id or "").strip()[:100],
            "session_title": (session_title or "").strip()[:120],
            "prompt_preview": (prompt_preview or "").strip()[:160],
            "reply_preview": (reply_preview or "").strip()[:180],
            "tool_calls_count": max(0, int(tool_calls_count or 0)),
            "task_type": norm_task,
            "task_label": TASK_LABELS.get(norm_task, norm_task),
            "requested_model": requested_model,
            "model": canonical_model,
            "display_name": rate.display_name,
            "strategy": strategy,
            "prompt_tokens": p_tokens,
            "cached_tokens": eff_cached,
            "delta_prompt_tokens": eff_delta,
            "completion_tokens": c_tokens,
            "total_tokens": p_tokens + c_tokens,
            "images_generated": img_cnt,
            "videos_generated": vid_cnt,
            "audio_requests": aud_cnt,
            "compactions": cmp_cnt,
            "context_tokens": ctx_tokens,
            "context_limit": ctx_limit,
            "context_utilization_pct": util_pct,
            "equivalent_cost_usd": round(uncached_usd, 6),
            "cached_equivalent_cost_usd": round(cached_usd, 6),
            "saved_cost_usd": round(saved_usd, 6),
            "equivalent_cost_cny": round(uncached_usd * self.usd_to_cny_rate, 4),
            "cached_equivalent_cost_cny": round(cached_usd * self.usd_to_cny_rate, 4),
            "saved_cost_cny": round(saved_usd * self.usd_to_cny_rate, 4),
            "input_rate_per_1m": rate.input_per_1m,
            "cached_input_rate_per_1m": rate.cached_input_per_1m,
            "output_rate_per_1m": rate.output_per_1m,
            "duration_ms": max(0, int(duration_ms or 0)),
            "first_response_ms": (
                int(first_response_ms) if first_response_ms is not None and int(first_response_ms) > 0 else None
            ),
        }

        with self._lock:
            day_group = self._days.setdefault(day_key, empty_group())
            merge_group_into(day_group, single_group)

            sess_day_group = self._session_days.setdefault(day_key, empty_group())
            merge_group_into(sess_day_group, single_group)

            self._recent_requests.append(record)
            if len(self._recent_requests) > MAX_RECENT_REQUESTS:
                self._recent_requests = self._recent_requests[-MAX_RECENT_REQUESTS:]
            self._save_to_disk_unlocked()

        return record

    def _enrich_group(self, group: Dict[str, Any]) -> Dict[str, Any]:
        by_model_out: Dict[str, Dict[str, Any]] = {}
        sorted_models = sorted(
            (group.get("by_model") or {}).items(),
            key=lambda kv: (
                float(kv[1].get("cached_equivalent_cost_usd") or 0.0),
                float(kv[1].get("equivalent_cost_usd") or 0.0),
                int(kv[1].get("total_tokens") or 0),
            ),
            reverse=True,
        )
        for m_key, m_bucket in sorted_models:
            m_rate = get_model_pricing(m_key, prompt_tokens=0, overrides=self.price_overrides)
            enriched = enrich_bucket(m_bucket, self.usd_to_cny_rate)
            enriched["display_name"] = m_rate.display_name
            enriched["input_rate_per_1m"] = m_rate.input_per_1m
            enriched["cached_input_rate_per_1m"] = m_rate.cached_input_per_1m
            enriched["output_rate_per_1m"] = m_rate.output_per_1m
            enriched["rate_note"] = m_rate.rate_note
            by_model_out[m_key] = enriched

        by_task_out: Dict[str, Dict[str, Any]] = {}
        raw_tasks = group.get("by_task") or {}
        for t_key in TASK_LABELS:
            if t_key in raw_tasks:
                enriched_t = enrich_bucket(raw_tasks[t_key], self.usd_to_cny_rate)
                enriched_t["label"] = TASK_LABELS[t_key]
                by_task_out[t_key] = enriched_t
        for t_key, t_bucket in raw_tasks.items():
            if t_key not in by_task_out:
                enriched_t = enrich_bucket(t_bucket, self.usd_to_cny_rate)
                enriched_t["label"] = TASK_LABELS.get(t_key, t_key)
                by_task_out[t_key] = enriched_t

        by_tenant_out: Dict[str, Dict[str, Any]] = {}
        sorted_tenants = sorted(
            (group.get("by_tenant") or {}).items(),
            key=lambda kv: (
                float((kv[1].get("summary") or {}).get("cached_equivalent_cost_usd") or 0.0),
                int((kv[1].get("summary") or {}).get("requests") or 0),
                int(kv[1].get("errors") or 0),
            ),
            reverse=True,
        )
        for tid, t_raw in sorted_tenants:
            tm_out: Dict[str, Dict[str, Any]] = {}
            for m_key, m_bucket in (t_raw.get("by_model") or {}).items():
                m_rate = get_model_pricing(m_key, prompt_tokens=0, overrides=self.price_overrides)
                en_m = enrich_bucket(m_bucket, self.usd_to_cny_rate)
                en_m["display_name"] = m_rate.display_name
                en_m["input_rate_per_1m"] = m_rate.input_per_1m
                en_m["cached_input_rate_per_1m"] = m_rate.cached_input_per_1m
                en_m["output_rate_per_1m"] = m_rate.output_per_1m
                en_m["rate_note"] = m_rate.rate_note
                tm_out[m_key] = en_m
            tt_out: Dict[str, Dict[str, Any]] = {}
            for t_key, t_bucket in (t_raw.get("by_task") or {}).items():
                en_t = enrich_bucket(t_bucket, self.usd_to_cny_rate)
                en_t["label"] = TASK_LABELS.get(t_key, t_key)
                tt_out[t_key] = en_t
            t_sum = enrich_bucket(t_raw.get("summary") or empty_bucket(), self.usd_to_cny_rate)
            t_sum["errors"] = int(t_raw.get("errors") or 0)
            t_inf_map = t_raw.get("inferred_by_client") or {}
            t_by_client_out: Dict[str, Dict[str, Any]] = {}
            for key, bucket in (t_raw.get("by_client") or {}).items():
                if key not in CLIENT_LABELS:
                    continue
                c_enriched = enrich_bucket(bucket, self.usd_to_cny_rate)
                inf_req = min(
                    c_enriched["requests"],
                    int((t_inf_map.get(key) or {}).get("requests") or 0) if isinstance(t_inf_map.get(key), dict) else 0,
                )
                c_enriched["label"] = CLIENT_LABELS[key]
                c_enriched["inferred_requests"] = inf_req
                c_enriched["direct_requests"] = max(0, c_enriched["requests"] - inf_req)
                t_by_client_out[key] = c_enriched
            by_tenant_out[tid] = {
                "tenant_id": tid,
                "tenant_name": str(t_raw.get("tenant_name") or ("本机直连" if tid == "host" else tid)),
                "errors": int(t_raw.get("errors") or 0),
                "summary": t_sum,
                "by_model": tm_out,
                "by_task": tt_out,
                "by_client": t_by_client_out,
            }

        g_inf_map = group.get("inferred_by_client") or {}
        by_client_out: Dict[str, Dict[str, Any]] = {}
        for key, bucket in (group.get("by_client") or {}).items():
            if key not in CLIENT_LABELS:
                continue
            c_enriched = enrich_bucket(bucket, self.usd_to_cny_rate)
            inf_req = min(
                c_enriched["requests"],
                int((g_inf_map.get(key) or {}).get("requests") or 0) if isinstance(g_inf_map.get(key), dict) else 0,
            )
            c_enriched["label"] = CLIENT_LABELS[key]
            c_enriched["inferred_requests"] = inf_req
            c_enriched["direct_requests"] = max(0, c_enriched["requests"] - inf_req)
            by_client_out[key] = c_enriched

        return {
            "summary": enrich_bucket(group.get("summary") or empty_bucket(), self.usd_to_cny_rate),
            "by_model": by_model_out,
            "by_task": by_task_out,
            "by_client": by_client_out,
            "by_tenant": by_tenant_out,
        }

    def record_failed_request(
        self,
        *,
        client: str = "unknown",
        requested_model: str = "",
        task_type: str = "chat",
        tenant_id: str = "host",
        tenant_name: str = "本机直连",
        client_ip: str = "",
        session_id: str = "",
        prompt_preview: str = "",
        status: str = "error",
        status_code: int = 500,
        error_code: str = "",
        error_message: str = "",
        slot_key: str = "",
        tab_id: Optional[int] = None,
        duration_ms: int = 0,
        as_of_date: Optional[Union[date, datetime, str]] = None,
        request_id: str = "",
    ) -> Dict[str, Any]:
        """Record a blocked, rate-limited, or failed request into the task audit log without billing tokens."""
        norm_task = task_type if task_type in TASK_LABELS else "chat"
        day_key = self._day_key(as_of_date)
        now_ts = int(time.time())
        eff_tid = (tenant_id or "host").strip() or "host"
        eff_tname = (tenant_name or "本机直连").strip() or "本机直连"
        canonical_model = resolve_canonical_billing_model(requested_model=requested_model)
        rate = get_model_pricing(canonical_model=canonical_model, prompt_tokens=0, overrides=self.price_overrides)
        record = {
            "request_id": (request_id or "").strip(),
            "ts": now_ts,
            "day": day_key,
            "status": status or "error",
            "client": client if client in CLIENT_LABELS else "unknown",
            "status_code": int(status_code or 500),
            "error_code": (error_code or "").strip(),
            "error_message": (error_message or "").strip()[:220],
            "slot_key": slot_key,
            "tab_id": tab_id,
            "tenant_id": eff_tid,
            "tenant_name": eff_tname,
            "client_ip": (client_ip or "").strip(),
            "session_id": (session_id or "").strip()[:100],
            "session_title": "",
            "prompt_preview": (prompt_preview or "").strip()[:160],
            "reply_preview": (error_message or "").strip()[:180],
            "tool_calls_count": 0,
            "task_type": norm_task,
            "task_label": TASK_LABELS.get(norm_task, norm_task),
            "requested_model": requested_model,
            "model": canonical_model,
            "display_name": rate.display_name,
            "strategy": "rejected" if int(status_code or 500) in {401, 403, 429} else "failed",
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "delta_prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "images_generated": 0,
            "videos_generated": 0,
            "audio_requests": 0,
            "compactions": 0,
            "context_tokens": 0,
            "context_limit": rate.context_window,
            "context_utilization_pct": 0.0,
            "equivalent_cost_usd": 0.0,
            "cached_equivalent_cost_usd": 0.0,
            "saved_cost_usd": 0.0,
            "equivalent_cost_cny": 0.0,
            "cached_equivalent_cost_cny": 0.0,
            "saved_cost_cny": 0.0,
            "duration_ms": max(0, int(duration_ms or 0)),
        }
        with self._lock:
            day_group = self._days.setdefault(day_key, empty_group())
            t_dst = day_group.setdefault("by_tenant", {}).setdefault(eff_tid, empty_tenant_group(eff_tname))
            t_dst["tenant_name"] = eff_tname
            t_dst["errors"] = int(t_dst.get("errors") or 0) + 1
            sess_day_group = self._session_days.setdefault(day_key, empty_group())
            st_dst = sess_day_group.setdefault("by_tenant", {}).setdefault(eff_tid, empty_tenant_group(eff_tname))
            st_dst["tenant_name"] = eff_tname
            st_dst["errors"] = int(st_dst.get("errors") or 0) + 1
            self._recent_requests.append(record)
            if len(self._recent_requests) > MAX_RECENT_REQUESTS:
                self._recent_requests = self._recent_requests[-MAX_RECENT_REQUESTS:]
            self._save_to_disk_unlocked()
        return record

    def snapshot(
        self,
        active_model_hint: Optional[str] = None,
        default_model: Optional[str] = None,
        as_of_date: Optional[Union[date, datetime, str]] = None,
        include_catalog: bool = False,
    ) -> Dict[str, Any]:
        """Build a consistent snapshot across all time windows, models, tasks, and daily series."""
        day_key = self._day_key(as_of_date)
        try:
            anchor_date = date.fromisoformat(day_key)
        except ValueError:
            anchor_date = datetime.now().date()
        yesterday_key = (anchor_date - timedelta(days=1)).isoformat()
        start_7d_key = (anchor_date - timedelta(days=6)).isoformat()
        start_30d_key = (anchor_date - timedelta(days=29)).isoformat()

        canonical_active = resolve_canonical_billing_model(
            default_model if not active_model_hint else None,
            active_model_hint,
        )
        active_rate = get_model_pricing(
            canonical_active, prompt_tokens=0, overrides=self.price_overrides
        )

        with self._lock:
            total_group = empty_group()
            merge_group_into(total_group, self._archived)
            for dg in self._days.values():
                merge_group_into(total_group, dg)

            today_group = self._days.get(day_key) or empty_group()
            yesterday_group = self._days.get(yesterday_key) or empty_group()

            last_7d_group = empty_group()
            last_30d_group = empty_group()
            for dk, dg in self._days.items():
                if start_7d_key <= dk <= day_key:
                    merge_group_into(last_7d_group, dg)
                if start_30d_key <= dk <= day_key:
                    merge_group_into(last_30d_group, dg)

            session_group = empty_group()
            for sg in self._session_days.values():
                merge_group_into(session_group, sg)

            all_enriched = self._enrich_group(total_group)
            today_enriched = self._enrich_group(today_group)
            yesterday_enriched = self._enrich_group(yesterday_group)
            last_7d_enriched = self._enrich_group(last_7d_group)
            last_30d_enriched = self._enrich_group(last_30d_group)
            session_enriched = self._enrich_group(session_group)

            by_day_recent: Dict[str, Dict[str, Any]] = {}
            daily_details: Dict[str, Dict[str, Any]] = {}
            sorted_days_desc = sorted(self._days.keys(), reverse=True)
            for dk in sorted_days_desc[:14]:
                by_day_recent[dk] = enrich_bucket(self._days[dk]["summary"], self.usd_to_cny_rate)
            for dk in sorted_days_desc:
                daily_details[dk] = self._enrich_group(self._days[dk])

            result: Dict[str, Any] = {
                "token_count_source": "local_estimate_not_google_billing",
                "today_date": day_key,
                "yesterday_date": yesterday_key,
                "timezone": self.timezone_name,
                "started_at": self._started_at,
                "usd_to_cny_rate": self.usd_to_cny_rate,
                "media_unit_rates_usd": {
                    "image": self.image_unit_usd,
                    "video": self.video_unit_usd,
                },
                "active_pricing": active_rate.to_dict(),
                "all_time": all_enriched["summary"],
                "today": today_enriched["summary"],
                "yesterday": yesterday_enriched["summary"],
                "last_7d": last_7d_enriched["summary"],
                "last_30d": last_30d_enriched["summary"],
                "current_session": session_enriched["summary"],
                "by_model": all_enriched["by_model"],
                "by_task": all_enriched["by_task"],
                "by_client": all_enriched["by_client"],
                "by_tenant": all_enriched["by_tenant"],
                "client_calibration": {
                    "version": self._client_calibration_version,
                    "inferred_by_client": {
                        k: int(v.get("inferred_requests") or 0)
                        for k, v in all_enriched["by_client"].items()
                        if int(v.get("inferred_requests") or 0) > 0
                    },
                },
                "periods": {
                    "all": all_enriched,
                    "today": today_enriched,
                    "yesterday": yesterday_enriched,
                    "7d": last_7d_enriched,
                    "30d": last_30d_enriched,
                    "session": session_enriched,
                },
                "daily": daily_details,
                "recent_days": by_day_recent,
                "recent_requests": list(reversed(self._recent_requests[-MAX_RECENT_REQUESTS:])),
            }
            if include_catalog:
                result["pricing_catalog"] = list_pricing_catalog(overrides=self.price_overrides)
            return result
