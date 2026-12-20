import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.stats import get_overview_stats, stats_by_map
from app.api.runs import create_run
from app.api.spawns import invalidate_heatmap_cache, spawn_heatmap, staging_counts
from app.database import Base
from app.models import Run, Runner, SpawnPoint
from app.schemas import RunCreate


class MapOverviewCoverageTests(unittest.TestCase):
    def test_staging_counts_match_distinct_case_sensitive_heatmap_locations(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.addCleanup(invalidate_heatmap_cache)
        invalidate_heatmap_cache()
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            for map_name, location in [
                ("Outpost", "VCTR//A"), ("Outpost", "VCTR//A"),
                ("Outpost", "//VCTR.RDCT//B"), ("Outpost", "vctr//C"),
                ("Outpost", "Named"), ("Outpost", None),
                ("Perimeter", "VCTR//A"), ("Dire Marsh", "Named"),
            ]:
                db.add(SpawnPoint(map_name=map_name, spawn_location=location))
            db.commit()
            expected = {
                map_data["map"]: count for map_data in spawn_heatmap(None, db)
                if (count := sum(location["location"].startswith(("VCTR//", "//VCTR.RDCT//"))
                                 for location in map_data["locations"]))
            }
            self.assertEqual(staging_counts(db), expected)
            self.assertEqual(expected, {"Outpost": 2, "Perimeter": 1})

    def test_duplicate_runner_favorite_and_map_evidence(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            bishop, old_bishop, recon = Runner(name="Bishop"), Runner(name=" bishop "), Runner(name="Recon")
            db.add_all([bishop, old_bishop, recon])
            db.flush()
            db.add_all([
                Run(map_name="Outpost", runner=bishop, deaths=8, loot_value_total=0),
                Run(map_name="Outpost", runner=old_bishop, runner_eliminations=6, duration_seconds=0),
                Run(map_name="Outpost", runner=old_bishop, runner_eliminations=2, deaths=1),
                Run(map_name="Perimeter", runner=recon),
                Run(map_name="Perimeter", runner=recon),
            ])
            db.commit()
            overview = get_overview_stats(db)
            self.assertEqual(overview.favorite_shell, "Bishop")
            self.assertEqual((overview.known_loot, overview.total_loot_value, overview.known_time), (1, 0, 1))
            self.assertEqual((overview.known_pve_kills, overview.known_revives), (0, 0))
            groups = {row["map"]: row for row in stats_by_map(None, db)}
            outpost = groups["Outpost"]
            self.assertEqual(outpost["favorite_shell"], "Bishop")
            self.assertEqual((outpost["pvp_kills"], outpost["deaths"]), (8, 9))
            self.assertEqual((outpost["known_kd_samples"], outpost["kd"]), (1, overview.kd_ratio))
            self.assertEqual(outpost["kd"], 2.0)
            self.assertEqual((outpost["known_outcomes"], outpost["known_loot"], outpost["known_time"]), (0, 1, 1))
            self.assertEqual(groups["Perimeter"]["known_kd_samples"], 0)

    def test_new_run_linked_to_existing_spawn_refreshes_heatmap(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.addCleanup(invalidate_heatmap_cache)
        invalidate_heatmap_cache()
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            spawn = SpawnPoint(map_name="Outpost", spawn_location="Test point")
            db.add(spawn)
            db.commit()
            self.assertEqual(spawn_heatmap(None, db)[0]["locations"][0]["count"], 0)
            create_run(RunCreate(spawn_point_id=spawn.id, loot_value_total=-12), db)
            point = spawn_heatmap(None, db)[0]["locations"][0]
            self.assertEqual((point["count"], point["avg_loot"], point["survival_rate"]), (1, -12, None))
