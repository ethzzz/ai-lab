"""命令获取 API：/api/cmdgen/*（自然语言 → 多系统命令、历史 CRUD）。

统一走 app.security.guard：强制 C 端登录（nginx 透传的 X-Auth-User，仅认 c: 前缀）+ 访问码 + 每 IP 限流；
非 C 端登录用户（含 B 端管理员）一律 401。
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import json

from .. import quota
from ..llm.gateway import get_model_alias
from ..security import get_c_user, guard
from . import generator, store

router = APIRouter(prefix="/api/cmdgen", tags=["cmdgen"])

MAX_TEXT = 1000   # 操作意图描述字符上限


@router.post("/generate")
async def generate(req: Request):
    """操作意图文本 → LLM 生成多系统命令 → 落库 → 返回 {id, intent, platforms}。"""
    denied = guard(req)
    if denied:
        return denied
    body = await req.json()
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "请输入要转换的操作描述"}, status_code=400)
    if len(text) > MAX_TEXT:
        return JSONResponse({"error": f"描述过长（>{MAX_TEXT} 字），请精简后重试"}, status_code=400)

    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要 C 端账号登录后使用"}, status_code=401)
    try:
        quota.reserve(uid)
    except quota.QuotaExceeded as e:
        return JSONResponse({"error": str(e)}, status_code=429)

    usage: dict = {}
    result = None
    try:
        result = await generator.generate(text, usage)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:
        return JSONResponse({"error": f"请求模型出错：{e}"}, status_code=502)
    finally:
        try:
            quota.record_tokens(
                uid,
                usage,
                generator.SYSTEM_PROMPT + "\n" + text,
                json.dumps(result or {}, ensure_ascii=False),
            )
        except Exception:
            pass  # 记账失败不掩盖业务结果
    rid = store.create(uid, text, result, get_model_alias())
    return {"id": rid, "intent": result["intent"], "platforms": result["platforms"]}


@router.get("/history")
async def history(req: Request):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    return {"items": store.list_items(uid)}


@router.get("/history/{rid}")
async def history_detail(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    item = store.get(rid, uid)
    if item is None:
        return JSONResponse({"error": "记录不存在"}, status_code=404)
    return item


@router.delete("/history/{rid}")
async def history_delete(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    store.delete(rid, uid)
    return {"ok": True}
