import os
import sqlite3
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend.config import DEFAULT_CONFIG, load_config, save_config
from backend.diary import (
    extract_diary_date,
    format_diary,
    has_diary_tag,
    strip_diary_header,
    target_utc_timestamp,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


class DiaryTests(unittest.TestCase):
    def test_format_diary(self):
        self.assertEqual(
            format_diary("  今天去了公园。\n晚上吃了面。  ", "2026-12-03", "日记"),
            "#日记 2026-12-03 周四\n\n今天去了公园。\n晚上吃了面。",
        )
        self.assertEqual(
            format_diary("测试", "2026-12-03", " #生活 "),
            "#生活 2026-12-03 周四\n\n测试",
        )
        with self.assertRaises(ValueError):
            format_diary("测试", "2026-13-01", "日记")

    def test_has_diary_tag_boundaries(self):
        self.assertTrue(has_diary_tag("#日记 2026-12-03 周四\n\n正文", "日记"))
        self.assertTrue(has_diary_tag("正文内容\n\n#日记", "日记"))
        self.assertTrue(has_diary_tag("今天写了 #日记 很开心", "日记"))
        self.assertFalse(has_diary_tag("今天买了个 #日记本", "日记"))
        self.assertFalse(has_diary_tag("abc#日记", "日记"))

    def test_strip_diary_header(self):
        formatted = format_diary("上午去开会。\n\n下午写代码 #工作", "2026-12-03", "日记")
        self.assertEqual(
            strip_diary_header(formatted, "日记"),
            "上午去开会。\n\n下午写代码 #工作",
        )

        old_murmur = "2026-12-03 周四\n\n上午去开会。\n\n#日记"
        self.assertEqual(strip_diary_header(old_murmur, "日记"), "上午去开会。")

        old_with_extra_tag = "2026-12-03 周四\n\n上午去开会 #工作\n\n#日记"
        self.assertEqual(
            strip_diary_header(old_with_extra_tag, "日记"),
            "上午去开会 #工作",
        )

        plain = "6月4日，周二，去了海边。"
        self.assertEqual(strip_diary_header(plain, "日记"), plain)

    def test_timezone_and_legacy_date_extraction(self):
        # UTC 2026-12-02T16:30:00Z 是北京时间 2026-12-03 00:30:00
        memo = {
            "displayTime": "2026-12-02T16:30:00Z",
            "content": "#日记 2026-12-03 周四\n\n熬夜了",
        }
        self.assertEqual(extract_diary_date(memo, "日记", SHANGHAI), ("2026-12-03", True))

        # 目标日期本地中午 12:00 对应 UTC 04:00
        self.assertEqual(
            target_utc_timestamp("2026-12-03", SHANGHAI),
            "2026-12-03T04:00:00Z",
        )

        # 老格式无标签 X月X日
        old_memo = {
            "createTime": "2026-06-05T10:00:00Z",
            "content": "6月4日 在办公室调试设备",
        }
        self.assertEqual(extract_diary_date(old_memo, "日记", SHANGHAI), ("2026-06-04", False))

        # 跨年补写：1 月发布去年 12 月的日记
        cross_year = {
            "createTime": "2026-01-03T10:00:00Z",
            "content": "12月31日 跨年吃火锅",
        }
        self.assertEqual(extract_diary_date(cross_year, "日记", SHANGHAI), ("2025-12-31", False))

    def test_header_date_priority_and_tags_field(self):
        # 首行新格式日期优先于 createTime
        new_header = {
            "tags": ["日记"],
            "createTime": "2026-11-30T00:00:00Z",
            "content": "#日记 2026-11-05 周四\n\n正文",
        }
        self.assertEqual(extract_diary_date(new_header, "日记", SHANGHAI), ("2026-11-05", True))

        # 首行旧格式日期优先于 createTime
        old_header = {
            "tags": ["日记"],
            "createTime": "2026-11-30T00:00:00Z",
            "content": "2026-11-05 周四\n\n正文\n\n#日记",
        }
        self.assertEqual(extract_diary_date(old_header, "日记", SHANGHAI), ("2026-11-05", True))

        # 通过 tags 字段识别日记（即使正文暂无 #日记）
        tags_only = {
            "tags": ["日记"],
            "createTime": "2026-12-03T04:00:00Z",
            "content": "只有正文的日记",
        }
        self.assertEqual(extract_diary_date(tags_only, "日记", SHANGHAI), ("2026-12-03", True))

        # 带其他标签且以 X月X日 开头的笔记不误判为老格式日记
        note_with_date = {
            "tags": ["笔记"],
            "createTime": "2026-06-05T10:00:00Z",
            "content": "6月4日 会议纪要",
        }
        self.assertEqual(extract_diary_date(note_with_date, "日记", SHANGHAI), (None, False))


class ConfigTests(unittest.TestCase):
    def test_defaults_and_save_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            missing_db = os.path.join(tmp, "murmur.db")
            self.assertEqual(load_config(cfg_path, missing_db), DEFAULT_CONFIG)

            saved = save_config(
                {
                    "memos_url": "https://memos.local/",
                    "memos_token": "tok_123",
                    "diary_tag": " #生活日记 ",
                    "extra_ignored": "nope",
                },
                config_path=cfg_path,
            )
            self.assertEqual(
                saved,
                {
                    "memos_url": "https://memos.local/",
                    "memos_token": "tok_123",
                    "diary_tag": "生活日记",
                },
            )
            self.assertEqual(load_config(cfg_path, missing_db), saved)

    def test_migrate_from_legacy_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            db_path = os.path.join(tmp, "murmur.db")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                [
                    ("memos_url", "http://127.0.0.1:5230"),
                    ("memos_token", "secret-token"),
                    ("diary_tag", "手记"),
                    ("llm_api_key", "unused-key"),
                ],
            )
            conn.commit()
            conn.close()

            cfg = load_config(cfg_path, db_path)
            self.assertEqual(
                cfg,
                {
                    "memos_url": "http://127.0.0.1:5230",
                    "memos_token": "secret-token",
                    "diary_tag": "手记",
                },
            )
            self.assertTrue(os.path.isfile(cfg_path))
            self.assertTrue(os.path.isfile(db_path))


if __name__ == "__main__":
    unittest.main()
