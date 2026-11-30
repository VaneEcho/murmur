import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from backend import db, llm
from backend.main import app


class DailyWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_diary_pages_render(self):
        with patch("backend.main.PASSWORD", ""):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                self.assertIn('id="date-inbox"', (await client.get("/")).text)
                self.assertIn('id="move-dialog"', (await client.get("/history")).text)

    async def test_uncertain_segments_keep_original_and_stay_separate(self):
        content = "昨天写报告。好像周三开会。那天买了面包。"
        response = json.dumps([
            {"date": "2026-11-29", "text": "写报告。"},
            {"date": None, "text": "开会。", "original": "好像周三开会", "candidates": ["2026-11-25", "unknown"]},
            {"date": None, "text": "买了面包。", "original": "模型改写过的所谓原文"},
        ])
        with patch.object(llm, "_chat", return_value=response) as chat:
            entries = await llm.split_and_polish(content, "2026-11-30", "{content}", "local", "", "test",
                                                 use_default=False, submitted_on="2026-11-30")
            self.assertIn("用户未指定默认日期", chat.call_args.args[0][0]["content"])
        self.assertEqual([entry["date"] for entry in entries], ["2026-11-29", None, None])
        self.assertEqual(entries[1]["original"], "好像周三开会")
        self.assertEqual(entries[1]["candidates"], ["2026-11-25"])
        self.assertEqual(entries[2]["original"], content)

    async def test_reorder_preserves_all_unique_original_lines(self):
        content = "晚上去了市场\n  上午开会\n晚上去了市场"
        with patch.object(llm, "_chat", return_value="[2, 1]"):
            self.assertEqual(await llm.order_day(content, "local", "", "test", False), "  上午开会\n晚上去了市场")
        with patch.object(llm, "_chat", return_value="[2]"):
            with self.assertRaises(ValueError):
                await llm.order_day(content, "local", "", "test", False)

    async def test_assignment_can_only_link_one_job_and_clears_after_success(self):
        with TemporaryDirectory() as directory, patch.object(db, "DB_PATH", str(Path(directory) / "test.db")):
            job_id = db.create_job("原话", "2026-11-30")
            plan = {"entries": [{"date": "2026-11-30", "text": "片段"}]}
            db.save_split_plan(job_id, {"entries": []}, [{"text": "片段", "original": "原话", "candidates": []}])
            inbox_id = db.list_date_inbox()[0]["id"]
            assigned = db.create_job("片段", "2026-11-30", plan=plan, inbox_id=inbox_id)
            with self.assertRaises(ValueError):
                db.create_job("片段", "2026-11-30", plan=plan, inbox_id=inbox_id)
            self.assertEqual(len(db.list_jobs()), 2)
            db.update_job(assigned, "error")
            self.assertEqual(db.list_date_inbox()[0]["publication_job_id"], assigned)
            db.update_job(assigned, "done")
            self.assertEqual(db.list_date_inbox(), [])
