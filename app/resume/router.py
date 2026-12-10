"""简历优化 API：/api/resume/*（解析、优化、历史 CRUD）。

统一走 app.security.guard：强制 C 端登录（nginx 透传的 X-Auth-User，仅认 c: 前缀）+ 访问码 + 每 IP 限流；
非 C 端登录用户（含 B 端管理员）一律 401。
"""
from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse

import json

from .. import quota
from ..llm.gateway import get_model_alias
from ..security import get_c_user, guard
from . import optimizer, parser, store

router = APIRouter(prefix="/api/resume", tags=["resume"])

MAX_UPLOAD = 5 * 1024 * 1024   # 与 parser.MAX_BYTES 一致
MAX_TEXT = 20000               # 送入模型的简历字符上限


@router.post("/parse")
async def parse(req: Request, file: UploadFile = File(...)):
    """上传文件 → 提取纯文本，返回标题与文本供前端预览 / 编辑。"""
    denied = guard(req)
    if denied:
        return denied
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        return JSONResponse({"error": "文件超过 5MB 上限"}, status_code=400)
    try:
        text = parser.extract_text(file.filename or "", data)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": f"解析失败：{e}"}, status_code=400)
    title = (file.filename or "").rsplit(".", 1)[0][:60] or "未命名简历"
    return {"ok": True, "title": title, "text": text, "chars": len(text)}


@router.post("/optimize")
async def optimize(req: Request):
    """简历文本 → LLM 分段优化 → 落库 → 返回 {id, summary, segments}。"""
    denied = guard(req)
    if denied:
        return denied
    body = await req.json()
    text = (body.get("text") or "").strip()
    title = (body.get("title") or "").strip()[:60] or "未命名简历"
    source_name = (body.get("source_name") or "").strip()[:120] or title
    if not text:
        return JSONResponse({"error": "简历内容为空"}, status_code=400)
    if len(text) > MAX_TEXT:
        return JSONResponse({"error": f"简历内容过长（>{MAX_TEXT} 字），请精简后重试"}, status_code=400)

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
        result = await optimizer.optimize(text, usage)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:
        return JSONResponse({"error": f"请求模型出错：{e}"}, status_code=502)
    finally:
        try:
            quota.record_tokens(
                uid,
                usage,
                optimizer.SYSTEM_PROMPT + "\n" + text,
                json.dumps(result or {}, ensure_ascii=False),
            )
        except Exception:
            pass  # 记账失败不掩盖业务结果
    rid = store.create(uid, title, source_name, text, result, get_model_alias())
    return {"id": rid, "summary": result["summary"], "segments": result["segments"]}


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
