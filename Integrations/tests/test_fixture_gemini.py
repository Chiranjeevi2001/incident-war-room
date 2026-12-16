import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Integrations import fixture_gemini as gemini
from Integrations.chat_models import ChatUnavailable


class GeminiFixtureTests(unittest.TestCase):
    def choice(self, text, reason="STOP"):
        return SimpleNamespace(finish_reason=reason, message=SimpleNamespace(content=[SimpleNamespace(text=text)]))

    def test_verified_ids_and_fenced_json(self):
        choice = self.choice('```json\n{"citations":["[E1]","E2"]}\n```')
        self.assertEqual(gemini.parse_citations(choice, {"E1", "E2"}), {"E1", "E2"})

    def test_rejects_unknown_ids_and_partial_responses(self):
        for value in (["E3"], ["[E3]"], ["E1"] * 5, [1], "E1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                gemini.parse_citations(self.choice(json.dumps({"citations":value})), {"E1"})
        with self.assertRaises(ValueError):
            gemini.parse_citations(self.choice('{"citations":["E1"]}', "length"), {"E1"})

    def test_unknown_question_never_calls_provider(self):
        composer = gemini.FixtureGemini.__new__(gemini.FixtureGemini)
        composer.client = Mock()
        with self.assertRaises(ChatUnavailable):
            composer.generate("Any arbitrary user prompt", [])
        composer.client.chat.assert_not_called()

    def test_fixture_mode_rejects_external_evidence(self):
        from API.local_chat import create_app
        with self.assertRaises(ValueError):
            create_app(gemini_fixture=True, evidence=object())
