import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend import db


class JobRecoveryTests(unittest.TestCase):
    def test_existing_database_preserves_drafts_and_retry_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "murmur.db")
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.executescript("""
                    CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL,
                        date TEXT NOT NULL, status TEXT DEFAULT 'pending', result TEXT, error TEXT,
                        created TEXT DEFAULT CURRENT_TIMESTAMP);
                    INSERT INTO jobs (content, date) VALUES ('旧原稿', '2026-11-01');
                """)

            with patch.object(db, "DB_PATH", path):
                db.recover_stale_jobs()
                draft, = db.list_drafts()
                self.assertEqual(draft["content"], "旧原稿")
                job_id = db.create_job("重新提交", "2026-11-01", draft["id"])
                self.assertEqual(db.list_drafts(), [])

                results = json.dumps([{"date": "2026-11-01"}])
                plan = json.dumps({"entries": [{"date": "2026-11-01"}, {"date": "2026-11-02"}]})
                db.update_job(job_id, "processing", result=results, plan=plan)
                db.recover_stale_jobs()

                self.assertEqual(db.list_drafts(), [])
                claimed = db.claim_job_retry(job_id)
                self.assertEqual((claimed["result"], claimed["plan"]), (results, plan))
                self.assertIsNone(db.claim_job_retry(job_id))
