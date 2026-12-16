"""Midlayer 模块（三）内部件：夜间 curator 提交校验。

同一份检查跑在两端：工作台里的 ./submit wrapper（给模型即时的 pass/fail 反馈，
拒收时告诉它差在哪、差多少）和 curator.run_curation 读 submission.json 时的复验
（真正的门——workspace-write 沙盒里模型绕过 submit 直接写文件也过不了这层）。

只用 stdlib，不 import 仓库其他文件：wrapper 在 agentic CLI 的干净环境里跑，
import 链越短越不容易在别人的机器上断。
"""
from __future__ import annotations

import math
import re

DIGEST_MAX_TOKENS = 1000
# 校验比 prompt 里告知的上限放宽 20%：本地估算和真实分词器有出入，余地给分词器
TOKEN_SLACK = 1.2
ALLOWED_KEYS = {"digest", "feedback", "pin_ops"}

_CJK = re.compile(r"[　-〿㐀-䶿一-鿿豈-﫿＀-￯]")


def estimate_tokens(text: str) -> int:
    """无依赖的 token 估算：CJK 字符按 1 token 计，其余按 4 字符 1 token。
    偏保守（现代分词器常把常见中文双字并成一个 token），配合 TOKEN_SLACK 使用。"""
    cjk = len(_CJK.findall(text))
    rest = len(text) - cjk
    return cjk + math.ceil(rest / 4)


def _is_nonempty_str(val: object) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _check_card_list(val: object, field: str, idx: int) -> list[str]:
    if not isinstance(val, list) or not all(_is_nonempty_str(x) for x in val):
        return [f"pin_ops[{idx}].{field} 必须是非空字符串列表"]
    return []


def _check_pin_ops(pin_ops: object) -> list[str]:
    if pin_ops is None:
        return []
    if not isinstance(pin_ops, list):
        return ["pin_ops 必须是列表（没有改动可省略或填 []）"]
    errors: list[str] = []
    for idx, entry in enumerate(pin_ops, start=1):
        if not isinstance(entry, dict):
            errors.append(f"pin_ops[{idx}] 必须是 JSON 对象")
            continue
        op = entry.get("op")
        if op == "add":
            if not _is_nonempty_str(entry.get("note")):
                errors.append(f"pin_ops[{idx}] (add) 需要非空字符串 note")
            cards = entry.get("cards")
            if not isinstance(cards, list) or not cards or not all(_is_nonempty_str(x) for x in cards):
                errors.append(f"pin_ops[{idx}] (add) 需要至少一个非空 card_id 的 cards 列表")
        elif op == "update":
            if not _is_nonempty_str(entry.get("id")):
                errors.append(f"pin_ops[{idx}] (update) 需要非空字符串 id")
            has_change = False
            if "note" in entry and entry["note"] is not None:
                if not _is_nonempty_str(entry["note"]):
                    errors.append(f"pin_ops[{idx}].note 必须是非空字符串")
                else:
                    has_change = True
            for field in ("add_cards", "remove_cards"):
                if field in entry and entry[field] is not None:
                    errs = _check_card_list(entry[field], field, idx)
                    if errs:
                        errors.extend(errs)
                    elif entry[field]:
                        has_change = True
            if not has_change:
                errors.append(f"pin_ops[{idx}] (update) 至少要改 note / add_cards / remove_cards 之一")
        elif op == "remove":
            if not _is_nonempty_str(entry.get("id")):
                errors.append(f"pin_ops[{idx}] (remove) 需要非空字符串 id")
        else:
            errors.append(f"pin_ops[{idx}].op 必须是 add / update / remove")
    return errors


def check(data: object, max_tokens: int = DIGEST_MAX_TOKENS) -> list[str]:
    """校验一份提交，返回错误列表（空列表 = 通过）。"""
    if not isinstance(data, dict):
        return ["提交必须是一个 JSON 对象"]
    errors: list[str] = []

    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        errors.append(f"不认识的字段：{', '.join(sorted(unknown))}（只收 digest / 可选 pin_ops / 可选 feedback）")

    digest = data.get("digest")
    if not isinstance(digest, str) or not digest.strip():
        errors.append("digest 缺失或为空（每晚都要交完整的更新版全文）")
    else:
        n = estimate_tokens(digest.strip())
        allowed = int(max_tokens * TOKEN_SLACK)
        if n > allowed:
            errors.append(
                f"digest 约 {n} token，上限 {max_tokens}（校验宽限到 {allowed}），"
                f"超出 {n - allowed}——压到线内再交"
            )

    if "feedback" in data and data["feedback"] is not None and not isinstance(data["feedback"], str):
        errors.append("feedback 必须是字符串（没有可不填）")

    if "pin_ops" in data:
        errors.extend(_check_pin_ops(data["pin_ops"]))

    return errors


def summary(data: dict) -> str:
    """通过后的一行回执，让模型确认提交内容和它想的一致。"""
    digest = (data.get("digest") or "").strip()
    msg = f"digest 约 {estimate_tokens(digest)} token"
    pin_ops = data.get("pin_ops")
    if isinstance(pin_ops, list) and pin_ops:
        msg += f"，含 {len(pin_ops)} 条 pin_ops"
    raw_fb = data.get("feedback")
    if isinstance(raw_fb, str) and raw_fb.strip():
        msg += f"，附带 feedback（{len(raw_fb.strip())} 字）"
    return msg
