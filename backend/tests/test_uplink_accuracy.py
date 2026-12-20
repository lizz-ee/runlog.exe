"""UPLINK must use accepted observations and stable career session identifiers."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Run, Runner, Session, SpawnPoint
from app.api import uplink


class UplinkAccuracyTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        runner = Runner(name="Recon")
        spawn = SpawnPoint(map_name="Outpost", spawn_location="Main", game_coord_x=0, game_coord_y=5)
        first, latest = Session(), Session()
        self.db.add_all([runner, spawn, first, latest])
        self.db.flush()
        now = datetime.now(timezone.utc)
        common = dict(map_name="Outpost", runner_id=runner.id, spawn_point_id=spawn.id,
                      primary_weapon="Rifle", player_gamertag="Self#1", squad_members=["Self#1", "Mate#2"])
        rows = [
            Run(**common, session_id=first.id, date=now-timedelta(days=60), survived=True, grade="S",
                kills=1, combatant_eliminations=1, runner_eliminations=0, deaths=0, loot_value_total=400),
            Run(**common, session_id=latest.id, date=now, survived=True, grade="A", kills=5,
                combatant_eliminations=4, runner_eliminations=1, deaths=0, loot_value_total=1000),
            Run(**common, session_id=latest.id, date=now+timedelta(seconds=1), survived=False, grade="F",
                kills=0, combatant_eliminations=0, runner_eliminations=0, deaths=1, loot_value_total=-200),
            Run(**common, session_id=latest.id, date=now+timedelta(seconds=2), survived=None),
        ]
        self.db.add_all(rows)
        self.db.commit()
        self.latest = latest.id
        self.unknown = rows[-1].id

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_unknown_individual_values_and_outcome_remain_unconfirmed(self):
        detail = uplink.tool_get_run_detail(self.db, self.unknown)
        self.assertEqual(detail["outcome"], "unconfirmed")
        for field in ("runner_kills", "pve_kills", "deaths", "revives", "loot"):
            self.assertIsNone(detail[field])
        listed = uplink.tool_get_runs(self.db, outcome="unconfirmed")
        self.assertEqual([run["run_id"] for run in listed], [self.unknown])

    def test_aggregate_survival_uses_only_known_outcomes(self):
        self.assertEqual(uplink.tool_get_overview_stats(self.db)["survival_rate"], 66.7)
        self.assertEqual(uplink.tool_get_stats_by_map(self.db, "Outpost")["survival_rate"], 66.7)
        self.assertEqual(uplink.tool_get_stats_by_shell(self.db, "Recon")["survival_rate"], 66.7)
        self.assertEqual(uplink.tool_get_spawn_stats(self.db, "Outpost")[0]["survival_rate"], 66.7)
        self.assertEqual(uplink.tool_get_weapon_stats(self.db)["weapons"][0]["survival_rate"], 66.7)
        self.assertEqual(uplink.tool_get_squad_stats(self.db)[0]["survival_rate"], 66.7)

    def test_session_summary_ranks_grades_and_excludes_unknown_outcomes(self):
        summary = uplink.tool_get_session_summary(self.db, self.latest)
        self.assertEqual(summary["survival_rate"], 50)
        self.assertEqual((summary["survived"], summary["known_outcomes"], summary["run_count"]), (1, 2, 3))
        self.assertEqual(summary["best_run"]["grade"], "A")
        self.assertEqual(summary["avg_runner_kills_per_run"], 0.5)

    def test_filtered_trends_keep_career_session_code_and_unknown_gaps(self):
        grouped = uplink.tool_get_performance_trend(self.db, range="week")
        self.assertEqual(grouped[0]["label"], ":02A:")
        self.assertEqual(grouped[0]["value"], 50)
        individual = uplink.tool_get_performance_trend(self.db, group_by="run")
        self.assertIsNone(individual[-1]["value"])

    def test_partial_combat_rows_do_not_change_paired_ratios(self):
        self.db.add_all([
            Run(map_name="Outpost", squad_members=["Mate", "Mate#2"], runner_eliminations=8),
            Run(map_name="Outpost", squad_members=["Mate#2"], deaths=9),
            Run(map_name="Outpost", squad_members=["Mate#2"], combatant_eliminations=20),
        ])
        self.db.commit()
        squad = uplink.tool_get_squad_stats(self.db)
        self.assertEqual(len(squad), 1)
        mate = squad[0]
        self.assertEqual((mate["gamertag"], mate["runs"]), ("Mate#2", 7))
        self.assertEqual((mate["avg_kills"], mate["known_kills"]), (2, 3))
        self.assertEqual((mate["pvp_kills"], mate["deaths"], mate["pve_kills"]), (9, 10, 25))
        self.assertEqual((mate["kd"], mate["known_kd_samples"]), (1, 3))
        career = uplink.tool_get_overview_stats(self.db)
        self.assertEqual(career["avg_kills_per_run"], 2)
        for group in (career, uplink.tool_get_stats_by_map(self.db, "Outpost")):
            self.assertEqual((group["kd_ratio"], group["known_kd_samples"]), (1, 3))

    def test_unobserved_session_and_mate_keep_nulls_and_recorded_zero(self):
        session = Session()
        self.db.add(session)
        self.db.flush()
        run = Run(session_id=session.id, map_name="New Map", squad_members=["NewMate", "NewMate#1234"])
        self.db.add(run)
        self.db.commit()
        mate = next(m for m in uplink.tool_get_squad_stats(self.db) if m["gamertag"] == "NewMate#1234")
        for field in ("survived", "survival_rate", "survival_diff", "kd", "avg_kills", "avg_time",
                      "avg_loot", "loot", "deaths", "pve_kills", "pvp_kills", "revives", "time"):
            self.assertIsNone(mate[field], field)
        self.assertEqual((mate["known_outcomes"], mate["known_kd_samples"]), (0, 0))
        for field in ("survival", "runner_kills", "pve_kills", "revives", "loot"):
            self.assertIsNone(uplink.tool_get_performance_trend(self.db, stat=field)[-1]["value"], field)
        summary = uplink.tool_get_session_summary(self.db, session.id)
        for field in ("survival_rate", "total_runner_kills", "total_pve_kills", "total_revives", "total_loot", "total_deaths", "total_time_minutes"):
            self.assertIsNone(summary[field], field)
        run.survived = False
        run.runner_eliminations = run.deaths = run.loot_value_total = 0
        self.db.commit()
        mate = next(m for m in uplink.tool_get_squad_stats(self.db) if m["gamertag"] == "NewMate#1234")
        self.assertEqual((mate["survival_rate"], mate["kd"], mate["avg_loot"]), (0, 0, 0))
        for field in ("survival", "runner_kills", "loot"):
            self.assertEqual(uplink.tool_get_performance_trend(self.db, stat=field)[-1]["value"], 0, field)

    def test_grouped_trends_use_constant_queries_and_omit_ocr_payloads(self):
        for _ in range(12):
            self.db.add(Run(session=Session(), survived=False))
        self.db.commit()
        queries = []
        def record_query(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)
        event.listen(self.engine, "before_cursor_execute", record_query)
        try:
            points = uplink.tool_get_performance_trend(self.db)
        finally:
            event.remove(self.engine, "before_cursor_execute", record_query)
        self.assertEqual((len(points), len(queries)), (14, 2))
        self.assertFalse(any("field_evidence" in sql for sql in queries))

    def _read_briefing(self):
        # Exercise the endpoint's actual event generator without starting an ASGI server.
        with patch("starlette.responses.iterate_in_threadpool", side_effect=iter):
            response = uplink.briefing_endpoint(self.db)
        events = list(response.body_iterator)
        self.assertEqual(events[-1], "data: [DONE]\n\n")
        return json.loads(events[0].removeprefix("data: ")), response.headers["X-RunLog-Briefing-Revision"]

    def test_briefing_reuses_identical_inputs_and_refreshes_corrected_session_and_career(self):
        with patch.dict(uplink._briefing_cache, revision=None, text=None), \
             patch.object(uplink.ai_client, "prefer_api", return_value=True), \
             patch.object(uplink.ai_client, "run_api_prompt", side_effect=["first", "corrected", "career"]) as provider:
            first_revision = uplink.get_session_summary_endpoint(self.db)["briefing_revision"]
            self.assertEqual(self._read_briefing(), ({"text": "first"}, first_revision))
            self.assertEqual(self._read_briefing(), ({"text": "first"}, first_revision))
            self.assertEqual(provider.call_count, 1)

            self.db.get(Run, self.unknown).survived = True
            self.db.commit()
            corrected = uplink.get_session_summary_endpoint(self.db)
            self.assertEqual(corrected["run_count"], 3)
            self.assertNotEqual(corrected["briefing_revision"], first_revision)
            self.assertEqual(self._read_briefing(), ({"text": "corrected"}, corrected["briefing_revision"]))

            self.db.query(Run).filter(Run.session_id != self.latest).one().loot_value_total = 800
            self.db.commit()
            career_revision = uplink.get_session_summary_endpoint(self.db)["briefing_revision"]
            self.assertNotEqual(career_revision, corrected["briefing_revision"])
            self.assertEqual(self._read_briefing(), ({"text": "career"}, career_revision))
            self.assertEqual(provider.call_count, 3)

    def test_briefing_provider_failure_can_be_retried_with_unchanged_inputs(self):
        with patch.dict(uplink._briefing_cache, revision=None, text=None), \
             patch.object(uplink.ai_client, "prefer_api", return_value=False), \
             patch.object(uplink.ai_client, "run_cli_prompt", side_effect=[RuntimeError("offline"), "recovered"]) as provider:
            failed, revision = self._read_briefing()
            self.assertEqual(failed, {"error": "offline"})
            self.assertEqual(self._read_briefing(), ({"text": "recovered"}, revision))
            self.assertEqual(provider.call_count, 2)


if __name__ == "__main__":
    unittest.main()
