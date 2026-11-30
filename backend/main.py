from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import date as date_cls, timedelta
from uuid import uuid4

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from backend.db import (
    get_settings, save_settings,
    list_drafts, delete_draft,
    claim_job_retry, create_job, update_job, list_jobs, recover_stale_jobs, delete_job, save_failed_job_as_draft,
    upsert_proposal, list_proposals, proposal_memo_names,
    set_proposal_status, get_proposal,
)
from backend.llm import split_and_polish, merge_rewrite, classify_memo, list_models
from backend.memos import Memos, connect_memos, memo_date
from backend.ws import manager

@asynccontextmanager
async def lifespan(app: FastAPI):
    recover_stale_jobs()
    yield

app = FastAPI(lifespan=lifespan)
_root = os.path.join(os.path.dirname(__file__), "..")
templates = Jinja2Templates(directory=os.path.join(_root, "frontend", "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(_root, "frontend", "static")), name="static")

MISSING_WINDOW_DAYS = 30
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# asyncio.create_task 的任务必须保持引用，否则可能被垃圾回收中途杀掉
_background_tasks: set = set()
_memo_write_lock = asyncio.Lock()


def spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _jobs_payload() -> dict:
    items = list_jobs()
    for it in items:
        it["result"] = json.loads(it["result"]) if it["result"] else []
        plan = it.pop("plan")
        entries = json.loads(plan)["entries"] if plan else []
        it["planned_dates"] = [entry["date"] for entry in entries]
        if it["retryable"]:
            it["unpublished"] = [{"date": entry["date"], "text": entry["text"]}
                                 for entry in entries[len(it["result"]):]]
    return {"type": "jobs", "jobs": items}


def _scan_payload() -> dict:
    items = []
    for p in list_proposals("proposed"):
        prop = json.loads(p["proposal"])
        items.append({
            "id": p["id"], "memo_name": p["memo_name"],
            "content": p["content"], **prop,
        })
    return {"type": "scan", "scan": dict(_scan_state), "proposals": items}


async def notify_jobs():
    await manager.broadcast(_jobs_payload())


async def notify_scan():
    await manager.broadcast(_scan_payload())

PASSWORD = os.environ.get("MURMUR_PASSWORD", "")
COOKIE_NAME = "murmur_auth"


def _auth_token() -> str:
    return hashlib.sha256(f"murmur:{PASSWORD}".encode()).hexdigest()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if PASSWORD and path != "/login" and not path.startswith("/static"):
        if request.cookies.get(COOKIE_NAME) != _auth_token():
            if path.startswith("/api/"):
                return JSONResponse({"ok": False, "error": "未登录"}, status_code=401)
            return RedirectResponse("/login")
    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})


@app.post("/login")
async def login(request: Request, password: str = Form("")):
    if password != PASSWORD:
        return templates.TemplateResponse("login.html", {"request": request, "error": "密码不对"})
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE_NAME, _auth_token(), max_age=90 * 24 * 3600, httponly=True)
    return resp


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """页面通过 WebSocket 接收任务和扫描状态推送（HTTP 中间件不覆盖 WS，需自行鉴权）。"""
    if PASSWORD and ws.cookies.get(COOKIE_NAME) != _auth_token():
        await ws.close(code=4401)
        return
    await manager.connect(ws)
    try:
        await ws.send_json(_jobs_payload())
        await ws.send_json(_scan_payload())
        while True:
            await ws.receive_text()  # 保持连接，客户端不主动发消息
    except (WebSocketDisconnect, RuntimeError):
        manager.disconnect(ws)


def _config_error(cfg: dict, *, needs_llm: bool = True) -> str | None:
    required = ["memos_url", "memos_token"]
    if needs_llm:
        required.append("llm_url")
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        return f"请先在设置页填写：{', '.join(missing)}"
    return None


def _with_header(polished: str, d: str, tag: str) -> str:
    weekday = WEEKDAYS[date_cls.fromisoformat(d).weekday()]
    return f"{d} {weekday}\n\n{polished}\n\n#{tag}"


def _strip_header(content: str, tag: str) -> str:
    """去掉 _with_header 加上的日期抬头和结尾标签，返回纯正文供编辑。"""
    body = content.strip()
    first, _, rest = body.partition("\n")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+周[一二三四五六日天]", first.strip()):
        body = rest.strip()
    suffix = f"#{tag}"
    if body.rstrip().endswith(suffix):
        body = body.rstrip()[: -len(suffix)].rstrip()
    return body


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request, "today": str(date_cls.today())})


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    cfg = get_settings()
    return templates.TemplateResponse("settings.html", {"request": request, "cfg": cfg})


@app.post("/settings")
async def save_settings_post(
    request: Request,
    memos_url: str = Form(""),
    memos_token: str = Form(""),
    llm_url: str = Form(""),
    llm_api_key: str = Form(""),
    llm_model: str = Form(""),
    prompt: str = Form(""),
    diary_tag: str = Form("日记"),
    glossary: str = Form(""),
    organize_model: str = Form(""),
    llm_think: str = Form(""),
):
    existing = get_settings()
    save_settings({
        "memos_url": memos_url,
        "memos_token": memos_token or existing.get("memos_token", ""),
        "llm_url": llm_url,
        "llm_api_key": llm_api_key or existing.get("llm_api_key", ""),
        "llm_model": llm_model,
        "prompt": prompt,
        "diary_tag": diary_tag.strip().lstrip("#") or "日记",
        "glossary": glossary,
        "organize_model": organize_model.strip(),
        "llm_think": "1" if llm_think == "1" else "0",
    })
    cfg = get_settings()
    return templates.TemplateResponse("settings.html", {"request": request, "cfg": cfg, "saved": True})


@app.get("/api/status")
async def status():
    cfg = get_settings()
    if err := _config_error(cfg, needs_llm=False):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    today = date_cls.today()
    since = today - timedelta(days=MISSING_WINDOW_DAYS - 1)
    try:
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as memos:
            latest, written = await memos.written_dates(cfg["diary_tag"], since, today)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"读取 Memos 失败：{e}"}, status_code=500)

    missing = []
    for i in range(MISSING_WINDOW_DAYS - 1, -1, -1):
        d = today - timedelta(days=i)
        if str(d) not in written:
            missing.append(str(d))
    return JSONResponse({
        "ok": True,
        "last_date": latest,
        "missing_days": missing,
        "today": str(today),
        "since": str(since),
    })


async def run_job(job_id: int, content: str, ui_date: str, plan: dict | None = None, results: list | None = None):
    """持久化每天的发布结果，重试时从第一项未完成的记录继续。"""
    results = results or []
    update_job(job_id, "processing", result=json.dumps(results, ensure_ascii=False))
    await notify_jobs()
    cfg = get_settings()
    tag = cfg["diary_tag"]
    model = cfg.get("llm_model") or "gpt-4o-mini"
    llm_args = dict(
        prompt_template=cfg["prompt"], url=cfg["llm_url"],
        api_key=cfg["llm_api_key"], model=model, glossary=cfg.get("glossary", ""),
        think=cfg.get("llm_think") == "1",
    )
    if plan is None:
        try:
            entries = await split_and_polish(content=content, default_date=ui_date, **llm_args)
        except Exception as e:
            save_failed_job_as_draft(job_id, f"AI 整理失败：{e}（原文已转入草稿）")
            await notify_jobs()
            return
        plan = {"url": cfg["memos_url"].rstrip("/"), "tag": tag, "entries": entries}
        update_job(job_id, "processing", plan=json.dumps(plan, ensure_ascii=False))
        await notify_jobs()

    try:
        if cfg["memos_url"].rstrip("/") != plan["url"]:
            raise ValueError("Memos 地址已更改，请恢复原地址后继续发布")
        tag = plan["tag"]
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as memos:
            if plan.setdefault("owner", memos.owner) != memos.owner:
                raise ValueError("Memos 账号已更改，请使用原账号继续发布")
            for entry in plan["entries"][len(results):]:
                d, text = entry["date"], entry["text"]
                async with _memo_write_lock:
                    write = entry.get("write")
                    latest = await memos.get_memo(write["name"]) if write else None
                    # Another submission may have published this day while this job was paused.
                    if write is None or ("previous" not in write and latest is None):
                        matches = await memos.diaries_for_day(tag, d)
                        if len(matches) > 1:
                            raise ValueError(f"{d} 已有多条日记，请先在 Memos 中处理重复记录")
                        if matches:
                            existing = matches[0]
                            merged = await merge_rewrite(old=_strip_header(existing["content"], tag),
                                                         new=text, date=d, **llm_args)
                            write = {"name": existing["name"], "previous": existing["content"], "text": merged}
                            latest = await memos.get_memo(existing["name"])
                        elif write is None:
                            write = {"name": f"memos/{uuid4().hex}", "text": text}
                        entry["write"] = write
                        update_job(job_id, "processing", result=json.dumps(results, ensure_ascii=False),
                                   plan=json.dumps(plan, ensure_ascii=False))

                    name = write["name"]
                    body = _with_header(write["text"], d, tag)
                    if "previous" in write:
                        action = "merged"
                        if latest is None or latest["content"] not in (write["previous"], body):
                            raise ValueError(f"{d} 的日记已在 Memos 中改动，合并已暂停")
                        correct_day = d if memo_date(latest) != date_cls.fromisoformat(d) else None
                        if latest["content"] != body or correct_day:
                            await memos.update_memo(name, body, correct_day)
                    else:
                        action = "created"
                        if latest is None:
                            await memos.create_memo(body, d, name.removeprefix("memos/"))
                    results.append({"date": d, "action": action, "text": write["text"]})
                    update_job(job_id, "processing", result=json.dumps(results, ensure_ascii=False))
                await notify_jobs()
    except Exception as e:
        update_job(job_id, "error", result=json.dumps(results, ensure_ascii=False),
                   error=str(e))
        await notify_jobs()
        return

    update_job(job_id, "done", result=json.dumps(results, ensure_ascii=False))
    await notify_jobs()


@app.post("/api/submit")
async def submit(request: Request):
    body = await request.json()
    content = (body.get("content") or "").strip()
    ui_date = body.get("date") or str(date_cls.today())
    if not content:
        return JSONResponse({"ok": False, "error": "内容不能为空"}, status_code=400)
    try:
        ui_date = date_cls.fromisoformat(ui_date).isoformat()
        draft_id = int(body["draft_id"]) if body.get("draft_id") is not None else None
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "error": "日期或草稿无效"}, status_code=400)
    cfg = get_settings()
    if err := _config_error(cfg):
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    try:
        job_id = create_job(content, ui_date, draft_id)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    spawn(run_job(job_id, content, ui_date))
    await notify_jobs()
    return JSONResponse({"ok": True, "job_id": job_id})


@app.get("/api/jobs")
async def jobs():
    return JSONResponse({"ok": True, "jobs": _jobs_payload()["jobs"]})


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: int):
    if err := _config_error(get_settings()):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    job = claim_job_retry(job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "这项任务已经在处理或无法继续"}, status_code=409)
    spawn(run_job(job_id, job["content"], job["date"], json.loads(job["plan"]),
                  json.loads(job["result"] or "[]")))
    await notify_jobs()
    return JSONResponse({"ok": True})


@app.post("/api/jobs/delete")
async def jobs_delete(request: Request):
    body = await request.json()
    delete_job(int(body.get("id", 0)))
    await notify_jobs()
    return JSONResponse({"ok": True})


@app.get("/api/drafts")
async def drafts():
    return JSONResponse({"ok": True, "drafts": list_drafts()})


@app.post("/api/drafts/delete")
async def drafts_delete(request: Request):
    body = await request.json()
    delete_draft(int(body.get("id", 0)))
    return JSONResponse({"ok": True})


HISTORY_DAYS = 30


@app.get("/history", response_class=HTMLResponse)
async def history_page(request: Request):
    return templates.TemplateResponse("history.html", {"request": request})


@app.get("/api/history")
async def history():
    """最近 HISTORY_DAYS 天的日记（去掉日期抬头和标签的纯正文），按日期倒序。"""
    cfg = get_settings()
    if err := _config_error(cfg, needs_llm=False):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    try:
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as memos:
            diary = await memos.list_diary(cfg["diary_tag"])
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"读取 Memos 失败：{e}"}, status_code=500)
    cutoff = str(date_cls.today() - timedelta(days=HISTORY_DAYS - 1))
    tag = cfg["diary_tag"]
    items = [
        {"name": d["name"], "date": d["date"],
         "weekday": WEEKDAYS[date_cls.fromisoformat(d["date"]).weekday()],
         "text": _strip_header(d["content"], tag)}
        for d in diary if d["date"] >= cutoff
    ]
    return JSONResponse({"ok": True, "items": items})


@app.post("/api/history/update")
async def history_update(request: Request):
    """编辑某天的日记正文。日期抬头和标签由服务端重新生成。"""
    body = await request.json()
    name = (body.get("name") or "").strip()
    d = (body.get("date") or "").strip()
    text = (body.get("text") or "").strip()
    if not name or not text:
        return JSONResponse({"ok": False, "error": "参数不完整"}, status_code=400)
    try:
        d = date_cls.fromisoformat(d).isoformat()
    except ValueError:
        return JSONResponse({"ok": False, "error": "日期格式不对"}, status_code=400)
    cfg = get_settings()
    if err := _config_error(cfg, needs_llm=False):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    tag = cfg["diary_tag"]
    try:
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as memos, _memo_write_lock:
            current = await memos.get_memo(name)
            if current is None or tag not in current.get("tags", []):
                return JSONResponse({"ok": False, "error": "找不到这条日记"}, status_code=404)
            if body.get("original") != _strip_header(current["content"], tag).replace("\r\n", "\n"):
                return JSONResponse({"ok": False, "error": "日记内容已经更新，请刷新后重新编辑"}, status_code=409)
            await memos.update_memo(name, _with_header(text, d, tag))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"保存失败：{e}"}, status_code=500)
    return JSONResponse({"ok": True})


SCAN_BATCH = 10
_scan_state = {"running": False, "done": 0, "total": 0, "remaining": 0, "error": None, "stop": False}


@app.get("/organize", response_class=HTMLResponse)
async def organize_page(request: Request):
    return templates.TemplateResponse("organize.html", {"request": request})


async def run_scan(batch: list, cfg: dict, existing_tags: str):
    """后台逐条分类，结果写入提议表。可被 stop 标志中断。"""
    model = cfg.get("organize_model") or cfg.get("llm_model") or "gpt-4o-mini"
    try:
        for m in batch:
            if _scan_state["stop"]:
                break
            day = memo_date(m)
            created = day.isoformat() if day else ""
            result = await classify_memo(
                content=m["content"], created=created, existing_tags=existing_tags,
                url=cfg["llm_url"], api_key=cfg["llm_api_key"], model=model,
                think=cfg.get("llm_think") == "1",
            )
            result = _date_prefix_fallback(result, m["content"], created)
            result["current_date"] = created
            upsert_proposal(m["name"], m["content"], json.dumps(result, ensure_ascii=False))
            _scan_state["done"] += 1
            _scan_state["remaining"] = max(0, _scan_state["remaining"] - 1)
            await notify_scan()
    except Exception as e:
        _scan_state["error"] = str(e)
    finally:
        _scan_state["running"] = False
        _scan_state["stop"] = False
        await notify_scan()


def _collect_tags(memos: list) -> str:
    """统计全部 memo 里出现过的标签，按频次取前 30 个。"""
    from collections import Counter
    counter = Counter()
    for m in memos:
        counter.update(m.get("tags", []))
    return "、".join(t for t, _ in counter.most_common(30))


_DATE_PREFIX = None


def _date_prefix_fallback(result: dict, content: str, created: str) -> dict:
    """确定性兜底：以「X月X日」开头的记录必为日记，不依赖 AI 判断。"""
    global _DATE_PREFIX
    if _DATE_PREFIX is None:
        _DATE_PREFIX = re.compile(r"^\s*(\d{1,2})月(\d{1,2})[日号]")
    m = _DATE_PREFIX.match(content)
    if not m or result["type"] == "diary":
        return result
    result["type"] = "diary"
    result["tags"] = []
    if not result["entries"]:
        year = created[:4] if created[:4].isdigit() else str(date_cls.today().year)
        d = f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        text = re.sub(
            r"^\s*\d{1,2}月\d{1,2}[日号][，,。.\s]*(周[一二三四五六日天]|星期[一二三四五六日天])?[，,。.\s]*",
            "", content,
        ).strip()
        result["entries"] = [{"date": d, "text": text or content}]
    return result


@app.post("/api/organize/scan")
async def organize_scan(request: Request):
    """扫描旧 memo 交给 AI 分类。continuous=true 时连续扫完全部，否则只扫一批。"""
    if _scan_state["running"]:
        return JSONResponse({"ok": False, "error": "正在扫描中"}, status_code=409)
    try:
        body = await request.json()
    except Exception:
        body = {}
    continuous = bool(body.get("continuous"))
    cfg = get_settings()
    if err := _config_error(cfg):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    try:
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as client:
            memos = [memo async for memo in client.list_memos()]
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"读取 Memos 失败：{e}"}, status_code=500)

    seen = proposal_memo_names()
    if _scan_state["running"]:
        return JSONResponse({"ok": False, "error": "正在扫描中"}, status_code=409)
    tags = {cfg["diary_tag"], "笔记", "密码"}
    candidates = [
        m for m in memos
        if m["name"] not in seen and tags.isdisjoint(m.get("tags", []))
    ]
    if not candidates:
        return JSONResponse({"ok": True, "started": 0, "remaining": 0, "message": "没有需要整理的旧记录了"})

    batch = candidates if continuous else candidates[:SCAN_BATCH]
    _scan_state.update({"running": True, "done": 0, "total": len(batch),
                        "remaining": len(candidates) - len(batch), "error": None, "stop": False})
    spawn(run_scan(batch, cfg, _collect_tags(memos)))
    await notify_scan()
    return JSONResponse({"ok": True, "started": len(batch), "remaining": len(candidates) - len(batch)})


@app.post("/api/organize/stop")
async def organize_stop():
    if _scan_state["running"]:
        _scan_state["stop"] = True
    return JSONResponse({"ok": True})


@app.get("/api/organize/list")
async def organize_list():
    items = []
    for p in list_proposals("proposed"):
        prop = json.loads(p["proposal"])
        items.append({
            "id": p["id"], "memo_name": p["memo_name"],
            "content": p["content"], **prop,
        })
    return JSONResponse({"ok": True, "scan": _scan_state, "proposals": items})


@app.post("/api/organize/apply")
async def organize_apply(request: Request):
    """应用用户勾选确认的提议。"""
    body = await request.json()
    items = body.get("items") or []
    cfg = get_settings()
    if err := _config_error(cfg, needs_llm=False):
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    tag_diary = cfg["diary_tag"]

    applied, errors, all_terms = [], [], []
    try:
        async with connect_memos(cfg["memos_url"], cfg["memos_token"]) as memos:
            for item in items:
                async with _memo_write_lock:
                    p = get_proposal(int(item["id"]))
                    if not p or p["status"] != "proposed":
                        continue
                    try:
                        if await apply_proposal(memos, p, item, tag_diary):
                            applied.append(p["id"])
                            all_terms.extend(item.get("terms") or [])
                    except Exception as e:
                        errors.append(f"#{p['id']}: {e}")
    except Exception as e:
        errors.append(f"连接 Memos 失败：{e}")

    new_terms = []
    if all_terms:
        glossary = cfg.get("glossary", "")
        existing = {line.strip() for line in glossary.splitlines() if line.strip()}
        new_terms = [t for t in dict.fromkeys(all_terms) if t not in existing]
        if new_terms:
            save_settings({"glossary": (glossary.strip() + "\n" if glossary.strip() else "") + "\n".join(new_terms)})

    await notify_scan()
    return JSONResponse({"ok": not errors, "applied": len(applied),
                         "errors": errors, "terms_added": len(new_terms)})


async def apply_proposal(memos: Memos, proposal: dict, item: dict, diary_tag: str) -> bool:
    proposal_id, name, original = proposal["id"], proposal["memo_name"], proposal["content"]
    kind = item.get("type")
    day = None
    extra = []
    if kind == "diary":
        entries = [(e.get("date"), (e.get("text") or "").strip()) for e in item.get("entries", [])]
        entries = [(d, text) for d, text in entries if text]
        if not entries:
            raise ValueError("没有可用的整理内容")
        day, text = entries[0]
        day = date_cls.fromisoformat(day).isoformat() if day else None
        content = _with_header(text, day, diary_tag) if day else f"{text}\n\n#{diary_tag}"
        for d, text in entries[1:]:
            if not d:
                raise ValueError("拆出的日记需要填写日期")
            d = date_cls.fromisoformat(d).isoformat()
            extra.append((d, _with_header(text, d, diary_tag)))
        days = ([day] if day else []) + [d for d, _ in extra]
        if len(set(days)) != len(days):
            raise ValueError("同一天拆出了多条日记，请合并内容后再应用")
    elif kind in ("note", "password"):
        umbrella = "密码" if kind == "password" else "笔记"
        tags = dict.fromkeys([umbrella] + [t.strip().lstrip("#") for t in item.get("tags", [])])
        content = f"{original.rstrip()}\n\n" + " ".join(f"#{t}" for t in tags if t)
    else:
        set_proposal_status(proposal_id, "skipped")
        return False

    current = await memos.get_memo(name)
    if current is None or current["content"] not in (original, content):
        set_proposal_status(proposal_id, "stale")
        raise ValueError("原文已改动或删除，请重新扫描")

    # 先发布拆出的部分。中断后按固定 ID 找回已发布的条目，原文在各段均保存后才替换。
    for d, text in extra:
        memo_id = hashlib.sha256(f"murmur-organize:{name}:{d}".encode()).hexdigest()[:32]
        saved = await memos.get_memo(f"memos/{memo_id}")
        if saved is None:
            await memos.create_memo(text, d, memo_id)
        elif saved["content"] != text:
            raise ValueError(f"{d} 已拆出的日记内容不同，请在 Memos 中核对后再应用")
    if extra:
        current = await memos.get_memo(name)
        if current is None or current["content"] not in (original, content):
            set_proposal_status(proposal_id, "stale")
            raise ValueError("拆分期间原文已改动，请核对已拆出的日记并重新扫描")
    if current["content"] != content or (day and memo_date(current) != date_cls.fromisoformat(day)):
        await memos.update_memo(name, content, day)
    set_proposal_status(proposal_id, "applied")
    return True


@app.post("/api/organize/skip")
async def organize_skip(request: Request):
    body = await request.json()
    set_proposal_status(int(body.get("id", 0)), "skipped")
    await notify_scan()
    return JSONResponse({"ok": True})


@app.post("/api/test-connection")
async def test_connection(request: Request):
    """测试 Memos 和 LLM 配置是否可用。优先用请求里带的值（无需先保存）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    cfg = get_settings()
    memos_url = (body.get("memos_url") or "").strip() or cfg.get("memos_url", "")
    memos_token = (body.get("memos_token") or "").strip() or cfg.get("memos_token", "")
    llm_url = (body.get("llm_url") or "").strip() or cfg.get("llm_url", "")
    llm_key = (body.get("llm_api_key") or "").strip() or cfg.get("llm_api_key", "")
    results = {}
    if not memos_url:
        results["memos"] = {"ok": False, "error": "未填写地址"}
    else:
        try:
            async with connect_memos(memos_url, memos_token):
                results["memos"] = {"ok": True}
        except Exception as e:
            results["memos"] = {"ok": False, "error": str(e)}
    if not llm_url:
        results["llm"] = {"ok": False, "error": "未填写地址"}
    else:
        try:
            ids = await list_models(llm_url, llm_key)
            results["llm"] = {"ok": True, "models": len(ids)}
        except Exception as e:
            results["llm"] = {"ok": False, "error": str(e)}
    return JSONResponse({"ok": True, "results": results})


@app.post("/api/models")
async def models(request: Request):
    """拉取 LLM 接口的可用模型列表。优先用请求里带的地址和 Key（无需先保存）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    cfg = get_settings()
    url = (body.get("llm_url") or "").strip() or cfg.get("llm_url", "")
    key = (body.get("llm_api_key") or "").strip() or cfg.get("llm_api_key", "")
    if not url:
        return JSONResponse({"ok": False, "error": "请先填写 API 地址"}, status_code=400)
    try:
        ids = await list_models(url, key)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"拉取失败：{e}"}, status_code=500)
    return JSONResponse({"ok": True, "models": ids})




@app.post("/api/glossary")
async def save_glossary(request: Request):
    body = await request.json()
    terms = [t.strip() for t in (body.get("terms") or []) if str(t).strip()]
    save_settings({"glossary": "\n".join(terms)})
    return JSONResponse({"ok": True})


@app.get("/api/glossary/export")
async def glossary_export():
    """导出词表为 TXT（一行一词），导入在设置页前端完成。"""
    cfg = get_settings()
    text = cfg.get("glossary", "").strip() + "\n"
    return PlainTextResponse(
        text,
        headers={"Content-Disposition": "attachment; filename=glossary.txt"},
    )
