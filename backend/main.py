from __future__ import annotations

import hashlib
import hmac
import os
from contextlib import asynccontextmanager
from datetime import date as date_cls

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from backend.config import get_timezone, load_config, local_today, save_config
from backend.diary import format_diary
from backend.memos import (
    check_connection,
    close_memos_session,
    create_memo_cached,
    fetch_month_diaries,
    find_diary_by_date,
    reset_memos_state,
    update_memo_cached,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await close_memos_session()


app = FastAPI(lifespan=lifespan)
_root = os.path.join(os.path.dirname(__file__), "..")
templates = Jinja2Templates(directory=os.path.join(_root, "frontend", "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(_root, "frontend", "static")), name="static")

PASSWORD = os.environ.get("MURMUR_PASSWORD", "")
COOKIE_NAME = "murmur_auth"


def _auth_token() -> str:
    return hmac.new(b"murmur-auth-v2", PASSWORD.encode(), hashlib.sha256).hexdigest()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if PASSWORD and path != "/login" and not path.startswith("/static"):
        cookie = request.cookies.get(COOKIE_NAME) or ""
        if not hmac.compare_digest(cookie, _auth_token()):
            if path.startswith("/api/"):
                return JSONResponse({"ok": False, "error": "未登录"}, status_code=401)
            return RedirectResponse("/login")
    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})


@app.post("/login")
async def login(request: Request, password: str = Form("")):
    if not hmac.compare_digest(password, PASSWORD):
        return templates.TemplateResponse("login.html", {"request": request, "error": "密码不对"})
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        COOKIE_NAME,
        _auth_token(),
        max_age=90 * 24 * 3600,
        httponly=True,
        samesite="lax",
    )
    return resp


def _config_error(cfg: dict[str, str]) -> str | None:
    missing = []
    if not cfg.get("memos_url"):
        missing.append("Memos 地址")
    if not cfg.get("memos_token"):
        missing.append("API Token")
    if missing:
        return f"请先在设置页填写：{'、'.join(missing)}"
    return None


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    cfg = load_config()
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "today": str(local_today()),
            "diary_tag": cfg["diary_tag"],
            "configured": _config_error(cfg) is None,
        },
    )


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    cfg = load_config()
    return templates.TemplateResponse(
        "settings.html",
        {
            "request": request,
            "memos_url": cfg["memos_url"],
            "diary_tag": cfg["diary_tag"],
            "has_token": bool(cfg.get("memos_token")),
            "saved": False,
        },
    )


@app.post("/settings", response_class=HTMLResponse)
async def save_settings_post(
    request: Request,
    memos_url: str = Form(""),
    memos_token: str = Form(""),
    diary_tag: str = Form("日记"),
):
    existing = load_config()
    saved_cfg = save_config(
        {
            "memos_url": memos_url.strip(),
            "memos_token": memos_token.strip() or existing.get("memos_token", ""),
            "diary_tag": diary_tag.strip().lstrip("#") or "日记",
        }
    )
    await reset_memos_state()
    return templates.TemplateResponse(
        "settings.html",
        {
            "request": request,
            "memos_url": saved_cfg["memos_url"],
            "diary_tag": saved_cfg["diary_tag"],
            "has_token": bool(saved_cfg.get("memos_token")),
            "saved": True,
        },
    )


@app.get("/api/month")
async def api_month(year: int | None = None, month: int | None = None, refresh: bool = False):
    cfg = load_config()
    if err := _config_error(cfg):
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    tz = get_timezone()
    today = local_today(tz)
    target_year = year if year is not None else today.year
    target_month = month if month is not None else today.month
    if not (1970 <= target_year <= 2100 and 1 <= target_month <= 12):
        return JSONResponse({"ok": False, "error": "年月参数无效"}, status_code=400)

    try:
        days = await fetch_month_diaries(
            cfg["memos_url"],
            cfg["memos_token"],
            cfg["diary_tag"],
            target_year,
            target_month,
            tz,
            force_refresh=refresh,
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"读取 Memos 失败：{e}"}, status_code=500)

    return JSONResponse(
        {
            "ok": True,
            "year": target_year,
            "month": target_month,
            "today": str(today),
            "tag": cfg["diary_tag"],
            "days": days,
        }
    )


@app.get("/api/day")
async def api_day(date: str = ""):
    date_str = date.strip()
    try:
        date_cls.fromisoformat(date_str)
    except ValueError:
        return JSONResponse({"ok": False, "error": "日期格式无效"}, status_code=400)

    cfg = load_config()
    if err := _config_error(cfg):
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    tz = get_timezone()
    try:
        entry = await find_diary_by_date(
            cfg["memos_url"], cfg["memos_token"], cfg["diary_tag"], date_str, tz
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"读取 Memos 失败：{e}"}, status_code=500)

    return JSONResponse({"ok": True, "date": date_str, "entry": entry})


@app.post("/api/save")
async def api_save(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "请求格式无效"}, status_code=400)

    date_str = (body.get("date") or "").strip()
    text = (body.get("text") or "").strip()
    memo_name = (body.get("memo_name") or "").strip() or None
    fix_time = bool(body.get("fix_time"))

    try:
        date_cls.fromisoformat(date_str)
    except ValueError:
        return JSONResponse({"ok": False, "error": "日期格式无效"}, status_code=400)

    if not text:
        return JSONResponse({"ok": False, "error": "内容不能为空"}, status_code=400)

    cfg = load_config()
    if err := _config_error(cfg):
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    tz = get_timezone()
    tag = cfg["diary_tag"]
    full_content = format_diary(text, date_str, tag)

    try:
        if memo_name:
            await update_memo_cached(
                memo_name,
                full_content,
                text,
                cfg["memos_url"],
                cfg["memos_token"],
                tag,
                date_str,
                fix_time,
                tz,
            )
            return JSONResponse(
                {
                    "ok": True,
                    "action": "updated",
                    "date": date_str,
                    "name": memo_name,
                    "text": text,
                }
            )

        existing = await find_diary_by_date(
            cfg["memos_url"], cfg["memos_token"], tag, date_str, tz
        )
        if existing and existing.get("tagged"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "这一天已经有日记了，已为你加载最新内容，请确认后再保存",
                    "existing": existing,
                },
                status_code=409,
            )

        memo = await create_memo_cached(
            full_content,
            text,
            cfg["memos_url"],
            cfg["memos_token"],
            tag,
            date_str,
            tz,
        )
        return JSONResponse(
            {
                "ok": True,
                "action": "created",
                "date": date_str,
                "name": memo["name"],
                "text": text,
            }
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"写入 Memos 失败：{e}"}, status_code=500)


@app.post("/api/test-connection")
async def test_connection(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    cfg = load_config()
    memos_url = (body.get("memos_url") or "").strip() or cfg.get("memos_url", "")
    memos_token = (body.get("memos_token") or "").strip() or cfg.get("memos_token", "")
    if not memos_url:
        return JSONResponse({"ok": False, "error": "请填写 Memos 地址"}, status_code=400)
    if not memos_token:
        return JSONResponse({"ok": False, "error": "请填写 API Token"}, status_code=400)

    try:
        await check_connection(memos_url, memos_token)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": True})
