import unittest

from app.alpha.grading import generate_summary


class SummaryDurationTests(unittest.TestCase):
    def test_low_grade_preserves_the_measured_perimeter_scorecard(self):
        summary = generate_summary({
            "grade": "F", "map_name": "Perimeter", "survived": False,
            "duration_seconds": 240, "kills": 7, "combatant_eliminations": 7,
            "runner_eliminations": 0, "loot_value_total": -327,
        })
        self.assertEqual(summary, "Eliminated on Perimeter after 4:00. You recorded 7 total eliminations.")

    def test_missing_readings_do_not_become_a_duration_or_zero_kills(self):
        self.assertEqual(generate_summary({"grade": "F", "map_name": "Outpost", "survived": True}),
                         "You extracted from Outpost.")
