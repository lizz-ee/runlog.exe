"""Conservative auxiliary OCR and typed model boundaries without paid requests."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import ValidationError

from app import ai_client
from app.alpha.contracts import ExtractionResponse, NarrativeResponse, validate_extraction
from app.alpha.ocr_pipeline import AlphaOCR
from app.alpha.processor import AlphaProcessor
from app.alpha.hybrid_router import _build_targeted_prompt
from app.api.screenshot import screenshot_parse_prompt
from app.game_profiles import GameProfile, get_game_profile


def token(text, x, y, width=220):
    return {"text": text, "bbox": [x, y, x + width, y + 30]}


class AuxiliaryReadTests(unittest.TestCase):
    def setUp(self):
        self.ocr = AlphaOCR(allow_heavy_ocr=False)
        self.image = Image.new("RGB", (1920, 1080))

    def test_weapon_slots_and_settled_wallet_retain_source_boxes(self):
        words = [token("Primary Weapon", 600, 300), token("OVERRUN AR", 900, 300),
                 token("Secondary Weapon", 600, 360), token("BULLY SMG", 900, 360),
                 token("Wallet Balance", 600, 420), token("4,500", 900, 420),
                 token("Report Summary", 600, 600)]
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words):
            result = self.ocr.read_loadout_tab(self.image)
        self.assertEqual(result["primary_weapon"], "OVERRUN AR")
        self.assertEqual(result["secondary_weapon"], "BULLY SMG")
        self.assertEqual(result["vault_value"], 4500)
        self.assertEqual(result["field_evidence"]["primary_weapon"]["bbox"], [900, 300, 1120, 330])

    def test_wallet_animation_and_unlabelled_currencies_stay_unknown(self):
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[
                token("Wallet Balance", 600, 420), token("4,500", 900, 420)]):
            self.assertIsNone(self.ocr.read_loadout_tab(self.image)["vault_value"])
        image = Image.new("RGB", (1920, 1080))
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[
                token("3,000", 200, 20), token("20/140", 450, 20), token("67,596", 700, 20)]):
            result = self.ocr.read_top_bar(image)
        self.assertIsNone(result["vault_value"])
        self.assertIsNone(result["player_level"])

    def test_animated_season_level_must_agree_with_current_top_pill(self):
        words = [token("Season Level", 600, 200), token("35", 900, 200)]
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words), \
                patch("app.alpha.ocr_pipeline._ocr_sync", side_effect=["34", "35"]):
            self.assertIsNone(self.ocr.read_top_bar(self.image)["player_level"])
            self.assertEqual(self.ocr.read_top_bar(self.image)["player_level"], 35)

    def test_standalone_shell_word_is_not_identity_but_a_label_can_confirm_sentinel(self):
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[token("Sentinel", 900, 300)]):
            self.assertIsNone(self.ocr.read_shell_name(self.image)["shell_name"])
        image = Image.new("RGB", (1920, 1080))
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[
                token("Shell Name", 600, 300), token("Sentinel", 900, 300)]):
            result = self.ocr.read_shell_name(image)
        self.assertEqual(result["shell_name"], "Sentinel")
        self.assertEqual(result["field_evidence"]["shell_name"]["method"], "winocr_semantic_label")

    def test_normal_shell_route_uses_text_before_incomplete_model(self):
        with TemporaryDirectory() as directory:
            Image.new("RGB", (1920, 1080)).save(Path(directory) / "readyup.jpg")
            Image.new("RGB", (40, 40)).save(Path(directory) / "character_crop.jpg")
            processor = AlphaProcessor(allow_heavy_ocr=False)
            processor.shell_classifier = SimpleNamespace(predict=Mock())
            with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[
                    token("Class", 600, 300), token("Sentinel", 900, 300)]):
                result = processor._extract_shell(Path(directory))
            self.assertEqual(result["shell_name"], "Sentinel")
            self.assertTrue(result["field_evidence"]["shell_name"]["image_path"].endswith("readyup.jpg"))
            processor.shell_classifier.predict.assert_not_called()

    def test_announced_shell_needs_an_identity_label(self):
        for label, name, expected in (("Shell Name", "BISHOP", "Bishop"),
                                      ("Season Preview", "Bishop", None),
                                      ("Shell Name", "unlisted", None)):
            with self.subTest(label=label, name=name), patch(
                    "app.alpha.ocr_pipeline._ocr_layout_sync",
                    return_value=[token(label, 600, 300), token(name, 900, 300)]):
                result = self.ocr.read_shell_name(self.image.copy())
                self.assertEqual(result["shell_name"], expected)

    def test_active_profile_controls_prompt_vocabulary_and_release_metadata(self):
        profile = get_game_profile()
        self.assertEqual(profile["shell_release_dates"]["Bishop"], "2026-12-08")
        custom = {**profile, "shells": ["Custom Shell"]}
        with self.assertRaises(ValidationError):
            GameProfile.model_validate(custom)
        del custom["shell_release_dates"]
        validated = GameProfile.model_validate(custom).model_dump(mode="json")
        self.assertEqual(validated["shell_release_dates"], {})
        for prompt in (_build_targeted_prompt(["shell_name"], validated), screenshot_parse_prompt(validated)):
            self.assertIn("Custom Shell", prompt)
            self.assertNotIn("Bishop", prompt)

    def test_normal_report_route_calls_slot_and_top_bar_readers_once_per_layout(self):
        with TemporaryDirectory() as directory:
            Image.new("RGB", (1920, 1080)).save(Path(directory) / "loadout_1.jpg")
            processor = AlphaProcessor(allow_heavy_ocr=False)
            core = {"survived": True, "combatant_eliminations": 7, "runner_eliminations": 0,
                    "crew_revives": 2, "loot_value_total": 1240, "duration_seconds": 330}
            processor.ocr.read_stats_tab = Mock(return_value=core)
            words = [token("Primary Weapon", 600, 300), token("OVERRUN AR", 900, 300),
                     token("Vault Value", 600, 420), token("67,596", 900, 420)]
            with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words) as recognize:
                result = processor._extract_stats(Path(directory), player_gamertag="known-player")
            self.assertEqual(result["primary_weapon"], "OVERRUN AR")
            self.assertEqual(result["vault_value"], 67596)
            self.assertTrue(result["loadout_tab_found"])
            recognize.assert_called_once()


class ExtractionBoundaryTests(unittest.TestCase):
    def test_signed_loot_unknowns_and_nested_damage_are_preserved(self):
        result = validate_extraction({"survived": False, "runner_eliminations": 0,
                                      "loot_value_total": -1226, "primary_weapon": None,
                                      "damage_contributors": [{"name": "NPC", "damage": 30, "finished": True}]})
        self.assertEqual(result["runner_eliminations"], 0)
        self.assertEqual(result["loot_value_total"], -1226)
        self.assertIsNone(result["primary_weapon"])
        self.assertNotIn("vault_value", result)

    def test_invalid_types_nonfinite_nested_data_and_injected_metadata_are_rejected(self):
        for invalid in ({"survived": "false"}, {"runner_eliminations": -1},
                        {"loot_extracted": [{"name": "item", "value": float("nan")}]},
                        {"damage_contributors": [{"name": "NPC", "damage": float("inf")}]},
                        {"spawn_coordinates": [1, float("inf")]}, {"game_id": "injected"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                validate_extraction(invalid)

    def test_local_metadata_and_profile_vocabulary_are_handled_explicitly(self):
        profile = {"maps": ["Perimeter"], "shells": ["Sentinel"]}
        result = validate_extraction({"map_name": "perimeter", "runner_name": "sentinel",
                                      "needs_review": True}, profile=profile, origin="local")
        self.assertEqual(result["map_name"], "Perimeter")
        self.assertEqual(result["shell_name"], "Sentinel")
        self.assertTrue(result["needs_review"])
        self.assertIsNone(validate_extraction({"map_name": "unconfigured-map"}, profile=profile)["map_name"])

    def test_narrative_timestamps_are_finite_nonnegative_and_typed(self):
        with self.assertRaises(ValidationError):
            NarrativeResponse.model_validate({"highlights": [{"timestamp_seconds": -1,
                "duration_seconds": 5, "type": "combat", "description": "event"}]})


class ModelConfigurationTests(unittest.TestCase):
    def test_api_override_does_not_change_cli_alias_or_paid_defaults(self):
        with patch("app.api.settings_api.get_config_value", side_effect=lambda key: {
                "model": "haiku", "capture_model_id": "claude-sonnet-5-5"}.get(key)):
            result = ai_client.get_model_config("capture")
        self.assertEqual(result["api"], "claude-sonnet-5-5")
        self.assertEqual(result["cli"], "haiku")
        self.assertEqual(result["capabilities"]["max_image_edge"], 2576)
        with patch("app.api.settings_api.get_config_value", return_value=None):
            self.assertEqual(ai_client.get_model_config()["api"], ai_client.MODEL_SONNET_API)
            self.assertEqual(ai_client.get_model_config("uplink")["api"], ai_client.MODEL_HAIKU_API)

    def call_api(self, text, *, model=None, images=None):
        response = SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="thinking", thinking="internal"), SimpleNamespace(type="text", text=text)])
        with patch.object(ai_client.settings, "anthropic_api_key", "test-key"), \
                patch("anthropic.Anthropic") as client, \
                patch("app.ai_client._encode_image_for_api", return_value=("image/png", "fake")) as encode:
            client.return_value.messages.create.return_value = response
            result = ai_client.run_api_prompt("extract", model=model or ai_client.MODEL_SONNET_API,
                                             images=images, response_schema=ExtractionResponse)
            return result, client.return_value.messages.create.call_args.kwargs, encode.call_args

    def test_known_model_receives_schema_and_local_validation_preserves_explicit_zero(self):
        result, request, _ = self.call_api('{"runner_eliminations":0,"loot_value_total":-1226}')
        self.assertEqual(json.loads(result)["runner_eliminations"], 0)
        schema = request["extra_body"]["output_config"]["format"]["schema"]
        self.assertFalse(schema["additionalProperties"])

    def test_unknown_model_keeps_local_validation_without_claiming_schema_support(self):
        result, request, _ = self.call_api('{"survived":null}', model="claude-future-snapshot")
        self.assertNotIn("extra_body", request)
        self.assertIsNone(json.loads(result)["survived"])
        with self.assertRaises(ValidationError):
            self.call_api('{"survived":"false"}', model="claude-future-snapshot")

    def test_explicit_high_resolution_model_controls_image_encoding(self):
        _, _, encoding = self.call_api('{"survived":null}', model="claude-sonnet-5-5", images=["example.png"])
        self.assertEqual(encoding.kwargs["max_edge"], 2576)


if __name__ == "__main__":
    unittest.main()
