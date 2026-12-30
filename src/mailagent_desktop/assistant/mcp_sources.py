"""从当轮或历史 chat_context_items 提取可点击邮件来源元信息（不含正文）。"""
from __future__ import annotations

import json
from typing import Any

from .mcp_client import CALL_TOOL_NAME

_SOURCE_TOOLS = frozenset({"list_emails_metadata", "get_emails_content"})
_DRAFT_TOOLS = frozenset({"save_draft", "update_draft"})


def _parse_obj(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _unwrap_tool_call(name: str, raw_args: Any) -> tuple[str, dict[str, Any]]:
    args = _parse_obj(raw_args) or {}
    if name == CALL_TOOL_NAME and isinstance(args.get("name"), str):
        inner = _parse_obj(args.get("arguments")) or {}
        return args["name"].strip(), inner
    return name, args


def extract_sources_from_items(items) -> list[dict[str, Any]]:
    """从 (role, tool_name, tool_call_id, payload_or_json) 序列提取去重邮件元信息列表。"""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    sources: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for role, tool_name, tool_call_id, raw_payload in items:
        payload = _parse_obj(raw_payload)
        if payload is None:
            continue
        if role == "assistant" and isinstance(payload.get("tool_calls"), list):
            for tc in payload["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                cid = tc.get("id")
                fn = tc.get("function")
                if not isinstance(cid, str) or not isinstance(fn, dict):
                    continue
                raw_name = fn.get("name")
                if not isinstance(raw_name, str):
                    continue
                calls[cid] = _unwrap_tool_call(raw_name, fn.get("arguments"))
            continue

        if role != "tool":
            continue
        call_info = calls.get(tool_call_id or "")
        if call_info is not None:
            target_name, target_args = call_info
        else:
            target_name, target_args = (tool_name or ""), {}
        if target_name not in _SOURCE_TOOLS:
            continue

        content = _parse_obj(payload.get("content"))
        if content is None:
            continue
        emails = content.get("emails")
        if not isinstance(emails, list):
            continue
        account_name = target_args.get("account_name")
        if not isinstance(account_name, str) or not account_name.strip():
            continue
        account_name = account_name.strip()
        resp_mailbox = content.get("mailbox") if isinstance(content.get("mailbox"), str) else None
        arg_mailbox = target_args.get("mailbox") if isinstance(target_args.get("mailbox"), str) else None
        arg_role = target_args.get("mailbox_role") if isinstance(target_args.get("mailbox_role"), str) else None
        mailbox = (resp_mailbox or arg_mailbox or "").strip() or None
        mailbox_role = arg_role.strip() if arg_role and arg_role.strip() else None

        for entry in emails:
            if not isinstance(entry, dict):
                continue
            eid = entry.get("email_id")
            subject = entry.get("subject")
            if eid is None:
                continue
            email_id = str(eid).strip()
            if not email_id:
                continue
            clean_subject = subject.strip() if isinstance(subject, str) else ""
            key = (account_name, mailbox or mailbox_role or "INBOX", email_id)
            if key in seen:
                continue
            seen.add(key)
            sources.append({
                "account_name": account_name,
                "mailbox": mailbox,
                "mailbox_role": None if mailbox else mailbox_role,
                "email_id": email_id,
                "subject": clean_subject,
                "sender": str(entry.get("sender") or "").strip(),
                "date": str(entry.get("date") or "").strip(),
            })
    return sources


def extract_sources_from_turn_items(turn_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return extract_sources_from_items(
        (
            item.get("role"),
            item.get("tool_name"),
            item.get("tool_call_id"),
            item.get("payload"),
        )
        for item in turn_items
    )


def extract_drafts_from_items(items) -> list[dict[str, Any]]:
    """从工具记录提取待发送草稿卡片定位信息（同 email_id 取最新 revision，不含正文）。"""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for role, tool_name, tool_call_id, raw_payload in items:
        payload = _parse_obj(raw_payload)
        if payload is None:
            continue
        if role == "assistant" and isinstance(payload.get("tool_calls"), list):
            for tc in payload["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                cid = tc.get("id")
                fn = tc.get("function")
                if not isinstance(cid, str) or not isinstance(fn, dict):
                    continue
                raw_name = fn.get("name")
                if not isinstance(raw_name, str):
                    continue
                calls[cid] = _unwrap_tool_call(raw_name, fn.get("arguments"))
            continue
        if role != "tool":
            continue
        call_info = calls.get(tool_call_id or "")
        if call_info is not None:
            target_name, target_args = call_info
        else:
            target_name, target_args = (tool_name or ""), {}
        if target_name not in _DRAFT_TOOLS:
            continue
        content = _parse_obj(payload.get("content"))
        if content is None or content.get("status") == "failed":
            continue
        account_name = target_args.get("account_name")
        eid = content.get("email_id") or target_args.get("email_id")
        revision = content.get("revision")
        if not isinstance(account_name, str) or not account_name.strip():
            continue
        if eid is None or not isinstance(revision, str) or not revision.strip():
            continue
        account_name = account_name.strip()
        email_id = str(eid).strip()
        if not email_id:
            continue
        to_val = content.get("to") if isinstance(content.get("to"), list) else (
            target_args.get("to") if isinstance(target_args.get("to"), list) else []
        )
        cc_val = content.get("cc") if isinstance(content.get("cc"), list) else (
            target_args.get("cc") if isinstance(target_args.get("cc"), list) else []
        )
        subject_val = content.get("subject") if isinstance(content.get("subject"), str) else (
            target_args.get("subject") if isinstance(target_args.get("subject"), str) else ""
        )
        mailbox_val = content.get("mailbox") if isinstance(content.get("mailbox"), str) else ""
        by_key[(account_name, email_id)] = {
            "account_name": account_name,
            "mailbox": mailbox_val.strip() or None,
            "email_id": email_id,
            "revision": revision.strip(),
            "subject": subject_val.strip() or "（无主题）",
            "to": [str(x) for x in to_val if x],
            "cc": [str(x) for x in cc_val if x],
        }
    return list(by_key.values())


def extract_drafts_from_turn_items(turn_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return extract_drafts_from_items(
        (
            item.get("role"),
            item.get("tool_name"),
            item.get("tool_call_id"),
            item.get("payload"),
        )
        for item in turn_items
    )
