from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, time

import httpx

_MEMO_NAME = re.compile(r"memos/[A-Za-z0-9_-]+")
_DATE_PREFIX = re.compile(r"^\s*(\d{1,2})月(\d{1,2})[日号]")
_DIARY_HEADER = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+周[一二三四五六日天]$")


def _timestamp(day: str) -> str:
    return datetime.combine(date.fromisoformat(day), time(12)).astimezone().isoformat()


def memo_date(memo: dict) -> date | None:
    value = memo.get("displayTime") or memo.get("createTime") or ""
    try:
        return datetime.fromisoformat(value).astimezone().date()
    except ValueError:
        return None


def diary_date(memo: dict) -> date | None:
    # Older Murmur writes could publish the header before adjusting the Memos date.
    first_line = memo.get("content", "").lstrip().partition("\n")[0].strip()
    header = _DIARY_HEADER.fullmatch(first_line)
    if header:
        try:
            return date.fromisoformat(header[1])
        except ValueError:
            pass
    return memo_date(memo)


def _legacy_date(memo: dict) -> date | None:
    if memo.get("tags") or not (prefix := _DATE_PREFIX.match(memo.get("content", ""))):
        return None
    recorded = memo_date(memo)
    if recorded:
        try:
            return date(recorded.year, int(prefix[1]), int(prefix[2]))
        except ValueError:
            pass
    return None


class Memos:
    def __init__(self, client: httpx.AsyncClient, api: str, owner: str):
        self.client = client
        self.api = api
        self.owner = owner

    def _memo_path(self, name: str) -> str:
        if not _MEMO_NAME.fullmatch(name):
            raise ValueError("Memos 记录名称无效")
        return f"{self.api}/{name}"

    async def list_memos(self, tag: str | None = None):
        filters = [f"creator == {json.dumps(self.owner, ensure_ascii=False)}"]
        if tag:
            filters.append(f"{json.dumps(tag, ensure_ascii=False)} in tags")
        params = {"pageSize": 100, "filter": " && ".join(filters)}
        seen_tokens = set()
        while True:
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

    async def get_memo(self, name: str) -> dict | None:
        resp = await self.client.get(self._memo_path(name))
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        memo = resp.json()
        if memo.get("creator") != self.owner or memo.get("parent"):
            raise ValueError("这条记录不是当前账号的顶层记录")
        return memo

    async def create_memo(self, content: str, day: str | None = None, memo_id: str | None = None) -> dict:
        body = {"content": content, "visibility": "PRIVATE"}
        if day and day != date.today().isoformat():
            body["createTime"] = _timestamp(day)
        params = {"memoId": memo_id} if memo_id else None
        resp = await self.client.post(f"{self.api}/memos", json=body, params=params)
        resp.raise_for_status()
        memo = resp.json()
        if memo_id and memo.get("name") != f"memos/{memo_id}":
            raise ValueError("Memos 未返回预期的记录名称")
        return memo

    async def update_memo(self, name: str, content: str, day: str | None = None) -> dict:
        body = {"content": content}
        mask = "content"
        if day:
            body["createTime"] = _timestamp(day)
            mask += ",create_time"
        resp = await self.client.patch(self._memo_path(name), json=body, params={"updateMask": mask})
        resp.raise_for_status()
        return resp.json()

    async def archive_memo(self, name: str):
        resp = await self.client.patch(self._memo_path(name), json={"state": "ARCHIVED"},
                                       params={"updateMask": "state"})
        resp.raise_for_status()

    async def list_diary(self, tag: str) -> list[dict]:
        result = []
        async for memo in self.list_memos(tag):
            day = diary_date(memo)
            if day and tag in memo.get("tags", []):
                result.append({"name": memo["name"], "date": day.isoformat(), "content": memo["content"]})
        return sorted(result, key=lambda item: item["date"], reverse=True)

    async def diaries_for_day(self, tag: str, day: str) -> list[dict]:
        matches = [memo for memo in await self.list_diary(tag) if memo["date"] == day]
        if matches:
            return matches
        target = date.fromisoformat(day)
        return [memo async for memo in self.list_memos() if _legacy_date(memo) == target]

    async def written_dates(self, tag: str, since: date, until: date) -> tuple[str | None, set[str]]:
        """旧日记可能很晚才补登，识别正文日期时需要遍历其余记录。"""
        latest = None
        dates = set()
        async for memo in self.list_memos():
            day = diary_date(memo) if tag in memo.get("tags", []) else _legacy_date(memo)
            if day is None:
                continue
            if day <= until and (latest is None or day > latest):
                latest = day
            if since <= day <= until:
                dates.add(day.isoformat())
        return latest.isoformat() if latest else None, dates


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
            except ValueError:  # 旧实例可能把未知路径交给前端页面。
                continue
            owner = user.get("name") if isinstance(user, dict) else None
            if isinstance(owner, str) and owner.startswith("users/"):
                yield Memos(client, api, owner)
                return
        raise ValueError("未找到受支持的 Memos 接口，或接口未返回登录账号")
