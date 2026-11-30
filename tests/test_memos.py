import json
import unittest
from datetime import date
from unittest.mock import patch

import httpx

from backend.memos import connect_memos, memo_date


class MemosCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_route_fallback_pagination_and_diary_scope(self):
        real_client = httpx.AsyncClient

        def handle(request):
            if request.url.path == "/api/auth/me":
                return httpx.Response(200, text="<html>Old instance UI</html>")
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"user": {"name": "users/me"}})
            self.assertEqual(request.url.path, "/api/v1/memos")
            self.assertEqual(request.url.params["filter"], 'creator == "users/me" && "日记" in tags')
            if "pageToken" not in request.url.params:
                return httpx.Response(200, json={"nextPageToken": "more", "memos": [
                    {"creator": "users/else", "tags": ["日记"]},
                    {"creator": "users/me", "tags": ["日记"], "parent": "memos/parent"},
                    {"creator": "users/me", "tags": ["日记草稿"], "content": "#日记草稿"},
                ]})
            self.assertEqual(request.url.params["pageToken"], "more")
            return httpx.Response(200, json={"memos": [
                {"creator": "users/me", "tags": ["日记"], "name": "memos/day",
                 "content": "2026-11-05 周四\n\n正文\n\n#日记", "createTime": "2026-11-30T00:00:00Z"},
            ]})

        with patch("backend.memos.httpx.AsyncClient", side_effect=lambda **kw: real_client(
            **kw, transport=httpx.MockTransport(handle)
        )):
            async with connect_memos("https://memos.invalid", "test-token") as memos:
                self.assertEqual(memos.api, "/api/v1")
                diary = await memos.list_diary("日记")
                self.assertEqual([(m["name"], m["date"]) for m in diary], [("memos/day", "2026-11-05")])

    async def test_backdated_creation_and_update_send_one_request_each(self):
        real_client = httpx.AsyncClient
        requests = []

        def handle(request):
            if request.url.path == "/api/auth/me":
                return httpx.Response(200, json={"user": {"name": "users/me"}})
            requests.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, json={"name": "memos/day", **json.loads(request.content)})

        with patch("backend.memos.httpx.AsyncClient", side_effect=lambda **kw: real_client(
            **kw, transport=httpx.MockTransport(handle)
        )):
            async with connect_memos("https://memos.invalid", "test-token") as memos:
                created = await memos.create_memo("旧文", "2026-11-05", "day")
                updated = await memos.update_memo("memos/day", "新文", "2026-11-06")
        self.assertEqual(memo_date(created), date(2026, 11, 5))
        self.assertEqual(memo_date(updated), date(2026, 11, 6))
        self.assertEqual(requests, [
            ("POST", "/api/memos", {"memoId": "day"}),
            ("PATCH", "/api/memos/day", {"updateMask": "content,create_time"}),
        ])
