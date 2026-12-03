from __future__ import annotations

import calendar
import json
import re
from contextlib import asynccontextmanager
from datetime import date
from zoneinfo import ZoneInfo

import httpx

from backend.config import local_today
from backend.diary import extract_diary_date, strip_diary_header, target_utc_timestamp

_MEMO_NAME = re.compile(r"memos/[A-Za-z0-9_-]+")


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
        params: dict[str, object] = {"pageSize": 100, "filter": " && ".join(filters)}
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


@asynccontextmanager
async def connect_memos(url: str, token: str):
    if not token.strip():
        raise ValueError("请填写 Memos 个人访问令牌")
    headers = {"Authorization": f"Bearer {token.strip()}", "Accept": "application/json"}
    async with httpx.AsyncClient(base_url=url.rstrip("/"), headers=headers, timeout=30) as client:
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
                yield Memos(client, api, owner)
                return
        raise ValueError("未找到受支持的 Memos 接口，或接口未返回登录账号")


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
) -> dict[str, dict]:
    """获取指定年月的所有日记，返回 `{YYYY-MM-DD: {name, date, text, tagged}}`。"""
    month_start = date(year, month, 1)
    month_end = date(year, month, calendar.monthrange(year, month)[1])

    days: dict[str, dict] = {}
    async with connect_memos(url, token) as memos:
        async for m in memos.list_memos():
            d_str, is_tagged = extract_diary_date(m, tag, tz)
            if not d_str:
                continue
            d = date.fromisoformat(d_str)
            if not (month_start <= d <= month_end):
                continue
            existing = days.get(d_str)
            if existing and existing["tagged"] and not is_tagged:
                continue
            if existing and existing["tagged"] == is_tagged:
                continue
            days[d_str] = {
                "name": m["name"],
                "date": d_str,
                "text": strip_diary_header(m.get("content", ""), tag),
                "tagged": is_tagged,
            }
    return days


async def find_diary_by_date(
    url: str,
    token: str,
    tag: str,
    date_str: str,
    tz: ZoneInfo,
) -> dict | None:
    """查找指定日期的日记条目；优先按标签检索，未命中再匹配老格式无标签日记。"""
    async with connect_memos(url, token) as memos:
        async for m in memos.list_memos(tag):
            d_str, is_tagged = extract_diary_date(m, tag, tz)
            if d_str == date_str and is_tagged:
                return {
                    "name": m["name"],
                    "date": d_str,
                    "text": strip_diary_header(m.get("content", ""), tag),
                    "tagged": True,
                }

        best: dict | None = None
        async for m in memos.list_memos():
            d_str, is_tagged = extract_diary_date(m, tag, tz)
            if d_str != date_str:
                continue
            candidate = {
                "name": m["name"],
                "date": d_str,
                "text": strip_diary_header(m.get("content", ""), tag),
                "tagged": is_tagged,
            }
            if is_tagged:
                return candidate
            if best is None:
                best = candidate
        return best


async def create_memo(
    content: str,
    url: str,
    token: str,
    display_date: str,
    tz: ZoneInfo,
) -> dict:
    async with connect_memos(url, token) as memos:
        return await memos.create_memo(content, display_date, tz)


async def update_memo(
    name: str,
    content: str,
    url: str,
    token: str,
    display_date: str | None = None,
    tz: ZoneInfo | None = None,
) -> dict:
    async with connect_memos(url, token) as memos:
        return await memos.update_memo(name, content, display_date=display_date, tz=tz)
