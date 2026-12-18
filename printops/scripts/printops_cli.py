#!/usr/bin/env python3
# PrintOps skill CLI — 基于上游 11122313211/PrintOps v1.6.0+ 模块化内核，零第三方依赖。
# 基线指纹与同步说明见同目录 SOURCE_INFO.txt。
"""PrintOps CLI：印刷订单智能体的确定性内核。

把 PrintOps 的规则感知（nlu + perception_candidates）、订单契约（order_model +
order_contract）、8 个白名单工具（tools.registry）、量价与工艺模拟器（pricing.simulator）、
品类知识库（domain.knowledge）以及本地深度 PDF 解析器（pdf_scanner）封装成命令行接口，
供 skill 编排：模型负责对话与呈现，字段抽取、校验、方案、估价、试算、预检与交接单全部
走本地确定性规则计算。全部计算在本机完成，无网络请求、无第三方依赖（Python 3.9+）。

状态文件（--file，默认 ./printops-order.json）结构（schemaVersion=2，向后兼容 v1）：
    {"schemaVersion": 2, "orderId": "...", "revision": 1,
     "knowledgeVersion": "...", "order": {...订单字段...},
     "meta": {"lowConfidence": {...}, "selectedPlan": {...}, "processOptions": [...],
              "fieldMeta": {...}, "fieldTombstones": [...], "uploadedFile": ...,
              "preflightResult": ..., "handoff": ..., "confirmation": {...}}}

路径边界：
- 所有路径先在原始输入上拒绝 ``..``，再经 Path.resolve() 规范化；
- 写操作（订单状态、交接单输出）只允许落在当前工作目录子树内，
  订单状态绝不写回 skill 目录。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from pdf_scanner import inspect_pdf_file
from printops.domain.knowledge import (
    KNOWLEDGE_VERSION,
    PRICE_MODEL_VERSION,
    PRODUCT_CATALOG,
    knowledge_review_status,
    known_product_spec_keys,
    paper_spec_key,
    profile_for,
)
from printops.domain.nlu import perceive
from printops.domain.order_contract import (
    canonical_order,
    handoff_document,
    production_fingerprint,
    review_contract,
)
from printops.domain.order_model import (
    DIMENSION_DEFAULTS,
    DIMENSION_LABELS,
    DIMENSION_SPEC_ALIASES,
    LABELS,
    ORDER_DEFAULTS,
    normalize_order_dimensions,
    normalize_order_quantity,
    size_dimension_key,
)
from printops.domain.perception_candidates import candidate_evidence, field_candidates
from printops.domain.units import normalize_dimension
from printops.domain.vocab import normalize_print_term
from printops.pricing.simulator import simulate_what_if
from printops.supplier.adapters import PLATFORMS
from printops.tools.registry import (
    estimate_price,
    explain_print_term,
    match_supplier_capability,
    preflight_file,
    prepare_handoff,
    recommend_processes,
    request_supplier_quote,
    validate_order,
)

STATE_VERSION = 2
CONFIRM_THRESHOLD = 0.75  # PrintOps 规则：低于该置信度的字段必须人工确认
MAX_FIELD_TOMBSTONES = 32
SKIP_PATCH_KEYS = ("items", "productTypes")
PLAN_IDS = ("economy", "balanced", "premium")
TOP_LEVEL_EDITABLE = tuple(
    k for k in ORDER_DEFAULTS if k not in ("items", "productTypes", "productSpecs", "dimensions")
)
QUANTITY_UNIT_IN_TEXT = (
    r"[0-9]\s*(?:万|千|百)?\s*"
    r"(?:平方米|平米|㎡|份|本|册|张|个|件|盒|套|包|箱|杯|块|枚)"
)

EXPORT_DOCUMENT_STATUS_LABELS = {
    "blocked": "需求整理中，禁止作为生产交接单导出",
    "stale": "已失效，请重新生成",
    "draft": "未确认草稿",
    "unconfirmed": "未确认草稿",
    "confirmed": "已本地确认",
}
EXPORT_FIELD_STATUS_LABELS = {
    "missing": "待补充",
    "pending_confirmation": "候选待核对",
    "confirmed": "已核对",
    "filled": "已填写",
}
EXPORT_FILE_STATUS_LABELS = {
    "pending_delivery": "文件待交付",
    "stale": "检查已过期",
    "checked": "已完成基础检查",
    "needs_review": "需核对",
}
EXPORT_CHECK_STATUS_LABELS = {
    "ok": "通过",
    "warn": "需关注",
    "error": "未通过",
    "info": "信息",
    "unknown": "未确认",
}
CSV_ISSUE_LABELS = {
    "id": "事项标识",
    "kind": "事项类型",
    "field": "关联字段",
    "fieldId": "字段标识",
    "fieldPath": "字段路径",
    "label": "事项名称",
    "itemId": "产品标识",
    "itemIndex": "产品索引（从0开始）",
    "blocking": "是否阻断",
    "section": "处理阶段",
    "message": "事项说明",
    "action": "处理动作",
}
_CSV_FORMULA_RE = re.compile(r"^[\s\ufeff]*[=+@-]|^[\t\r\n]")


def emit(payload: dict[str, Any], exit_code: int = 0) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    sys.exit(exit_code)


def fail(message: str) -> None:
    emit({"ok": False, "error": message}, 1)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_path(path: str, for_write: bool = False) -> Path:
    """校验并规范化调用方提供的文件路径。

    先在原始输入上显式拒绝任何 ``..``，再经 Path.resolve() 折叠成绝对路径；
    写操作额外限制在当前工作目录子树内，防止订单状态或交接单被写到
    工作目录之外（skill 目录保持只读）。
    """
    raw = str(path).strip()
    if not raw:
        fail("路径不能为空。")
    if ".." in Path(raw).parts:
        fail(f"路径不允许包含 ..：{path}")
    resolved = Path(raw).expanduser().resolve()
    if for_write:
        cwd = Path.cwd().resolve()
        try:
            inside = resolved.is_relative_to(cwd)
        except (ValueError, OSError):
            inside = False
        if not inside:
            fail(f"写入路径必须位于当前工作目录内（{cwd}）：{path}")
    return resolved


def new_state() -> dict[str, Any]:
    return {
        "schemaVersion": STATE_VERSION,
        "orderId": f"order-{uuid.uuid4().hex[:12]}",
        "revision": 0,
        "knowledgeVersion": KNOWLEDGE_VERSION,
        "order": deepcopy(ORDER_DEFAULTS),
        "meta": {
            "lowConfidence": {},
            "selectedPlan": None,
            "processOptions": [],
            "fieldMeta": {},
            "fieldTombstones": [],
            "uploadedFile": None,
            "preflightResult": None,
            "handoff": None,
            "confirmation": {"status": "not_ready"},
        },
    }


def _upgrade_state_inplace(state: dict[str, Any], path: str) -> dict[str, Any]:
    state.setdefault("orderId", f"order-{Path(path).stem or uuid.uuid4().hex[:8]}")
    if not isinstance(state.get("revision"), int) or isinstance(state.get("revision"), bool):
        state["revision"] = 0
    order = state["order"]
    for key, default_val in ORDER_DEFAULTS.items():
        if key not in order:
            order[key] = deepcopy(default_val)
    if not isinstance(order.get("dimensions"), dict):
        order["dimensions"] = deepcopy(DIMENSION_DEFAULTS)
    else:
        for dk, dv in DIMENSION_DEFAULTS.items():
            order["dimensions"].setdefault(dk, dv)
    if not isinstance(order.get("productSpecs"), dict):
        order["productSpecs"] = {}

    meta = state.setdefault("meta", {})
    meta.setdefault("lowConfidence", {})
    meta.setdefault("selectedPlan", None)
    meta.setdefault("processOptions", [])
    meta.setdefault("fieldMeta", {})
    if not isinstance(meta.get("fieldTombstones"), list):
        meta["fieldTombstones"] = []
    meta.setdefault("uploadedFile", None)
    meta.setdefault("preflightResult", None)
    meta.setdefault("handoff", None)
    if not isinstance(meta.get("confirmation"), dict):
        meta["confirmation"] = {"status": "not_ready"}
    return state


def load_state(path: str) -> dict[str, Any] | None:
    state_file = safe_path(path)
    if not state_file.is_file():
        return None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"订单文件损坏或不可读（{state_file}）：{exc}。可重命名留档后用 ingest 重新建单。")
    if not isinstance(state, dict) or not isinstance(state.get("order"), dict):
        fail(f"订单文件格式异常（{state_file}），缺少 order 对象。")
    return _upgrade_state_inplace(state, path)


def save_state(path: str, state: dict[str, Any]) -> None:
    state["schemaVersion"] = STATE_VERSION
    state["knowledgeVersion"] = KNOWLEDGE_VERSION
    state_file = safe_path(path, for_write=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def _to_contract_state(state: dict[str, Any], *, platform_override: str | None = None) -> dict[str, Any]:
    meta = state.get("meta") or {}
    order = deepcopy(state["order"])
    if platform_override:
        order["platform"] = platform_override
    selected_plan = meta.get("selectedPlan")
    selected_id = selected_plan.get("id") if isinstance(selected_plan, dict) else None
    process_options = meta.get("processOptions") or (
        [selected_plan] if isinstance(selected_plan, dict) else []
    )
    confirmation = meta.get("confirmation") if isinstance(meta.get("confirmation"), dict) else {"status": "not_ready"}
    handoff = meta.get("handoff") if isinstance(meta.get("handoff"), dict) else None
    order_generated = bool(handoff and handoff.get("status") in {"ready", "stale"})
    order_status = (
        "confirmed"
        if confirmation.get("status") == "confirmed"
        else "ready_for_review"
        if order_generated
        else "collecting"
        if any(order.get(k) for k in ("productType", "quantity"))
        else "draft"
    )
    uploaded = meta.get("uploadedFile")
    return {
        "order": order,
        "fieldMeta": meta.get("fieldMeta") or {},
        "revision": int(state.get("revision") or 0),
        "selectedOption": selected_id,
        "processOptions": process_options,
        "uploadedFile": uploaded,
        "uploadedFiles": [{"itemId": None, "itemIndex": None, "fileName": uploaded}] if uploaded else [],
        "preflightResults": meta.get("preflightResult"),
        "orderGenerated": order_generated,
        "handoff": handoff,
        "confirmation": confirmation,
        "orderStatus": order_status,
    }


def _current_fingerprint(state: dict[str, Any]) -> str:
    return production_fingerprint(_to_contract_state(state))


def _record_tombstone(meta: dict[str, Any], field: str, prior_value: Any = "", action: str = "clear") -> None:
    key = str(field or "").strip()[:256]
    if not key:
        return
    tombstones = [
        item
        for item in (meta.get("fieldTombstones") or [])
        if isinstance(item, dict) and item.get("field") != key
    ]
    entry: dict[str, Any] = {
        "field": key,
        "action": action if action in {"clear", "reject", "negated"} else "clear",
        "updatedAt": _now(),
    }
    if isinstance(prior_value, (str, int, float)) and not isinstance(prior_value, bool):
        text = str(prior_value).strip()
        if text:
            entry["value"] = text[:256]
    tombstones.append(entry)
    meta["fieldTombstones"] = tombstones[-MAX_FIELD_TOMBSTONES:]


def _clear_tombstone(meta: dict[str, Any], field: str) -> None:
    tombstones = meta.get("fieldTombstones")
    if not isinstance(tombstones, list) or not tombstones:
        return
    meta["fieldTombstones"] = [
        item for item in tombstones if not (isinstance(item, dict) and item.get("field") == field)
    ]


def _has_tombstone(meta: dict[str, Any], field: str) -> bool:
    return any(
        isinstance(item, dict) and item.get("field") == field
        for item in (meta.get("fieldTombstones") or [])
    )


def record_field(
    meta: dict[str, Any],
    path: str,
    value: Any,
    source: str,
    confidence: float,
    *,
    evidence: dict[str, Any] | None = None,
) -> None:
    """登记字段溯源（对齐 order_contract.fieldMeta 契约）。"""
    level = round(float(confidence), 2)
    status = "confirmed" if source == "user" else ("pending_confirmation" if level < CONFIRM_THRESHOLD else "inferred")
    entry: dict[str, Any] = {
        "value": value,
        "source": source,
        "status": status,
        "confidence": level,
        "updatedAt": _now(),
    }
    if evidence:
        entry["evidence"] = evidence
    meta.setdefault("fieldMeta", {})[path] = entry
    _clear_tombstone(meta, path)


def _invalidate_after_mutation(
    state: dict[str, Any],
    before_fp: str,
    *,
    reason: str,
    clear_plan: bool = True,
    mark_preflight_stale: bool = True,
) -> bool:
    """在订单字段或方案变动后递增 revision 并令过期交接单/确认/预检失效。"""
    after_fp = _current_fingerprint(state)
    if after_fp == before_fp:
        return False
    state["revision"] = int(state.get("revision") or 0) + 1
    meta = state["meta"]
    if clear_plan:
        meta["selectedPlan"] = None
        meta["processOptions"] = []
    if mark_preflight_stale and isinstance(meta.get("preflightResult"), dict):
        meta["preflightResult"]["stale"] = True
        meta["preflightResult"]["status"] = "stale"
        meta["preflightResult"]["staleReason"] = reason
    handoff = meta.get("handoff")
    conf = meta.get("confirmation") or {}
    if handoff or conf.get("status") in {"confirmed", "pending", "stale"}:
        if isinstance(handoff, dict):
            handoff["status"] = "stale"
        meta["confirmation"] = {"status": "stale", "staleReason": reason}
    return True


def _is_handoff_stale(state: dict[str, Any]) -> bool:
    meta = state.get("meta") or {}
    conf = meta.get("confirmation") or {}
    handoff = meta.get("handoff") or {}
    if conf.get("status") == "stale":
        return True
    if handoff.get("orderFingerprint") and handoff["orderFingerprint"] != _current_fingerprint(state):
        return True
    return False


def compact_order(order: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in order.items():
        if key == "dimensions":
            dims = {dk: dv for dk, dv in value.items() if dv}
            if dims:
                out[key] = dims
        elif key == "productSpecs":
            if value:
                out[key] = value
        elif value not in ("", None, [], {}):
            out[key] = value
    return out


def slim_validation(validation: dict[str, Any]) -> dict[str, Any]:
    profile = validation.get("productProfile") or {}
    parameters = [
        {
            "key": item.get("key"),
            "label": item.get("label"),
            "value": item.get("value", ""),
            "filled": item.get("filled", False),
            "required": item.get("required", False),
            "question": item.get("question", ""),
        }
        for item in profile.get("parameters", [])
        if item.get("key")
    ]
    return {
        "ok": validation.get("ok"),
        "missing": validation.get("missing", []),
        "productMissing": validation.get("productMissing", []),
        "warnings": validation.get("warnings", []),
        "suggestions": validation.get("suggestions", []),
        "risks": validation.get("risks", []),
        "readiness": validation.get("readiness"),
        "productReadiness": profile.get("readiness"),
        "minQuantity": profile.get("minQuantity"),
        "parameters": parameters,
        "multiProduct": validation.get("multiProduct"),
        "knowledgeVersion": validation.get("knowledgeVersion"),
    }


def text_has_quantity_unit(text: str, value: Any) -> bool:
    """检查用户原话中该数量数字后面是否紧跟单位（区分显式单位与品类默认单位）。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    num = str(int(value)) if isinstance(value, (int, float)) and float(value).is_integer() else str(value)
    for match in re.finditer(re.escape(num), normalized):
        tail = normalized[match.end() : match.end() + 3]
        if re.match(r"\s*(?:万|千|百)?\s*(?:平方米|平米|㎡|份|本|册|张|个|件|盒|套|包|箱|杯|块|枚)", tail):
            return True
    return False


def _sync_paper_mirror_value(
    order: dict[str, Any],
    meta: dict[str, Any],
    *,
    source_path: str,
    value: Any,
    source: str,
    confidence: float,
    changed: list[str],
    evidence: dict[str, Any] | None = None,
) -> None:
    """同步 paper 与品类材质镜像字段（paper_spec_key），避免价卡与核对清单分裂。"""
    linked = paper_spec_key(order.get("productType"))
    if not linked:
        return
    spec_path = f"productSpecs.{linked}"
    if source_path == "paper":
        specs = order.setdefault("productSpecs", {})
        if specs.get(linked) != value:
            specs[linked] = value
            if spec_path not in changed:
                changed.append(spec_path)
        record_field(meta, spec_path, value, source, confidence, evidence=evidence)
        meta.get("lowConfidence", {}).pop(spec_path, None)
        meta.get("lowConfidence", {}).pop(linked, None)
    elif source_path == spec_path:
        if order.get("paper") != value:
            order["paper"] = value
            if "paper" not in changed:
                changed.append("paper")
        record_field(meta, "paper", value, source, confidence, evidence=evidence)
        meta.get("lowConfidence", {}).pop("paper", None)


def merge_patch(
    order: dict[str, Any],
    meta: dict[str, Any],
    patch: dict[str, Any],
    confidence: dict[str, float],
    *,
    unit_explicit: bool | None = None,
    evidence_map: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """把 perceive 输出合并进订单；返回发生变化的字段路径列表。"""
    changed: list[str] = []
    low = meta.setdefault("lowConfidence", {})
    ev = evidence_map or {}
    pre_product = order.get("productType")
    pre_unit = order.get("quantityUnit")
    pre_value = order.get("quantityValue")

    for key, value in patch.items():
        if value in (None, "", [], {}):
            continue
        if key == "productSpecs" and isinstance(value, dict):
            specs = order.setdefault("productSpecs", {})
            for sk, sv in value.items():
                if sv in (None, "", [], {}):
                    continue
                spec_path = f"productSpecs.{sk}"
                level = confidence.get(spec_path, confidence.get(sk, 0.85))
                if _has_tombstone(meta, spec_path) and level < CONFIRM_THRESHOLD:
                    continue
                if specs.get(sk) != sv:
                    specs[sk] = sv
                    changed.append(spec_path)
                    record_field(meta, spec_path, sv, "rule", level, evidence=ev.get(spec_path))
                if level >= CONFIRM_THRESHOLD:
                    low.pop(spec_path, None)
                    low.pop(sk, None)
                elif changed and changed[-1] == spec_path:
                    low[spec_path] = {"value": sv, "confidence": level}
            continue
        if key == "dimensions" and isinstance(value, dict):
            dims = order.setdefault("dimensions", deepcopy(DIMENSION_DEFAULTS))
            for dk, dv in value.items():
                if not (dv and dk in dims):
                    continue
                dim_path = f"dimensions.{dk}"
                level = confidence.get(dim_path, 0.9)
                if _has_tombstone(meta, dim_path) and level < CONFIRM_THRESHOLD:
                    continue
                if dims.get(dk) != dv:
                    dims[dk] = dv
                    changed.append(dim_path)
                    record_field(meta, dim_path, dv, "rule", level, evidence=ev.get(dim_path))
                    if dk == "finishedSize":
                        order["size"] = dv
            continue
        if key not in ORDER_DEFAULTS:
            continue
        level = confidence.get(key, 0.85)
        if _has_tombstone(meta, key) and level < CONFIRM_THRESHOLD:
            continue
        if order.get(key) != value:
            order[key] = value
            changed.append(key)
        if changed and changed[-1] == key:
            record_field(meta, key, value, "rule", level, evidence=ev.get(key))
        if level >= CONFIRM_THRESHOLD:
            low.pop(key, None)
        elif changed and changed[-1] == key:
            low[key] = {"value": value, "confidence": level}

    normalize_order_quantity(order)
    explicit = (
        unit_explicit
        if unit_explicit is not None
        else bool(re.search(QUANTITY_UNIT_IN_TEXT, str(patch.get("quantity") or "")))
    )
    if (
        pre_unit
        and pre_value is not None
        and order.get("quantityValue") != pre_value
        and order.get("productType") == pre_product
        and not explicit
    ):
        count = order.get("quantityValue")
        count_text = str(int(count)) if isinstance(count, (int, float)) and float(count).is_integer() else str(count)
        order["quantityUnit"] = pre_unit
        order["quantity"] = f"{count_text} {pre_unit}"
        normalize_order_quantity(order)
        record_field(meta, "quantity", order["quantity"], "rule", confidence.get("quantity", 0.85))
        record_field(meta, "quantityUnit", pre_unit, "rule", confidence.get("quantity", 0.85))
    normalize_order_dimensions(order)

    # 若本轮新写入了 paper，同步其品类镜像字段（未单独显式填写时）
    if "paper" in changed and order.get("paper"):
        linked = paper_spec_key(order.get("productType"))
        if linked and f"productSpecs.{linked}" not in changed:
            _sync_paper_mirror_value(
                order,
                meta,
                source_path="paper",
                value=order["paper"],
                source="rule",
                confidence=confidence.get("paper", 0.85),
                changed=changed,
                evidence=ev.get("paper"),
            )

    # 低置信度登记与当前值不一致即视为已处理
    for key in list(low):
        cur = _read_order_path(order, key)
        if cur != low[key].get("value"):
            low.pop(key)
    return changed


def _read_order_path(order: dict[str, Any], path: str) -> Any:
    if "." in path:
        parent, child = path.split(".", 1)
        container = order.get(parent)
        return container.get(child) if isinstance(container, dict) else None
    return order.get(path)


def _apply_negations(
    order: dict[str, Any],
    meta: dict[str, Any],
    candidates: list[dict[str, Any]],
    perceived_keys: set[str],
) -> list[str]:
    """应用自然语言否定（如“不要300g铜版纸”“不要覆膜”“不要A4，改B5”），同步登记墓碑。"""
    negated_fields: list[str] = []
    for cand in candidates:
        if not cand.get("negated"):
            continue
        key = str(cand.get("field") or "")
        if not key or key in perceived_keys:
            continue
        raw_denied = str(cand.get("value") or "")
        current = str(order.get(key) or "")
        if not current:
            continue

        denied = normalize_dimension(raw_denied) if key == "size" else normalize_print_term(key, raw_denied)
        normalized_current = normalize_dimension(current) if key == "size" else normalize_print_term(key, current)
        denied_compact = re.sub(r"\s+", "", str(denied))
        current_compact = re.sub(r"\s+", "", str(normalized_current))

        matched = bool(denied_compact and denied_compact in current_compact)
        if not matched and key == "finishing" and "覆膜" in raw_denied:
            matched = any(tok in current for tok in ("覆膜", "哑膜", "亮膜", "光膜"))
        if not matched:
            continue

        order[key] = ""
        meta.get("fieldMeta", {}).pop(key, None)
        meta.get("lowConfidence", {}).pop(key, None)
        _record_tombstone(meta, key, current, action="negated")
        if key not in negated_fields:
            negated_fields.append(key)

        if key == "paper":
            linked = paper_spec_key(order.get("productType"))
            if linked:
                prior_spec = (order.get("productSpecs") or {}).pop(linked, "")
                spec_path = f"productSpecs.{linked}"
                meta.get("fieldMeta", {}).pop(spec_path, None)
                meta.get("lowConfidence", {}).pop(spec_path, None)
                _record_tombstone(meta, spec_path, prior_spec, action="negated")
                if spec_path not in negated_fields:
                    negated_fields.append(spec_path)
        elif key == "size":
            for dim_key, prior in list((order.get("dimensions") or {}).items()):
                if prior == current:
                    order["dimensions"][dim_key] = ""
                    dim_path = f"dimensions.{dim_key}"
                    meta.get("fieldMeta", {}).pop(dim_path, None)
                    meta.get("lowConfidence", {}).pop(dim_path, None)
                    _record_tombstone(meta, dim_path, prior, action="negated")
                    if dim_path not in negated_fields:
                        negated_fields.append(dim_path)
            normalize_order_dimensions(order)
    return negated_fields


def cmd_ingest(args: argparse.Namespace) -> None:
    state = load_state(args.file) or new_state()
    order, meta = state["order"], state["meta"]
    before_fp = _current_fingerprint(state)
    patch, confidence = perceive(args.text, product_hint=str(order.get("productType") or ""))
    items = patch.get("items") if isinstance(patch.get("items"), list) else []
    if len(items) > 1 and args.pick_item is None:
        emit(
            {
                "ok": False,
                "multiProduct": True,
                "detected": patch.get("productTypes") or [item.get("productType") for item in items],
                "items": [
                    {
                        "index": idx,
                        "productType": item.get("productType", ""),
                        "quantity": item.get("quantity", ""),
                    }
                    for idx, item in enumerate(items)
                ],
                "hint": (
                    "检测到多个印刷品。请为每种产品分别建单：对同一句需求分别执行 ingest，"
                    "各指向不同的 --file 并加 --pick-item 0 / --pick-item 1；"
                    "之后的追问、方案和交接单也按订单文件分别进行。"
                ),
            }
        )
        return

    candidates = field_candidates(args.text, patch, confidence)
    ev_map = candidate_evidence(candidates)
    top_patch = {key: value for key, value in patch.items() if key not in SKIP_PATCH_KEYS}
    changed = merge_patch(
        order,
        meta,
        top_patch,
        confidence,
        unit_explicit=(
            text_has_quantity_unit(args.text, patch.get("quantityValue"))
            if patch.get("quantity") is not None
            else None
        ),
        evidence_map=ev_map,
    )
    if items:
        idx = args.pick_item if args.pick_item is not None else 0
        if not isinstance(idx, int) or not 0 <= idx < len(items):
            fail(f"--pick-item 无效：可用范围 0-{len(items) - 1}。")
        item_prefix = f"items.item-{idx + 1}."
        item_ev = {
            k[len(item_prefix) :]: v for k, v in ev_map.items() if k.startswith(item_prefix)
        }
        for key, value in items[idx].items():
            if value not in (None, "", [], {}):
                for path in merge_patch(order, meta, {key: value}, {key: 0.85}, evidence_map=item_ev):
                    if path not in changed:
                        changed.append(path)

    perceived_keys = set(top_patch.keys())
    if items:
        idx = args.pick_item if args.pick_item is not None else 0
        perceived_keys.update(k for k, v in items[idx].items() if v not in (None, "", [], {}))
    negated = _apply_negations(order, meta, candidates, perceived_keys)

    if changed or negated:
        _invalidate_after_mutation(state, before_fp, reason="用户对话更新或否定了订单字段")
    save_state(args.file, state)
    validation = validate_order(order)
    profile = validation.get("productProfile") or {}
    questions = [item.get("question", "") for item in profile.get("missing", []) if item.get("question")]
    field_meta = meta.get("fieldMeta", {})
    emit(
        {
            "ok": True,
            "file": args.file,
            "orderId": state["orderId"],
            "revision": state["revision"],
            "changed": changed,
            "negated": negated,
            "order": compact_order(order),
            "lowConfidence": meta.get("lowConfidence", {}),
            "tombstones": meta.get("fieldTombstones", []),
            "fieldMeta": {path: field_meta[path] for path in changed if path in field_meta},
            "validation": slim_validation(validation),
            "nextQuestions": questions,
            "knowledgeVersion": KNOWLEDGE_VERSION,
            "pricingModelVersion": PRICE_MODEL_VERSION,
        }
    )


def cmd_status(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        emit({"ok": False, "error": f"未找到订单文件（{args.file}）。请先对用户的印刷需求执行 ingest 建单。"})
        return
    order, meta = state["order"], state["meta"]
    validation = validate_order(order)
    profile = validation.get("productProfile") or {}
    questions = [item.get("question", "") for item in profile.get("missing", []) if item.get("question")]
    preflight = meta.get("preflightResult")
    preflight_summary = (
        {
            "fileName": preflight.get("fileName"),
            "ok": preflight.get("ok"),
            "stale": bool(preflight.get("stale")),
            "warningCount": len(preflight.get("warnings") or []),
            "updatedAt": preflight.get("updatedAt"),
        }
        if isinstance(preflight, dict)
        else None
    )
    emit(
        {
            "ok": True,
            "file": args.file,
            "orderId": state["orderId"],
            "revision": state["revision"],
            "order": compact_order(order),
            "lowConfidence": meta.get("lowConfidence", {}),
            "tombstones": meta.get("fieldTombstones", []),
            "selectedPlan": meta.get("selectedPlan"),
            "confirmationStatus": (meta.get("confirmation") or {}).get("status", "not_ready"),
            "handoffStale": _is_handoff_stale(state),
            "preflightSummary": preflight_summary,
            "fieldMeta": meta.get("fieldMeta", {}),
            "validation": slim_validation(validation),
            "nextQuestions": questions,
            "knowledgeVersion": KNOWLEDGE_VERSION,
            "pricingModelVersion": PRICE_MODEL_VERSION,
            "knowledgeReview": knowledge_review_status(),
        }
    )


def _parse_field_args(pairs: list[str]) -> list[tuple[str, str]]:
    fields = []
    for pair in pairs:
        key, sep, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value:
            fail(f"--field 需要 key=value 形式，收到：{pair!r}")
        fields.append((key, value))
    return fields


def cmd_set(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order, meta = state["order"], state["meta"]
    before_fp = _current_fingerprint(state)
    changed: list[str] = []
    for key, value in _parse_field_args(args.field):
        if key.startswith("dimensions."):
            sub = key.split(".", 1)[1]
            if sub not in DIMENSION_DEFAULTS:
                fail(f"未知尺寸语义：{key}。可用：{'、'.join(DIMENSION_DEFAULTS)}（如 dimensions.finishedSize=210×285mm）")
            dims = order.setdefault("dimensions", deepcopy(DIMENSION_DEFAULTS))
            if dims.get(sub) != value:
                dims[sub] = value
                changed.append(key)
            if sub == "finishedSize":
                order["size"] = value
        elif key in TOP_LEVEL_EDITABLE:
            if order.get(key) != value:
                order[key] = value
                changed.append(key)
        else:
            fail(
                f"未知订单字段：{key}。顶层字段可用：{'、'.join(TOP_LEVEL_EDITABLE)}，"
                "或 dimensions.<语义>；品类专属参数请用 set-spec。"
            )
        meta.get("lowConfidence", {}).pop(key, None)

    normalize_order_quantity(order)
    normalize_order_dimensions(order)
    for path in list(changed):
        if path.startswith("dimensions."):
            val = order["dimensions"][path.split(".", 1)[1]]
            record_field(meta, path, val, "user", 1.0)
        else:
            val = order.get(path)
            record_field(meta, path, val, "user", 1.0)
            if path == "paper":
                _sync_paper_mirror_value(
                    order, meta, source_path="paper", value=val, source="user", confidence=1.0, changed=changed
                )
    # 即使值相同，用户显式 set 也升级为 user/1.0 确认态
    for key, _ in _parse_field_args(args.field):
        if key not in changed:
            val = _read_order_path(order, key)
            record_field(meta, key, val, "user", 1.0)
            if key == "paper":
                _sync_paper_mirror_value(
                    order, meta, source_path="paper", value=val, source="user", confidence=1.0, changed=changed
                )

    _invalidate_after_mutation(state, before_fp, reason="用户手动修改了订单字段")
    save_state(args.file, state)
    validation = validate_order(order)
    profile = validation.get("productProfile") or {}
    questions = [item.get("question", "") for item in profile.get("missing", []) if item.get("question")]
    field_meta = meta.get("fieldMeta", {})
    emit(
        {
            "ok": True,
            "file": args.file,
            "revision": state["revision"],
            "changed": changed,
            "order": compact_order(order),
            "lowConfidence": meta.get("lowConfidence", {}),
            "fieldMeta": {path: field_meta[path] for path in changed if path in field_meta},
            "validation": slim_validation(validation),
            "nextQuestions": questions,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_set_spec(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order, meta = state["order"], state["meta"]
    before_fp = _current_fingerprint(state)
    specs = order.setdefault("productSpecs", {})
    allowed_specs = set(known_product_spec_keys(order.get("productType") or None))
    linked_paper_spec = paper_spec_key(order.get("productType") or None)
    if linked_paper_spec:
        allowed_specs.add(linked_paper_spec)
    changed: list[str] = []
    parsed_pairs = _parse_field_args(args.field)

    for key, value in parsed_pairs:
        if key in DIMENSION_DEFAULTS:
            fail(f"{key} 是尺寸语义字段，请用 set --field dimensions.{key}={value}（尺寸语义有单一落位，不进 productSpecs）。")
        if key not in allowed_specs and key not in DIMENSION_SPEC_ALIASES:
            fail(
                f"当前品类（{order.get('productType') or '未指定'}）不支持规格键 {key}。"
                f"可用：{'、'.join(sorted(allowed_specs))}"
            )
        if specs.get(key) != value:
            specs[key] = value
            changed.append(f"productSpecs.{key}")
        meta.get("lowConfidence", {}).pop(key, None)
        meta.get("lowConfidence", {}).pop(f"productSpecs.{key}", None)

    normalize_order_dimensions(order)
    for key, _ in parsed_pairs:
        spec_path = f"productSpecs.{key}"
        val = order["productSpecs"].get(key)
        record_field(meta, spec_path, val, "user", 1.0)
        _sync_paper_mirror_value(
            order, meta, source_path=spec_path, value=val, source="user", confidence=1.0, changed=changed
        )

    _invalidate_after_mutation(state, before_fp, reason="用户修改了品类专属规格")
    save_state(args.file, state)
    validation = validate_order(order)
    field_meta = meta.get("fieldMeta", {})
    emit(
        {
            "ok": True,
            "file": args.file,
            "revision": state["revision"],
            "changed": changed,
            "order": compact_order(order),
            "fieldMeta": {path: field_meta[path] for path in changed if path in field_meta},
            "validation": slim_validation(validation),
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def _expand_field_aliases(order: dict[str, Any], path: str) -> list[str]:
    """展开同义/镜像字段路径，确保 clear/reject 同步清理不残留幽灵值。"""
    aliases: list[str] = [path]
    if path in {"quantity", "quantityValue", "quantityUnit"}:
        for k in ("quantity", "quantityValue", "quantityUnit"):
            if k not in aliases:
                aliases.append(k)
    linked = paper_spec_key(order.get("productType"))
    if linked:
        spec_path = f"productSpecs.{linked}"
        if path == "paper" and spec_path not in aliases:
            aliases.append(spec_path)
        elif path == spec_path and "paper" not in aliases:
            aliases.append("paper")
    dim: str | None = None
    if path.startswith("dimensions."):
        dim = path.split(".", 1)[1]
    elif path.startswith("productSpecs."):
        dim = DIMENSION_SPEC_ALIASES.get(path.split(".", 1)[1])
    elif path == "size":
        dim = size_dimension_key(order.get("size"), order.get("productType", ""))
    if dim:
        if f"dimensions.{dim}" not in aliases:
            aliases.append(f"dimensions.{dim}")
        for alias_key, meaning in DIMENSION_SPEC_ALIASES.items():
            if meaning == dim and f"productSpecs.{alias_key}" not in aliases:
                aliases.append(f"productSpecs.{alias_key}")
        if dim == size_dimension_key(order.get("size"), order.get("productType", "")) and "size" not in aliases:
            aliases.append("size")
    return aliases


def _validate_target_path(order: dict[str, Any], path: str) -> str:
    clean = str(path or "").strip()
    if not clean:
        fail("字段名不能为空。")
    if clean.startswith("dimensions."):
        sub = clean.split(".", 1)[1]
        if sub not in DIMENSION_DEFAULTS:
            fail(f"未知尺寸语义字段：{clean}。可用：{'、'.join(DIMENSION_DEFAULTS)}")
        return clean
    if clean.startswith("productSpecs."):
        sub = clean.split(".", 1)[1]
        if not sub:
            fail(f"无效规格字段：{clean}")
        return clean
    if clean in TOP_LEVEL_EDITABLE:
        return clean
    fail(f"未知字段：{clean}。可用顶层字段：{'、'.join(TOP_LEVEL_EDITABLE)}，或 dimensions.<语义> / productSpecs.<键>。")
    return clean  # unreachable


def _do_clear_or_reject(args: argparse.Namespace, action: str) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order, meta = state["order"], state["meta"]
    before_fp = _current_fingerprint(state)
    cleared: list[str] = []
    for raw_field in args.field:
        target = _validate_target_path(order, raw_field)
        for alias in _expand_field_aliases(order, target):
            prior = _read_order_path(order, alias)
            if "." in alias:
                parent, child = alias.split(".", 1)
                container = order.setdefault(parent, {})
                if parent == "dimensions":
                    container[child] = ""
                else:
                    container.pop(child, None)
            else:
                order[alias] = None if alias == "quantityValue" else ""
            meta.get("fieldMeta", {}).pop(alias, None)
            meta.get("lowConfidence", {}).pop(alias, None)
            if alias.startswith("productSpecs."):
                meta.get("lowConfidence", {}).pop(alias.split(".", 1)[1], None)
            _record_tombstone(meta, alias, prior, action=action)
            if alias not in cleared:
                cleared.append(alias)
    normalize_order_dimensions(order)
    _invalidate_after_mutation(state, before_fp, reason=f"用户执行了字段 {action} 操作")
    save_state(args.file, state)
    validation = validate_order(order)
    profile = validation.get("productProfile") or {}
    questions = [item.get("question", "") for item in profile.get("missing", []) if item.get("question")]
    emit(
        {
            "ok": True,
            "file": args.file,
            "action": action,
            "revision": state["revision"],
            "cleared": cleared,
            "tombstones": meta.get("fieldTombstones", []),
            "order": compact_order(order),
            "lowConfidence": meta.get("lowConfidence", {}),
            "validation": slim_validation(validation),
            "nextQuestions": questions,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_clear(args: argparse.Namespace) -> None:
    _do_clear_or_reject(args, "clear")


def cmd_reject(args: argparse.Namespace) -> None:
    _do_clear_or_reject(args, "reject")


def cmd_confirm(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order, meta = state["order"], state["meta"]

    if args.order and args.field:
        fail("--order 与 --field 不能同时指定，请分开执行。")
    if not args.order and not args.field:
        fail("请指定 --field <字段路径>（确认候选字段）或 --order（登记本地整单人工确认）。")

    if args.order:
        contract_state = _to_contract_state(state)
        review = review_contract(
            contract_state,
            uncertain_fields=set(meta.get("lowConfidence", {}).keys()),
            validator=validate_order,
            capability_matcher=match_supplier_capability,
        )
        handoff = meta.get("handoff")
        fp = _current_fingerprint(state)
        if not isinstance(handoff, dict) or handoff.get("orderFingerprint") != fp:
            fail("当前版本尚未生成最新交接单草稿（或订单已修改导致草稿失效），请先运行 handoff 生成并展示给用户核对。")
        if review.get("blockingCount", 0) > 0:
            blockers = [i.get("message") for i in review.get("issues", []) if i.get("blocking")]
            fail(f"尚有 {review['blockingCount']} 项阻断问题未解决，禁止确认整单：{'；'.join(blockers[:4])}")
        if meta.get("lowConfidence"):
            pending = "、".join(meta["lowConfidence"].keys())
            fail(f"尚有未确认弱推断字段（{pending}），请先用 confirm --field 或 reject --field 处理。")
        meta["confirmation"] = {
            "status": "confirmed",
            "confirmedAt": _now(),
            "confirmedRevision": state["revision"],
            "orderFingerprint": fp,
            "note": (args.note or "本地人工确认，不代表供应商已接收或企业身份签章")[:512],
            "scope": "本地人工确认记录，不代表企业身份签章",
        }
        save_state(args.file, state)
        emit(
            {
                "ok": True,
                "file": args.file,
                "orderId": state["orderId"],
                "revision": state["revision"],
                "confirmation": meta["confirmation"],
                "sent": False,
                "note": "已登记本地人工确认记录；交接单尚未发送给任何供应商，请由用户自行提交。",
                "knowledgeVersion": KNOWLEDGE_VERSION,
            }
        )
        return

    confirmed: list[str] = []
    for raw_field in args.field:
        target = _validate_target_path(order, raw_field)
        val = _read_order_path(order, target)
        if val in (None, "", [], {}):
            fail(f"字段 {target} 当前为空，不能确认缺失字段；请先用 set 或 ingest 补齐。")
        record_field(meta, target, val, "user", 1.0)
        meta.get("lowConfidence", {}).pop(target, None)
        if target.startswith("productSpecs."):
            meta.get("lowConfidence", {}).pop(target.split(".", 1)[1], None)
        if target not in confirmed:
            confirmed.append(target)
        _sync_paper_mirror_value(
            order, meta, source_path=target, value=val, source="user", confidence=1.0, changed=confirmed
        )
    state["revision"] = int(state.get("revision") or 0) + 1
    save_state(args.file, state)
    validation = validate_order(order)
    emit(
        {
            "ok": True,
            "file": args.file,
            "revision": state["revision"],
            "confirmed": confirmed,
            "order": compact_order(order),
            "lowConfidence": meta.get("lowConfidence", {}),
            "fieldMeta": {p: meta["fieldMeta"][p] for p in confirmed if p in meta["fieldMeta"]},
            "validation": slim_validation(validation),
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_recommend(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order = state["order"]
    validation = validate_order(order)
    plans = recommend_processes(order)
    if plans:
        state["meta"]["processOptions"] = deepcopy(plans)
        save_state(args.file, state)
    payload: dict[str, Any] = {
        "ok": True,
        "file": args.file,
        "plans": plans,
        "selectedPlan": state["meta"].get("selectedPlan"),
        "validation": slim_validation(validation),
        "pricingModelVersion": PRICE_MODEL_VERSION,
        "knowledgeVersion": KNOWLEDGE_VERSION,
    }
    if not plans:
        payload["note"] = (
            "多产品订单需拆分后分别推荐（见 validation.multiProduct）；"
            "或订单品类参数不足，请先按 validation.nextQuestions 补齐。"
        )
    emit(payload)


def cmd_select(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    if args.plan not in PLAN_IDS:
        fail(f"--plan 只能是 {'、'.join(PLAN_IDS)} 之一。")
    before_fp = _current_fingerprint(state)
    plans = recommend_processes(state["order"])
    plan = next((item for item in plans if item.get("id") == args.plan), None)
    if plan is None:
        fail("当前订单暂无可用方案，请先补齐参数（status / validation）。")
    state["meta"]["processOptions"] = deepcopy(plans)
    state["meta"]["selectedPlan"] = plan
    _invalidate_after_mutation(
        state, before_fp, reason="用户切换了选定工艺方案", clear_plan=False, mark_preflight_stale=False
    )
    save_state(args.file, state)
    emit(
        {
            "ok": True,
            "file": args.file,
            "revision": state["revision"],
            "selectedPlan": plan,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_price(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    emit(
        {
            "ok": True,
            "file": args.file,
            "estimate": estimate_price(state["order"]),
            "selectedPlan": state["meta"].get("selectedPlan"),
            "pricingModelVersion": PRICE_MODEL_VERSION,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_simulate(args: argparse.Namespace) -> None:
    """只读量价拐点模拟与工艺 What-If 试算，绝不修改订单状态文件。"""
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")

    overrides: dict[str, Any] = {}
    if args.quantity is not None:
        overrides["quantity"] = args.quantity
    if args.paper is not None:
        overrides["paper"] = args.paper
    if args.finishing is not None:
        parts = [p.strip() for p in re.split(r"[,，、]+", args.finishing) if p.strip()]
        overrides["finishing"] = parts if len(parts) > 1 else args.finishing
    if args.binding is not None:
        overrides["binding"] = args.binding
    if args.print_mode is not None:
        overrides["printMode"] = args.print_mode
    if args.pages is not None:
        overrides["pages"] = args.pages
    if args.printing is not None:
        overrides["printing"] = args.printing
    if args.spec:
        spec_overrides: dict[str, str] = {}
        for k, v in _parse_field_args(args.spec):
            spec_overrides[k] = v
        overrides["productSpecs"] = spec_overrides

    quantities: list[int] | None = None
    if args.quantities:
        quantities = []
        for token in re.split(r"[,，\s]+", args.quantities.strip()):
            if not token:
                continue
            if not token.isdigit():
                fail(f"--quantities 需要逗号分隔的正整数，收到：{token!r}")
            quantities.append(int(token))

    result = simulate_what_if(
        state["order"],
        overrides=overrides or None,
        quantities=quantities,
    )
    emit(
        {
            "ok": True,
            "file": args.file,
            "readOnly": True,
            "revision": state["revision"],
            "simulation": result,
            "pricingModelVersion": PRICE_MODEL_VERSION,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_review(args: argparse.Namespace) -> None:
    """只读订单核对契约视图（阻断项、弱推断、同义冲突、过期确认与下一步动作）。"""
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    meta = state["meta"]
    contract_state = _to_contract_state(state, platform_override=args.platform)
    review = review_contract(
        contract_state,
        uncertain_fields=set(meta.get("lowConfidence", {}).keys()),
        validator=validate_order,
        capability_matcher=match_supplier_capability,
    )
    canonical = canonical_order(state["order"], meta.get("fieldMeta"))
    fp = production_fingerprint(contract_state)
    emit(
        {
            "ok": True,
            "file": args.file,
            "orderId": state["orderId"],
            "revision": state["revision"],
            "orderFingerprint": fp,
            "handoffStale": _is_handoff_stale(state),
            "review": review,
            "canonical": canonical,
            "pricingModelVersion": PRICE_MODEL_VERSION,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def _csv_escape(value: Any) -> str:
    text = "" if value is None else str(value)
    if _CSV_FORMULA_RE.match(text):
        text = "'" + text
    return '"' + text.replace('"', '""') + '"'


def render_handoff_csv(doc: dict[str, Any]) -> str:
    """将 handoff_document 序列化为审计 CSV（对齐上游 csvExport.ts，防公式注入）。"""
    rows: list[list[Any]] = []

    def add(
        group: str,
        item: dict[str, Any] | None,
        path: str,
        label: str,
        value: Any,
        status: str = "",
        field_id: str = "",
    ) -> None:
        item_idx_cell = ""
        if item is not None:
            idx = item.get("itemIndex")
            item_idx_cell = "整单" if idx is None else idx + 1
        if value is None:
            val_cell: Any = "未记录"
        elif isinstance(value, bool):
            val_cell = "是" if value else "否"
        else:
            val_cell = value
        rows.append(
            [
                group,
                (item or {}).get("itemId") or "",
                item_idx_cell,
                (item or {}).get("title") or "",
                path,
                field_id,
                label,
                val_cell,
                status,
            ]
        )

    conf = doc.get("confirmation") or {}
    header_rows = [
        ("schemaVersion", "交接文档结构版本", doc.get("schemaVersion")),
        ("documentType", "文档类型", doc.get("documentType")),
        ("orderId", "订单", doc.get("orderId")),
        ("revision", "订单版本", doc.get("revision")),
        ("status", "交接状态", EXPORT_DOCUMENT_STATUS_LABELS.get(str(doc.get("status") or ""), "待核对")),
        ("exportable", "允许导出", doc.get("exportable")),
        ("unitSystem", "尺寸单位", doc.get("unitSystem")),
        ("generatedAt", "生成时间", doc.get("generatedAt")),
        ("confirmedAt", "确认时间", doc.get("confirmedAt") if doc.get("confirmedAt") is not None else "尚未确认"),
        ("confirmedRevision", "确认版本", doc.get("confirmedRevision") if doc.get("confirmedRevision") is not None else "无"),
        ("confirmation.status", "人工确认状态", EXPORT_DOCUMENT_STATUS_LABELS.get(str(conf.get("status") or ""), "待核对")),
        ("confirmation.scope", "确认范围", conf.get("scope")),
        ("sent", "供应商发送", "已发送" if doc.get("sent") else "尚未发送"),
    ]
    for path, label, val in header_rows:
        add("交接信息", None, path, label, val)

    for item in doc.get("items") or []:
        for path, label in (("itemId", "产品标识"), ("itemIndex", "产品索引（从0开始）"), ("title", "产品名称")):
            add("产品信息", item, path, label, item.get(path))
        for field in item.get("fields") or []:
            add(
                "生产规格",
                item,
                str(field.get("key") or ""),
                str(field.get("label") or ""),
                field.get("value") if field.get("value") is not None else "待补充",
                EXPORT_FIELD_STATUS_LABELS.get(str(field.get("status") or ""), "待核对"),
                str(field.get("fieldId") or ""),
            )
            if field.get("aliases"):
                add(
                    "字段依据",
                    item,
                    f"{field.get('key')}.aliases",
                    f"{field.get('label')}同义字段",
                    json.dumps(field["aliases"], ensure_ascii=False),
                    "",
                    str(field.get("fieldId") or ""),
                )
            if field.get("semanticConflict") is not None:
                add(
                    "字段依据",
                    item,
                    f"{field.get('key')}.semanticConflict",
                    f"{field.get('label')}同义字段冲突",
                    field.get("semanticConflict"),
                    "",
                    str(field.get("fieldId") or ""),
                )
        add("工艺方案", item, "selectedOption", "已选方案标识", item.get("selectedOption") or "未选择")
        opt = item.get("selectedOptionDetails")
        if isinstance(opt, dict):
            for k, lbl in (("id", "方案标识"), ("title", "方案名称"), ("printMode", "印刷方式"), ("composition", "方案组成")):
                add("工艺方案", item, f"selectedOptionDetails.{k}", lbl, opt.get(k))
        else:
            add("工艺方案", item, "selectedOptionDetails", "工艺方案详情", "未选择")

        finfo = item.get("file") or {}
        for k, lbl in (
            ("fileName", "文件名"),
            ("itemId", "文件所属产品"),
            ("checkedAt", "文件检查时间"),
            ("version", "文件检查记录版本"),
            ("scope", "文件检查范围"),
            ("limitations", "文件检查限制"),
        ):
            add("印刷文件", item, f"file.{k}", lbl, finfo.get(k))
        add("印刷文件", item, "file.status", "文件检查状态", EXPORT_FILE_STATUS_LABELS.get(str(finfo.get("status") or ""), "待核对"))
        level_map = {"basic": "文件基本属性检查", "metadata": "文件基本属性与已提供的 PDF 元数据检查"}
        add("印刷文件", item, "file.inspectionLevel", "文件检查级别", level_map.get(str(finfo.get("inspectionLevel") or ""), "未执行基础检查"))
        for idx, chk in enumerate(finfo.get("checks") or []):
            add(
                "文件基础检查",
                item,
                f"file.checks.{idx}",
                str(chk.get("label") or ""),
                chk.get("detail"),
                EXPORT_CHECK_STATUS_LABELS.get(str(chk.get("status") or ""), "未确认"),
            )
        for idx, warn in enumerate(finfo.get("warnings") or []):
            add("文件复核提醒", item, f"file.warnings.{idx}", "提醒", warn)

    items_by_id = {it.get("itemId"): it for it in (doc.get("items") or []) if isinstance(it, dict)}
    for idx, issue in enumerate(doc.get("issues") or []):
        item = items_by_id.get(issue.get("itemId"))
        for k, v in issue.items():
            add("交接待办", item, f"issues.{idx}.{k}", CSV_ISSUE_LABELS.get(k, k), v)
    for idx, note in enumerate(doc.get("notes") or []):
        add("交接时说明", None, f"notes.{idx}", "说明", note)

    header = ["分组", "产品标识", "产品序号", "产品项", "字段路径", "字段标识", "字段", "内容", "状态"]
    return "\n".join(",".join(_csv_escape(cell) for cell in row) for row in [header, *rows])


def _resolve_handoff_format(fmt: str | None, out_path: str | None) -> str:
    if fmt:
        return fmt
    if out_path:
        suffix = Path(out_path).suffix.lower()
        if suffix == ".json":
            return "json"
        if suffix == ".csv":
            return "csv"
    return "md"


def cmd_handoff(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    order, meta = state["order"], state["meta"]
    order["platform"] = args.platform
    result = prepare_handoff(order)
    fp = _current_fingerprint(state)
    now = _now()

    if result.get("status") == "ready":
        meta["handoff"] = {
            "status": "ready",
            "generatedAt": now,
            "orderFingerprint": fp,
            "platform": args.platform,
        }
        conf = meta.get("confirmation") or {}
        if conf.get("status") == "confirmed" and conf.get("orderFingerprint") != fp:
            meta["confirmation"] = {"status": "stale", "staleReason": "订单已变更，原整单确认已失效"}
        save_state(args.file, state)

    contract_state = _to_contract_state(state)
    doc = handoff_document(
        contract_state,
        state["orderId"],
        validator=validate_order,
        capability_matcher=match_supplier_capability,
    )
    plan = meta.get("selectedPlan")
    lines = [
        "# 印刷订单交接单（待人工确认）",
        "",
        f"- 订单号：{state['orderId']}（版本 r{state['revision']}）",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 知识版本：{KNOWLEDGE_VERSION}（示例价格参数表 {PRICE_MODEL_VERSION}，参考费用不构成报价）",
    ]
    if plan:
        lines.append(f"- 选定方案：{plan.get('title')}（{plan.get('printMode')}）；参考费用 {plan.get('refPrice')}")
    lines += [
        "",
        doc.get("markdown", ""),
        "",
        "## 目标平台标准交接文本",
        "",
        "```text",
        result.get("text", ""),
        "```",
        "",
        "---",
        "本交接单由 PrintOps 规则引擎生成为本地交接草稿；提交给任何供应商前，请逐字段人工确认。",
    ]
    markdown = "\n".join(lines)

    fmt = _resolve_handoff_format(args.format, args.out)
    out_file = safe_path(args.out, for_write=True) if args.out else None
    json_export = {
        **doc,
        "orderFingerprint": fp,
        "platform": result.get("platform"),
        "mappedOrder": result.get("mappedOrder", {}),
        "supplierReadiness": result.get("supplierReadiness"),
        "selectedPlan": plan,
        "knowledgeVersion": KNOWLEDGE_VERSION,
        "pricingModelVersion": PRICE_MODEL_VERSION,
    }
    csv_text = render_handoff_csv(doc) if fmt == "csv" else None

    if out_file is not None:
        if fmt == "json":
            out_file.write_text(json.dumps(json_export, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif fmt == "csv":
            assert csv_text is not None
            out_file.write_text("\ufeff" + csv_text + "\n", encoding="utf-8")
        else:
            out_file.write_text(markdown + "\n", encoding="utf-8")

    payload: dict[str, Any] = {
        "ok": result.get("status") == "ready",
        "file": args.file,
        "orderId": state["orderId"],
        "revision": state["revision"],
        "orderFingerprint": fp,
        "status": result.get("status"),
        "format": fmt,
        "reason": result.get("reason"),
        "platform": result.get("platform", {}).get("name", args.platform),
        "requiresHumanConfirmation": result.get("requiresHumanConfirmation", True),
        "confirmationStatus": (meta.get("confirmation") or {}).get("status", "not_ready"),
        "text": result.get("text", ""),
        "markdown": markdown,
        "document": doc,
        "out": str(out_file) if out_file is not None else None,
        "supplierReadiness": result.get("supplierReadiness"),
        "selectedPlan": plan,
        "pricingModelVersion": PRICE_MODEL_VERSION,
        "knowledgeVersion": KNOWLEDGE_VERSION,
    }
    if csv_text is not None:
        payload["csv"] = csv_text
    emit(payload)


def cmd_capability(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    result = match_supplier_capability(state["order"], args.platform)
    emit(
        {
            "ok": True,
            "file": args.file,
            "capability": result,
            "note": "能力匹配基于静态档案，凡 needsReview 项都需供应商人工确认。",
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_quote(args: argparse.Namespace) -> None:
    state = load_state(args.file)
    if state is None:
        fail(f"未找到订单文件（{args.file}）。请先执行 ingest 建单。")
    result = request_supplier_quote(state["order"], args.platform)
    emit(
        {
            "ok": result.get("status") not in ("blocked", None),
            "file": args.file,
            "quote": result,
            "note": "询价草稿只是准备动作：绝不自动发送；供应商确认口径以人工确认为准。",
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_terms(args: argparse.Namespace) -> None:
    emit({"ok": True, **explain_print_term(args.question), "knowledgeVersion": KNOWLEDGE_VERSION})


def cmd_catalog(args: argparse.Namespace) -> None:
    if args.product:
        profile = profile_for(args.product)
        emit(
            {
                "ok": True,
                "product": args.product,
                "profile": profile,
                "pricingModelVersion": PRICE_MODEL_VERSION,
                "knowledgeVersion": KNOWLEDGE_VERSION,
            }
        )
        return
    emit(
        {
            "ok": True,
            "products": [
                {
                    "id": name,
                    "category": profile_for(name).get("category", ""),
                    "minQuantity": profile_for(name).get("minQuantity"),
                }
                for name in PRODUCT_CATALOG
            ],
            "pricingModelVersion": PRICE_MODEL_VERSION,
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_platforms(_args: argparse.Namespace) -> None:
    emit(
        {
            "ok": True,
            "platforms": [
                {
                    "id": pid,
                    "name": item.get("name", pid),
                    "mode": item.get("mode", "export"),
                    "supplierProfile": item.get("supplierProfile", {}),
                }
                for pid, item in PLATFORMS.items()
            ],
        }
    )


def cmd_preflight(args: argparse.Namespace) -> None:
    state = load_state(args.file) if args.file else None
    pdf_file = safe_path(args.pdf)
    if not pdf_file.is_file():
        fail(f"找不到文件：{pdf_file}")
    clues = inspect_pdf_file(pdf_file)
    order = (state or {}).get("order", {})
    dimensions = order.get("dimensions") or {}
    expected_size = dimensions.get("finishedSize") or order.get("size") or ""
    expected_pages = order.get("pages") or (order.get("productSpecs") or {}).get("pages") or None
    product_type = order.get("productType") or None

    result = preflight_file(
        file_name=pdf_file.name,
        size_bytes=int(clues.get("fileSizeBytes") or pdf_file.stat().st_size),
        page_count=clues.get("pageCount"),
        encrypted=bool(clues.get("encrypted")),
        readable=bool(clues.get("readable") and clues.get("isPdf")),
        inspection=clues,
        expected_size=expected_size or None,
        expected_pages=expected_pages,
        product_type=product_type,
    )

    saved = False
    if state is not None and not args.no_save:
        before_fp = _current_fingerprint(state)
        state["meta"]["uploadedFile"] = pdf_file.name
        stored = deepcopy(result)
        stored["stale"] = False
        stored["updatedAt"] = _now()
        state["meta"]["preflightResult"] = stored
        _invalidate_after_mutation(
            state, before_fp, reason="已更新 PDF 预检结果", clear_plan=False, mark_preflight_stale=False
        )
        save_state(args.file, state)
        saved = True

    emit(
        {
            "ok": result.get("ok", False),
            "pdf": str(pdf_file),
            "savedToOrder": saved,
            "result": result,
            "clues": clues,
            "disclaimer": "纯标准库本地深度解析（含 FlateDecode 对象流解压与跨字段核对）仅提供印前线索，不替代专业 RIP/印前验收。",
            "knowledgeVersion": KNOWLEDGE_VERSION,
        }
    )


def cmd_reset(args: argparse.Namespace) -> None:
    state_file = safe_path(args.file, for_write=True)
    if state_file.is_file():
        state_file.unlink()
        emit({"ok": True, "file": args.file, "reset": True})
    else:
        emit({"ok": True, "file": args.file, "reset": False, "note": "文件不存在，无需重置。"})


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="printops_cli.py",
        description="PrintOps 印刷订单智能体 CLI（本地规则内核，无网络请求，零第三方依赖）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text)
        child.add_argument(
            "--file",
            default="printops-order.json",
            help="订单状态 JSON 文件路径（默认 ./printops-order.json，写在当前工作目录）",
        )
        return child

    p = add("ingest", "理解一句需求描述，抽取字段/否定并合并进订单（主入口，每轮用户输入都调用）")
    p.add_argument("--text", required=True, help="用户原话")
    p.add_argument("--pick-item", type=int, default=None, help="多产品需求时选择第 N 个产品项（从 0 开始）建单")
    p.set_defaults(func=cmd_ingest)

    add("status", "查看当前订单、校验结果、墓碑、预检摘要和待追问问题").set_defaults(func=cmd_status)

    p = add("set", "直接设置顶层订单字段（联动纸张镜像）；尺寸语义用 dimensions.<语义>")
    p.add_argument("--field", action="append", required=True, help="字段赋值，如 --field paper=250g铜版纸")
    p.set_defaults(func=cmd_set)

    p = add("set-spec", "设置品类专属参数 productSpecs（校验品类白名单并联动材质镜像）")
    p.add_argument("--field", action="append", required=True, help="参数赋值，如 --field labelShape=圆形")
    p.set_defaults(func=cmd_set_spec)

    p = add("clear", "清空指定字段及其同义镜像并写入墓碑（防低置信推断重填）")
    p.add_argument("--field", action="append", required=True, help="字段路径，如 --field finishing 或 --field paper")
    p.set_defaults(func=cmd_clear)

    p = add("reject", "拒绝弱推断/候选字段，清空值并写入墓碑防止后续重复猜回")
    p.add_argument("--field", action="append", required=True, help="字段路径，如 --field purpose")
    p.set_defaults(func=cmd_reject)

    p = add("confirm", "确认弱推断/候选字段（--field）或登记用户明确认可后的本地整单确认（--order）")
    p.add_argument("--field", action="append", default=None, help="确认指定候选字段，如 --field purpose")
    p.add_argument("--order", action="store_true", help="仅在用户明确核对交接单草稿后登记本地整单确认")
    p.add_argument("--note", default="", help="本地整单确认备注（与 --order 配合）")
    p.set_defaults(func=cmd_confirm)

    add("recommend", "生成经济/平衡/质感三档校准工艺方案").set_defaults(func=cmd_recommend)
    p = add("select", "记录用户选择的方案")
    p.add_argument("--plan", required=True, choices=list(PLAN_IDS), help="方案 ID")
    p.set_defaults(func=cmd_select)

    add("price", "按 Schema 3.0 示例价格参数表估算参考费用（全 18 类条件计价，不构成报价）").set_defaults(func=cmd_price)

    p = add("simulate", "只读量价拐点模拟（5-6 档阶梯+性价比拐点）与工艺 What-If 试算，绝不改原单")
    p.add_argument("--quantities", default=None, help="自定义数量档位（逗号分隔，最多 8 档，如 200,500,1000,2000）")
    p.add_argument("--quantity", default=None, help="试算覆盖数量（如 2000 或 2000张）")
    p.add_argument("--paper", default=None, help="试算覆盖纸张/材料")
    p.add_argument("--finishing", default=None, help="试算覆盖表面工艺（逗号分隔，如 哑膜,烫金）")
    p.add_argument("--binding", default=None, help="试算覆盖装订方式")
    p.add_argument("--print-mode", dest="print_mode", default=None, help="试算覆盖印刷方式（合版/专版/数码）")
    p.add_argument("--pages", default=None, help="试算覆盖页数（如 32 或 32页）")
    p.add_argument("--printing", default=None, help="试算覆盖印色面数（如 双面四色）")
    p.add_argument("--spec", action="append", default=None, help="试算覆盖品类规格，如 --spec coverPaper=250g铜版纸")
    p.set_defaults(func=cmd_simulate)

    p = add("review", "只读订单核对契约视图（阻断项、弱推断、同义冲突、过期失效与下一步动作）")
    p.add_argument("--platform", default=None, help="按指定平台档案预览能力匹配")
    p.set_defaults(func=cmd_review)

    p = add("capability", "将订单与目标平台能力档案逐字段匹配（支持/待确认/不支持）")
    p.add_argument("--platform", default="generic", help="目标平台 ID（见 platforms 命令）")
    p.set_defaults(func=cmd_capability)

    p = add("quote", "生成询价草稿（仅准备，绝不自动发送，需人工确认）")
    p.add_argument("--platform", default="generic", help="目标平台 ID（见 platforms 命令）")
    p.set_defaults(func=cmd_quote)

    p = add("handoff", "生成订单交接单草稿（支持 Markdown/JSON/CSV，必须人工确认，绝不自动提交）")
    p.add_argument("--platform", default="generic", help="目标平台 ID（见 platforms 命令）")
    p.add_argument("--format", choices=("md", "json", "csv"), default=None, help="输出格式（默认按 --out 后缀推断，否则 md）")
    p.add_argument("--out", default=None, help="交接单输出路径（当前工作目录内）；省略则只输出 JSON")
    p.set_defaults(func=cmd_handoff)

    p = sub.add_parser("terms", help="解释印刷术语（哑粉纸/出血/覆膜/专色…）")
    p.add_argument("question", help="术语问题原文")
    p.set_defaults(func=cmd_terms)

    p = sub.add_parser("catalog", help="查询品类目录与品类参数")
    p.add_argument("--product", default=None, help="品类名（如 名片）；省略则列出全部品类")
    p.set_defaults(func=cmd_catalog)

    sub.add_parser("platforms", help="列出目标平台与能力档案").set_defaults(func=cmd_platforms)

    p = sub.add_parser("preflight", help="PDF 本地深度预检（FlateDecode 解压 + 跨字段订单页数/尺寸/出血/低清图校验）")
    p.add_argument("pdf", help="PDF 文件路径")
    p.add_argument("--file", default=None, help="关联订单文件（比对成品尺寸/页数/品类，并默认回写预检结果）")
    p.add_argument("--no-save", action="store_true", help="仅做只读预检，不把结果写入订单文件")
    p.set_defaults(func=cmd_preflight)

    add("reset", "删除订单状态文件，重新开始").set_defaults(func=cmd_reset)

    args = parser.parse_args()
    try:
        args.func(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 —— CLI 边界统一兜底为 JSON 错误
        fail(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
