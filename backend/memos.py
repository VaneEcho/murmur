from __future__ import annotations

import asyncio
import calendar
import json
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from zoneinfo import ZoneInfo

import httpx

from backend.config import local_today
from backend.diary import (
    clean_tag_name,
    extract_diary_date,
    strip_diary_header,
    target_utc_timestamp,
)

_MEMO_NAME = re.compile(r"memos/[A-Za-z0-9_-]+")
USE_PROXY = os.environ.get("MEMOS_TRUST_ENV", "0").strip() == "1"
CACHE_TTL_SECONDS = 300.0


class Memos:
    def __init__(self, client: httpx.AsyncClient, api: str, owner: str):
        self.client = client
        self.api = api
        self.owner = owner

    def _memo_path(self, name: str) -> str:
        if not _MEMO_NAME.fullmatch(name):
            raise ValueError("Memos 记录名称无效")
        return f"{self.api}/{name}"

    async def list_memos(self, tag: str | None = None, max_pages: int = 50):
        filters = [f"creator == {json.dumps(self.owner, ensure_ascii=False)}"]
        if tag:
            filters.append(f"{json.dumps(tag, ensure_ascii=False)} in tags")
        params: dict[str, object] = {"pageSize": 200, "filter": " && ".join(filters)}
        seen_tokens: set[str] = set()

        for _ in range(max_pages):
            resp = await self.client.get(f"{self.api}/memos", params=params)
            resp.raise_for_status()
            data = resp.json()
            for memo in data.get("memos", []):
                if memo.get("creator") == self.owner and not memo.get("parent"):
                    yield memo
            token = data.get("nextPageToken")
            if not token:
                return
            if token in seen_tokens:
                raise ValueError("Memos 返回了重复的分页标记")
            seen_tokens.add(token)
            params["pageToken"] = token

    async def create_memo(self, content: str, display_date: str | None, tz: ZoneInfo) -> dict:
        body: dict[str, object] = {"content": content, "visibility": "PRIVATE"}
        if display_date and display_date != str(local_today(tz)):
            body["createTime"] = target_utc_timestamp(display_date, tz)
        resp = await self.client.post(f"{self.api}/memos", json=body)
        resp.raise_for_status()
        return resp.json()

    async def update_memo(
        self,
        name: str,
        content: str,
        display_date: str | None = None,
        tz: ZoneInfo | None = None,
    ) -> dict:
        body: dict[str, object] = {"content": content}
        mask = "content"
        if display_date and tz is not None:
            body["createTime"] = target_utc_timestamp(display_date, tz)
            mask += ",create_time"
        resp = await self.client.patch(self._memo_path(name), json=body, params={"updateMask": mask})
        resp.raise_for_status()
        return resp.json()


async def _probe_memos(client: httpx.AsyncClient) -> tuple[str, str]:
    for api in ("/api", "/api/v1"):
        resp = await client.get(f"{api}/auth/me", timeout=10)
        if resp.status_code in (404, 405, 410):
            continue
        resp.raise_for_status()
        try:
            data = resp.json()
            user = data.get("user") if isinstance(data, dict) else None
        except ValueError:  # 旧实例可能把未知路径交给前端页面
            continue
        owner = user.get("name") if isinstance(user, dict) else None
        if isinstance(owner, str) and owner.startswith("users/"):
            return api, owner
    raise ValueError("未找到受支持的 Memos 接口，或接口未返回登录账号")


def _new_client(url: str, token: str) -> httpx.AsyncClient:
    if not token.strip():
        raise ValueError("请填写 Memos 个人访问令牌")
    headers = {"Authorization": f"Bearer {token.strip()}", "Accept": "application/json"}
    return httpx.AsyncClient(
        base_url=url.rstrip("/"),
        headers=headers,
        timeout=30,
        trust_env=USE_PROXY,
    )


@asynccontextmanager
async def connect_memos(url: str, token: str):
    async with _new_client(url, token) as client:
        api, owner = await _probe_memos(client)
        yield Memos(client, api, owner)


@dataclass
class _MemosSession:
    url: str
    token: str
    client: httpx.AsyncClient
    memos: Memos


@dataclass
class _DiaryCache:
    key: tuple[str, str, str] | None = None
    days: dict[str, dict] = field(default_factory=dict)
    fetched_at: float = 0.0
    legacy_loaded: bool = False


_session: _MemosSession | None = None
_session_lock = asyncio.Lock()
_cache = _DiaryCache()
_cache_lock = asyncio.Lock()
_legacy_task: asyncio.Task | None = None


async def _get_memos(url: str, token: str) -> Memos:
    global _session
    clean_url = url.rstrip("/")
    clean_token = token.strip()
    async with _session_lock:
        if _session and _session.url == clean_url and _session.token == clean_token:
            return _session.memos
        if _session:
            await _session.client.aclose()
            _session = None
        client = _new_client(clean_url, clean_token)
        try:
            api, owner = await _probe_memos(client)
        except Exception:
            await client.aclose()
            raise
        memos = Memos(client, api, owner)
        _session = _MemosSession(url=clean_url, token=clean_token, client=client, memos=memos)
        return memos


async def _drop_session() -> None:
    global _session
    async with _session_lock:
        if _session:
            await _session.client.aclose()
            _session = None


async def close_memos_session() -> None:
    global _legacy_task
    if _legacy_task and not _legacy_task.done():
        _legacy_task.cancel()
        _legacy_task = None
    await _drop_session()


async def reset_memos_state() -> None:
    global _legacy_task
    if _legacy_task and not _legacy_task.done():
        _legacy_task.cancel()
        _legacy_task = None
    async with _cache_lock:
        _cache.key = None
        _cache.days = {}
        _cache.fetched_at = 0.0
        _cache.legacy_loaded = False
    await _drop_session()


async def _fetch_tagged_entries(url: str, token: str, clean_tag: str, tz: ZoneInfo) -> dict[str, dict]:
    for attempt in range(2):
        try:
            memos = await _get_memos(url, token)
            days: dict[str, dict] = {}
            async for m in memos.list_memos(clean_tag):
                d_str, is_tagged = extract_diary_date(m, clean_tag, tz)
                if not d_str or not is_tagged or d_str in days:
                    continue
                days[d_str] = {
                    "name": m["name"],
                    "date": d_str,
                    "text": strip_diary_header(m.get("content", ""), clean_tag),
                    "tagged": True,
                }
            return days
        except (httpx.RemoteProtocolError, httpx.ReadError):
            await _drop_session()
            if attempt == 1:
                raise
    return {}


async def _load_legacy_diaries(
    url: str,
    token: str,
    clean_tag: str,
    tz: ZoneInfo,
    expected_key: tuple[str, str, str],
) -> None:
    """后台补充无标签老格式日记，不阻塞主页首屏加载。"""
    try:
        memos = await _get_memos(url, token)
        legacy: dict[str, dict] = {}
        async for m in memos.list_memos():
            d_str, is_tagged = extract_diary_date(m, clean_tag, tz)
            if not d_str or is_tagged or d_str in legacy:
                continue
            legacy[d_str] = {
                "name": m["name"],
                "date": d_str,
                "text": strip_diary_header(m.get("content", ""), clean_tag),
                "tagged": False,
            }
        async with _cache_lock:
            if _cache.key == expected_key:
                for d_str, entry in legacy.items():
                    _cache.days.setdefault(d_str, entry)
                _cache.legacy_loaded = True
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def _ensure_cache(
    url: str,
    token: str,
    tag: str,
    tz: ZoneInfo,
    force_refresh: bool = False,
) -> dict[str, dict]:
    global _legacy_task
    clean_tag = clean_tag_name(tag)
    key = (url.rstrip("/"), token.strip(), clean_tag)

    async with _cache_lock:
        now = time.monotonic()
        fresh = (
            not force_refresh
            and _cache.key == key
            and (now - _cache.fetched_at) < CACHE_TTL_SECONDS
        )
        if fresh:
            return _cache.days

        tagged_days = await _fetch_tagged_entries(url, token, clean_tag, tz)
        preserve_legacy = not force_refresh and _cache.key == key and _cache.legacy_loaded
        if preserve_legacy:
            for d_str, entry in _cache.days.items():
                if not entry.get("tagged") and d_str not in tagged_days:
                    tagged_days[d_str] = entry
        else:
            _cache.legacy_loaded = False

        _cache.key = key
        _cache.days = tagged_days
        _cache.fetched_at = time.monotonic()

        if not _cache.legacy_loaded and (_legacy_task is None or _legacy_task.done()):
            _legacy_task = asyncio.create_task(
                _load_legacy_diaries(url, token, clean_tag, tz, key)
            )

        return _cache.days


async def check_connection(url: str, token: str) -> None:
    """验证 Memos 地址与个人访问令牌是否可用。"""
    async with connect_memos(url, token):
        return


async def fetch_month_diaries(
    url: str,
    token: str,
    tag: str,
    year: int,
    month: int,
    tz: ZoneInfo,
    force_refresh: bool = False,
) -> dict[str, dict]:
    """从内存缓存获取指定年月日记；缓存未命中或过期时仅拉取带标签列表（单页毫秒级）。"""
    all_days = await _ensure_cache(url, token, tag, tz, force_refresh=force_refresh)
    month_start = date(year, month, 1)
    month_end = date(year, month, calendar.monthrange(year, month)[1])
    prefix_start = str(month_start)
    prefix_end = str(month_end)
    return {
        d_str: dict(entry)
        for d_str, entry in all_days.items()
        if prefix_start <= d_str <= prefix_end
    }


async def find_diary_by_date(
    url: str,
    token: str,
    tag: str,
    date_str: str,
    tz: ZoneInfo,
) -> dict | None:
    """查找指定日期的日记条目（优先走内存缓存）。"""
    all_days = await _ensure_cache(url, token, tag, tz)
    entry = all_days.get(date_str)
    return dict(entry) if entry else None


async def create_memo_cached(
    content: str,
    body_text: str,
    url: str,
    token: str,
    tag: str,
    display_date: str,
    tz: ZoneInfo,
) -> dict:
    """通过长连接新建 memo，并直接写入内存日记缓存。"""
    try:
        memos = await _get_memos(url, token)
        memo = await memos.create_memo(content, display_date, tz)
    except (httpx.RemoteProtocolError, httpx.ReadError):
        await _drop_session()
        raise
    clean_tag = clean_tag_name(tag)
    key = (url.rstrip("/"), token.strip(), clean_tag)
    async with _cache_lock:
        if _cache.key == key:
            _cache.days[display_date] = {
                "name": memo["name"],
                "date": display_date,
                "text": body_text,
                "tagged": True,
            }
    return memo


async def update_memo_cached(
    name: str,
    content: str,
    body_text: str,
    url: str,
    token: str,
    tag: str,
    date_str: str,
    fix_time: bool,
    tz: ZoneInfo,
) -> dict:
    """通过长连接更新 memo，并同步更新内存日记缓存。"""
    target_date = date_str if (fix_time and date_str != str(local_today(tz))) else None
    memo = None
    for attempt in range(2):
        try:
            memos = await _get_memos(url, token)
            memo = await memos.update_memo(name, content, display_date=target_date, tz=tz)
            break
        except (httpx.RemoteProtocolError, httpx.ReadError):
            await _drop_session()
            if attempt == 1:
                raise
    clean_tag = clean_tag_name(tag)
    key = (url.rstrip("/"), token.strip(), clean_tag)
    async with _cache_lock:
        if _cache.key == key:
            _cache.days[date_str] = {
                "name": name,
                "date": date_str,
                "text": body_text,
                "tagged": True,
            }
    return memo or {}
