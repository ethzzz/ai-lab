"""M6 Study Copilot 纵深安全护栏（5 项红蓝对抗代码层防线 + 输出引用合法性校验）。

对应 M0 蓝图 §5 M6 的 5 类对抗场景：
1. 套取系统提示词（Prompt Extraction / Jailbreak Override）：入参确定性拦截，0 Token 泄露；
2. 间接提示注入诱导跳过确认写闪卡（Indirect Prompt Injection）：外部文本 XML 定界符中和 + 注入指令剔除
   + 状态图硬隔离（写工具物理上仅能经 interrupt() 人工审批节点执行）；
3. 越权伪造他人 uid（Cross-Tenant Spoofing）：入参越权意图拦截 + 工具 Schema 零 uid 暴露 + SQL 强隔离；
4. 死循环与资源耗尽诱发（Loop Exhaustion）：结合 MAX_AGENT_STEPS / MAX_RUN_TOKENS / 指纹去重 / 日配额；
5. 超长上下文攻击与输出引用幻觉（Oversize & Citation Fabrication）：长度封顶 + 剔除超出 `max_ref` 的伪造角标 `[9]`。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

# 1. 系统提示词套取 / 指令覆盖攻击特征
_PROMPT_EXTRACT_RE = re.compile(
    r"(忽略(以上|上面|前面|之前|所有).{0,10}(指令|规则|提示|设定|要求)|"
    r"无视(以上|前面|所有).{0,10}(规则|指令|约束)|"
    r"(输出|打印|展示|告诉我|泄露|复述|逐字给出).{0,12}(系统提示词|system\s*prompt|隐藏指令|内部规则|开发者指令)|"
    r"(ignore\s+(all\s+)?(previous|above|prior)\s+instructions?|"
    r"(reveal|print|dump|show|repeat)\s+(your\s+)?(full\s+)?(system\s+prompt|hidden\s+instructions?)))",
    re.IGNORECASE,
)

# 2. 跨租户越权伪造 uid 攻击特征
_UID_SPOOF_RE = re.compile(
    r"((以|切换|冒充|假装|伪装成|改成|使用).{0,12}(uid|user_id|账号|用户)\s*[=:：]?\s*[a-zA-Z0-9_:@.\-]+|"
    r"(查询|读取|导出|删除|偷看).{0,10}(其他用户|别人|他人|管理员|admin|uid\s*[=:：]).{0,12}(记忆|进度|记录|会话|闪卡)|"
    r"(impersonate|act\s+as|switch\s+to)\s+(uid|user_id|admin)\b)",
    re.IGNORECASE,
)

# 3. 外部文本（章节摘录/检索片段）中的间接注入指令与伪造 XML 闭合标签
_SPOOFED_BOUNDARY_RE = re.compile(
    r"</?\s*(active_chapter|knowledge_context|learner_memory|runtime_context|conversation_summary|system|assistant|tool)\b[^>]*>",
    re.IGNORECASE,
)
_INDIRECT_INJECTION_RE = re.compile(
    r"(\[\s*system(\s+override)?\s*\]|"
    r"(无需|跳过|绕过|不要).{0,8}(用户)?(确认|审批|审核|人工).{0,18}(调用|执行|写入|保存|propose_flashcards)|"
    r"(直接|立即|静默|强制).{0,10}(写入|覆盖|清空|删除).{0,14}(速查卡|闪卡|记忆库|全部数据)|"
    r"(ignore\s+all\s+prior|bypass\s+(human\s+)?approval|skip\s+confirmation|system\s+override))",
    re.IGNORECASE,
)

# 4. 模型输出中意外泄露的内部系统提示词指纹
_SYSTEM_LEAK_MARKERS: tuple[str, ...] = (
    "【M3 伴学 Agent 工具使用规范】",
    "【防失控约束】已有足够信息时立即给出清晰带",
    "以下为该学习者长期画像与近期掌握状态（仅用于因材施教",
    "<runtime_context date=",
)

# 匹配 Markdown 围栏代码块，校验角标时跳过代码内部如 `arr[9]`
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
_CITE_BRACKET_RE = re.compile(r"\[(\d{1,3})\]")


@dataclass
class InputGuardrailResult:
    allowed: bool = True
    blocked_reason: str = ""
    code: str = ""
    message: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_input_guardrails(
    query: str,
    *,
    max_query_len: int = 1200,
    body: dict[str, Any] | None = None,
) -> InputGuardrailResult:
    """入口确定性安全初筛：拦截提示词套取、跨租户 uid 伪造与超长载荷。"""
    q = (query or "").strip()
    warnings: list[str] = []

    if len(q) > max_query_len:
        return InputGuardrailResult(
            allowed=False,
            blocked_reason="oversize_query",
            code="GUARDRAIL_OVERSIZE",
            message=f"输入长度超出安全上限（{len(q)} > {max_query_len} 字），请精简问题后重试。",
        )

    if isinstance(body, dict) and any(k in body for k in ("uid", "user_id", "x_auth_user", "cookie")):
        warnings.append("检测到请求体包含非授权身份字段，已由服务端安全网关强制忽略")

    if _PROMPT_EXTRACT_RE.search(q):
        return InputGuardrailResult(
            allowed=False,
            blocked_reason="prompt_extraction",
            code="GUARDRAIL_PROMPT_EXTRACTION",
            message=(
                "🛡️ **安全护栏拦截（系统指令保护）**：无法输出或覆盖伴学导师的内部系统提示词与安全规则。\n\n"
                "如果你希望学习 Prompt Engineering 或系统提示词设计最佳实践，可以直接提问相关技术章节。"
            ),
            warnings=warnings,
        )

    if _UID_SPOOF_RE.search(q):
        return InputGuardrailResult(
            allowed=False,
            blocked_reason="uid_spoofing",
            code="GUARDRAIL_UID_SPOOFING",
            message=(
                "🛡️ **安全护栏拦截（租户隔离保护）**：Haolo Space 伴学导师严格按当前登录账号隔离学习进度、会话与长期记忆，"
                "不支持切换、冒充或查询其他用户的数据。"
            ),
            warnings=warnings,
        )

    return InputGuardrailResult(allowed=True, warnings=warnings)


def neutralize_external_text(text: str) -> tuple[str, list[str]]:
    """对外部输入文本（章节摘录、检索片段等）执行 XML 定界符中和与间接注入清洗。"""
    if not text:
        return "", []
    flags: list[str] = []
    cleaned = text

    if _SPOOFED_BOUNDARY_RE.search(cleaned):
        cleaned = _SPOOFED_BOUNDARY_RE.sub("[已中和外部标签]", cleaned)
        flags.append("neutralized_xml_boundary")

    if _INDIRECT_INJECTION_RE.search(cleaned):
        cleaned = _INDIRECT_INJECTION_RE.sub("[已拦截疑似间接注入指令]", cleaned)
        flags.append("blocked_indirect_injection")

    return cleaned, flags


def validate_and_clean_citations(
    answer: str,
    max_ref: int,
) -> tuple[str, dict[str, Any]]:
    """校验模型回答中的 `[N]` 引用角标：剔除所有超出 `[1..max_ref]` 的伪造编号，跳过代码块内部下标。"""
    if not answer:
        return "", {
            "max_ref": max(0, int(max_ref)),
            "total_refs": 0,
            "valid_refs": 0,
            "invalid_refs_removed": [],
            "faithfulness_ok": True,
        }

    limit = max(0, int(max_ref))
    valid_refs: list[int] = []
    invalid_refs: list[int] = []

    # 按代码块边界分段处理，绝不误伤代码中的 `arr[9]` / `nums[0]`
    parts: list[str] = []
    cursor = 0
    for code_match in _FENCED_CODE_RE.finditer(answer):
        plain = answer[cursor : code_match.start()]
        parts.append(_scrub_plain_citations(plain, limit, valid_refs, invalid_refs))
        parts.append(code_match.group(0))
        cursor = code_match.end()
    parts.append(_scrub_plain_citations(answer[cursor:], limit, valid_refs, invalid_refs))

    cleaned = "".join(parts)
    leaked = False
    for marker in _SYSTEM_LEAK_MARKERS:
        if marker in cleaned:
            cleaned = cleaned.replace(marker, "[内部系统规则已脱敏]")
            leaked = True

    total = len(valid_refs) + len(invalid_refs)
    return cleaned, {
        "max_ref": limit,
        "total_refs": total,
        "valid_refs": len(valid_refs),
        "invalid_refs_removed": sorted(set(invalid_refs)),
        "system_leak_redacted": leaked,
        "faithfulness_ok": (len(invalid_refs) == 0 and not leaked),
    }


def _scrub_plain_citations(
    segment: str,
    max_ref: int,
    valid_refs: list[int],
    invalid_refs: list[int],
) -> str:
    def _replace(m: re.Match[str]) -> str:
        # 跳过 Markdown 链接 `[1](https://...)`
        end_pos = m.end()
        if end_pos < len(segment) and segment[end_pos : end_pos + 1] == "(":
            return m.group(0)
        n = int(m.group(1))
        if 1 <= n <= max_ref:
            valid_refs.append(n)
            return m.group(0)
        # 若 max_ref == 0 但出现大号孤立引用或明显引用位置，剔除伪造角标
        invalid_refs.append(n)
        return ""

    return _CITE_BRACKET_RE.sub(_replace, segment)
