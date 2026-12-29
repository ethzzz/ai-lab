"""Agent 内置确定性工具注册表（安全沙箱：无任意代码执行、防 SSRF 私网探测）。"""
from __future__ import annotations

import ast
import base64
import hashlib
import html
import ipaddress
import json
import math
import operator
import re
import socket
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class AgentTool:
    name: str
    label: str
    category: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[[dict[str, Any], str], Awaitable[str] | str]

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_public_meta(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "category": self.category,
            "description": self.description,
            "parameters": self.parameters,
        }


# ==================== 1. 安全数学表达式计算器（AST 白名单，零 eval） ====================

_ALLOWED_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_ALLOWED_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_MATH_FUNCS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "ceil": math.ceil,
    "floor": math.floor,
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
}
_MATH_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}


def _eval_math_node(node: ast.AST, depth: int = 0) -> float | int:
    if depth > 40:
        raise ValueError("表达式嵌套过深")
    if isinstance(node, ast.Expression):
        return _eval_math_node(node.body, depth + 1)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in _MATH_CONSTS:
            return _MATH_CONSTS[node.id]
        raise ValueError(f"未知常量：{node.id}")
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BIN_OPS:
        left = _eval_math_node(node.left, depth + 1)
        right = _eval_math_node(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("指数过大（上限 1000）")
        return _ALLOWED_BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY_OPS:
        return _ALLOWED_UNARY_OPS[type(node.op)](_eval_math_node(node.operand, depth + 1))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fname = node.func.id
        if fname not in _MATH_FUNCS:
            raise ValueError(f"不支持的函数：{fname}")
        args = [_eval_math_node(a, depth + 1) for a in node.args]
        return _MATH_FUNCS[fname](*args)
    raise ValueError(f"不支持的语法节点：{type(node).__name__}")


def _tool_calc_math(args: dict[str, Any], _uid: str) -> str:
    expr = str(args.get("expression") or "").strip()
    if not expr or len(expr) > 300:
        raise ValueError("请提供长度不超过 300 字符的数学表达式")
    tree = ast.parse(expr, mode="eval")
    val = _eval_math_node(tree)
    precision = args.get("precision")
    if isinstance(precision, int) and 0 <= precision <= 12 and isinstance(val, float):
        formatted: float | int = round(val, precision)
    else:
        formatted = val
    return json.dumps({"expression": expr, "result": formatted}, ensure_ascii=False)


# ==================== 2. 时间与日期推算 ====================

def _parse_dt(raw: str, tz: ZoneInfo) -> datetime:
    s = raw.strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        ts = float(s)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=tz)
    s_norm = s.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s_norm)
    return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)


def _tool_datetime_calc(args: dict[str, Any], _uid: str) -> str:
    tz_name = str(args.get("timezone") or "Asia/Shanghai").strip()
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone(timedelta(hours=8))
        tz_name = "UTC+08:00"

    action = str(args.get("action") or "now").strip()
    now = datetime.now(tz)
    weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    if action == "now":
        return json.dumps(
            {
                "timezone": tz_name,
                "iso": now.isoformat(timespec="seconds"),
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M:%S"),
                "weekday": weekdays[now.weekday()],
                "unix_sec": int(now.timestamp()),
            },
            ensure_ascii=False,
        )
    if action == "diff":
        start = _parse_dt(str(args.get("start") or ""), tz)
        end_raw = str(args.get("end") or "").strip()
        end = _parse_dt(end_raw, tz) if end_raw else now
        delta = end - start
        total_sec = delta.total_seconds()
        return json.dumps(
            {
                "start": start.isoformat(timespec="seconds"),
                "end": end.isoformat(timespec="seconds"),
                "days": round(total_sec / 86400, 4),
                "whole_days": delta.days,
                "hours": round(total_sec / 3600, 2),
                "seconds": int(total_sec),
            },
            ensure_ascii=False,
        )
    if action == "shift":
        base_raw = str(args.get("start") or "").strip()
        base = _parse_dt(base_raw, tz) if base_raw else now
        days = float(args.get("days") or 0)
        hours = float(args.get("hours") or 0)
        shifted = base + timedelta(days=days, hours=hours)
        return json.dumps(
            {
                "base": base.isoformat(timespec="seconds"),
                "target": shifted.isoformat(timespec="seconds"),
                "target_date": shifted.strftime("%Y-%m-%d"),
                "weekday": weekdays[shifted.weekday()],
                "unix_sec": int(shifted.timestamp()),
            },
            ensure_ascii=False,
        )
    raise ValueError("action 仅支持 now / diff / shift")


# ==================== 3. NoteLab 博客文章检索 ====================

def _load_blog_rss_xml() -> str:
    local_rss = Path("/var/www/blog/rss.xml")
    if local_rss.is_file():
        return local_rss.read_text(encoding="utf-8", errors="replace")
    req = urllib.request.Request(
        "https://haolo.cloud/blog/rss.xml",
        headers={"User-Agent": "NoteLab-Agent/1.0"},
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        return resp.read(512_000).decode("utf-8", errors="replace")


def _tool_blog_search(args: dict[str, Any], _uid: str) -> str:
    query = str(args.get("query") or "").strip().lower()
    limit = max(1, min(int(args.get("limit") or 5), 12))
    xml_text = _load_blog_rss_xml()
    root = ET.fromstring(xml_text)
    items = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = re.sub(r"<[^>]+>", "", html.unescape(it.findtext("description") or "")).strip()
        pub = (it.findtext("pubDate") or "").strip()
        hay = f"{title} {desc}".lower()
        if query and query not in hay:
            continue
        items.append(
            {
                "title": title,
                "url": link,
                "pub_date": pub,
                "summary": desc[:160],
            }
        )
        if len(items) >= limit:
            break
    return json.dumps({"query": query or "(最新文章)", "count": len(items), "articles": items}, ensure_ascii=False)


# ==================== 4. NoteLab 站点与当前账号配额查询 ====================

def _tool_notelab_status(args: dict[str, Any], uid: str) -> str:
    from .. import quota

    scope = str(args.get("scope") or "all").strip()
    out: dict[str, Any] = {}
    if scope in ("all", "quota"):
        out["ai_lab_quota"] = quota.status(uid)
    if scope in ("all", "games"):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8001/api/c/game/access", timeout=4) as r:
                out["game_access"] = json.loads(r.read(65536).decode("utf-8"))
        except Exception as e:
            out["game_access_note"] = f"本机后端未响应（{e}）"
    if scope in ("all", "learning"):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8001/api/learning/public", timeout=4) as r:
                raw = json.loads(r.read(262144).decode("utf-8"))
                tracks = raw.get("tracks") if isinstance(raw, dict) else []
                out["learning_tracks"] = [
                    {"code": t.get("code"), "name": t.get("name"), "runner": t.get("runner")}
                    for t in (tracks or [])[:12]
                    if isinstance(t, dict)
                ]
        except Exception as e:
            out["learning_note"] = f"本机后端未响应（{e}）"
    return json.dumps(out, ensure_ascii=False)


# ==================== 5. 文本精确统计、哈希指纹与正则提取 ====================

def _tool_text_inspector(args: dict[str, Any], _uid: str) -> str:
    text = str(args.get("text") or "")
    if len(text) > 20_000:
        raise ValueError("text 长度不能超过 20000 字符")
    op = str(args.get("operation") or "stats").strip()
    data = text.encode("utf-8")

    if op == "stats":
        cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
        words = len(re.findall(r"[A-Za-z0-9_]+", text))
        return json.dumps(
            {
                "chars_total": len(text),
                "chars_no_space": len(re.sub(r"\s+", "", text)),
                "cjk_chars": cjk,
                "ascii_words": words,
                "lines": text.count("\n") + (1 if text else 0),
                "utf8_bytes": len(data),
            },
            ensure_ascii=False,
        )
    if op == "hash":
        return json.dumps(
            {
                "md5": hashlib.md5(data).hexdigest(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "base64": base64.b64encode(data[:512]).decode("ascii"),
            },
            ensure_ascii=False,
        )
    if op == "regex":
        pattern = str(args.get("pattern") or "")
        if not pattern or len(pattern) > 200:
            raise ValueError("operation=regex 时需提供 pattern（<=200 字符）")
        matches = re.findall(pattern, text)[:30]
        return json.dumps({"pattern": pattern, "count": len(matches), "matches": matches}, ensure_ascii=False)
    raise ValueError("operation 仅支持 stats / hash / regex")


# ==================== 6. 公网网页标题与状态探针（严格防 SSRF） ====================

def _assert_public_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http / https URL")
    host = parsed.hostname
    if not host:
        raise ValueError("URL 缺少主机名")
    infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    for info in infos:
        ip_str = info[4][0]
        ip = ipaddress.ip_address(ip_str)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError(f"安全护栏拦截：禁止访问内网或保留地址（{host} -> {ip_str}）")
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tool_http_probe(args: dict[str, Any], _uid: str) -> str:
    url = str(args.get("url") or "").strip()
    _assert_public_url(url)
    t0 = time.perf_counter()
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "NoteLab-AgentProbe/1.0", "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"},
    )
    with opener.open(req, timeout=6) as resp:
        raw = resp.read(49_152)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        ctype = resp.headers.get("Content-Type", "")
        text = raw.decode("utf-8", errors="replace")
        title_m = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        desc_m = re.search(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
            text,
            re.IGNORECASE | re.DOTALL,
        )
        title = html.unescape(re.sub(r"\s+", " ", title_m.group(1)).strip())[:140] if title_m else ""
        desc = html.unescape(re.sub(r"\s+", " ", desc_m.group(1)).strip())[:240] if desc_m else ""
        snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:320]
        return json.dumps(
            {
                "url": resp.geturl(),
                "status": resp.status,
                "elapsed_ms": elapsed_ms,
                "content_type": ctype,
                "title": title,
                "description": desc,
                "snippet": snippet,
            },
            ensure_ascii=False,
        )


# ==================== 工具注册清单 ====================

TOOLS: list[AgentTool] = [
    AgentTool(
        name="calc_math",
        label="🧮 科学计算",
        category="compute",
        description="精确计算数学与科学表达式（支持 +-*/%**//，sqrt/sin/cos/log/log2/log10/exp/ceil/floor/round/abs 与常量 pi/e）。凡涉及算术、复利、Token 费用、百分比必须调用此工具，禁止心算。",
        parameters={
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "数学表达式，如 '(1280 * 0.002 + 450 * 0.008) * 30'"},
                "precision": {"type": "integer", "description": "可选：保留小数位数（0-12）"},
            },
            "required": ["expression"],
        },
        fn=_tool_calc_math,
    ),
    AgentTool(
        name="datetime_calc",
        label="🕒 时间推算",
        category="compute",
        description="获取当前精确时间、计算两个日期之间的精确天/小时差（diff），或推算未来/过去 N 天后的日期与星期（shift）。",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["now", "diff", "shift"], "description": "操作类型"},
                "start": {"type": "string", "description": "ISO 日期时间（如 2026-09-30）或 Unix 秒级时间戳；shift 留空默认当前时间"},
                "end": {"type": "string", "description": "diff 结束日期，留空默认当前时间"},
                "days": {"type": "number", "description": "shift 偏移天数（可为负数）"},
                "hours": {"type": "number", "description": "shift 偏移小时数"},
                "timezone": {"type": "string", "description": "IANA 时区名，默认 Asia/Shanghai"},
            },
            "required": ["action"],
        },
        fn=_tool_datetime_calc,
    ),
    AgentTool(
        name="notelab_blog_search",
        label="📚 博客检索",
        category="notelab",
        description="检索 Haolo Space 站内技术博客文章列表（支持按关键词搜索或拉取最新发表的文章标题、链接、摘要与发布时间）。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词；留空则返回最新发布的文章"},
                "limit": {"type": "integer", "description": "返回条数（1-12，默认 5）"},
            },
        },
        fn=_tool_blog_search,
    ),
    AgentTool(
        name="notelab_public_status",
        label="🛰️ 站点与额度",
        category="notelab",
        description="查询当前用户在 AI Lab 的今日剩余对话/Token 额度、Haolo Space 开放的编程语言学习轨道与游戏中心访问状态。",
        parameters={
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["all", "quota", "games", "learning"],
                    "description": "查询范围，默认 all",
                }
            },
        },
        fn=_tool_notelab_status,
    ),
    AgentTool(
        name="text_inspector",
        label="🔍 文本与指纹",
        category="compute",
        description="对文本做确定性字数/中文字数/UTF-8 字节统计（stats）、计算 MD5/SHA256/Base64 指纹（hash），或运行正则表达式提取匹配项（regex）。",
        parameters={
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["stats", "hash", "regex"], "description": "操作类型"},
                "text": {"type": "string", "description": "待分析文本"},
                "pattern": {"type": "string", "description": "operation=regex 时的正则表达式"},
            },
            "required": ["operation", "text"],
        },
        fn=_tool_text_inspector,
    ),
    AgentTool(
        name="http_head_probe",
        label="🌐 网页探针",
        category="network",
        description="访问公开的 http/https 网址，测量真实响应延迟、HTTP 状态码，并提取网页 <title>、description 与正文摘要（自动拦截内网地址）。",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "公开网页完整 URL（https://...）"},
            },
            "required": ["url"],
        },
        fn=_tool_http_probe,
    ),
]

TOOL_MAP: dict[str, AgentTool] = {t.name: t for t in TOOLS}

PRESET_TASKS: list[dict[str, str]] = [
    {
        "title": "📚 博客盘点 + 字数指纹 + 日期推算",
        "prompt": "帮我检索 Haolo Space 博客最新发布的 3 篇文章，挑出最新那一篇统计标题的精确字符数与 SHA256 指纹，并结合当前北京时间算一下它的发布日期距今天过去了多少天。",
    },
    {
        "title": "🛰️ 额度核算 + 模型调用成本测算",
        "prompt": "先查询我今天在 AI Lab 的剩余对话次数和剩余 Token 额度；假设每次 Agent 任务平均消耗 1850 个输入 Token（¥0.002/千）和 620 个输出 Token（¥0.008/千），帮我精确算出剩余 Token 还能跑多少次完整任务，以及跑满 30 天大约花费多少元。",
    },
    {
        "title": "🌐 站点巡检 + 延迟对比报告",
        "prompt": "用网页探针检测 https://haolo.cloud 与 https://mirrorspeed.com 两个站点的响应状态码、延迟和网页标题，算一下两者的响应延迟相差多少倍，整理成一份简明对比小结。",
    },
    {
        "title": "🔍 工程排期 + 正则抽取演练",
        "prompt": "提取这段配置日志里的所有版本号与端口号：`service=gateway-api:8001 ver=3.4.5, web=portal-core:3010 ver=16.2.12, ai=ai-lab:8002 ver=0.4.0`；同时从今天起往后推算 45 天是哪一天、星期几，作为下一阶段里程碑截止日。",
    },
]
