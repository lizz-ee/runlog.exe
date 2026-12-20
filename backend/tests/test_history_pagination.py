from datetime import datetime
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.runs import list_runs, recent_runs, toggle_favorite
from app.database import Base
from app.models import Run


class HistoryPaginationTests(unittest.TestCase):
    def test_favorites_with_identical_timestamps_have_consistent_pages(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            date = datetime(2026, 11, 18, 9)
            runs = [Run(date=date, is_favorite=True) for _ in range(22)]
            db.add_all(runs)
            db.commit()
            expected = [run.id for run in reversed(runs)]

            first = list_runs(limit=21, offset=0, is_favorite=True, db=db)
            second = list_runs(limit=21, offset=21, is_favorite=True, db=db)
            self.assertEqual([r.id for r in first.items + second.items], expected)
            self.assertEqual([r.id for r in recent_runs(limit=7, db=db)], expected[:7])
            self.assertEqual((first.total, second.total), (22, 22))

            toggle_favorite(second.items[0].id, db)
            old_page = list_runs(limit=21, offset=21, is_favorite=True, db=db)
            self.assertEqual((old_page.total, old_page.items), (21, []))
            remaining = list_runs(limit=21, offset=0, is_favorite=True, db=db)
            self.assertEqual([r.id for r in remaining.items], expected[:21])
