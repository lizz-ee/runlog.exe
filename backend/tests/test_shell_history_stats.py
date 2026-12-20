import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.stats import stats_by_runner
from app.api.uplink import tool_get_runs, tool_get_stats_by_shell, tool_get_death_stats
from app.database import Base
from app.models import Run, Runner


class ShellHistoryStatsTests(unittest.TestCase):
    def test_duplicate_names_and_unconfirmed_results(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            first, second, unknown = Runner(name="Bishop"), Runner(name=" bishop "), Runner(name="Rook")
            db.add_all([first, second, unknown])
            db.flush()
            db.add_all([
                Run(runner_id=first.id, runner_eliminations=9, primary_weapon="M77"),
                Run(runner_id=first.id, runner_eliminations=2, deaths=1, loot_value_total=-20, primary_weapon="BR33"),
                Run(runner_id=second.id, deaths=5, survived=False, crew_revives=0, primary_weapon="BR33"),
                Run(runner_id=unknown.id),
            ])
            by_name = {row["runner_name"]: row for row in stats_by_runner(db)}
            self.assertEqual(set(by_name), {"Bishop", "Rook"})
            bishop = by_name["Bishop"]
            self.assertEqual((bishop["runs"], bishop["favorite_weapon"], bishop["avg_loot"]), (3, "BR33", -20))
            self.assertEqual((bishop["pvp_kills"], bishop["deaths"]), (11, 6))
            self.assertEqual((bishop["kd"], bishop["known_kd_samples"]), (2.0, 1))
            self.assertEqual((bishop["known_runner_kills"], bishop["known_pve_kills"]), (2, 0))
            self.assertEqual((bishop["known_deaths"], bishop["known_revives"], bishop["revives"]), (2, 1, 0))
            self.assertEqual(by_name["Rook"]["known_outcomes"], 0)
            self.assertEqual(by_name["Rook"]["known_kd_samples"], 0)
            advisor = tool_get_stats_by_shell(db, "BISHOP")
            self.assertEqual((advisor["total_runs"], advisor["kd_ratio"]), (3, bishop["kd"]))
            self.assertIsNone(tool_get_stats_by_shell(db, "Rook")["kd_ratio"])
            self.assertEqual(len(tool_get_runs(db, shell="Bish")), 3)
            self.assertEqual(tool_get_runs(db, shell="missing"), [])
            self.assertEqual(tool_get_runs(db, shell="%"), [])
            self.assertEqual(tool_get_death_stats(db, shell="missing")["total_deaths"], 0)
