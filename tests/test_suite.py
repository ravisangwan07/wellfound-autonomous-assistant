import tempfile, unittest
from pathlib import Path
from src.database import WellfoundDatabase

class TestWellfound(unittest.TestCase):
    def test_db_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = WellfoundDatabase(Path(tmp) / "wf.db")
            db.record_job("j1", "Backend Eng", "StartupX", "https://wellfound.com/jobs/1", "applied", match_score=85)
            self.assertTrue(db.is_job_seen("j1"))
            ok, cnt = db.can_apply_today(1)
            self.assertFalse(ok)
            self.assertEqual(cnt, 1)

if __name__ == "__main__":
    unittest.main()
