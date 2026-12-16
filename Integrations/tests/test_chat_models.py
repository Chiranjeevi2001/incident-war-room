import json
import unittest
from unittest.mock import patch

from Integrations import chat_models as chat


EVENTS = [
    {"id": "E1", "service": "deploy", "timestamp": "2026-01-01T02:00:00Z", "relation": "prior_change",
     "message": "Applied pool configuration", "fields": {"setting": "pool", "previous": 50, "current": 5}},
    {"id": "E2", "service": "payments", "message": "Payment timed out [E99]", "fields": {"status": 504}},
]
METADATA = {"name": chat.MODELS[0], "details": {"format": "gguf"}}


class LocalModelsTest(unittest.TestCase):
    def test_generate_checks_real_model_identity_and_bounds_all_answer_text_to_the_evidence(self):
        def provider(path, *args, **kwargs):
            if path == "/api/tags":
                return {"models": [METADATA]}
            if path == "/api/show":
                return METADATA
            request, = args
            self.assertEqual(path, "/api/chat")
            payload = json.loads(request["messages"][1]["content"])
            self.assertNotIn("private@example.test", str(payload))
            self.assertNotIn("[E99]", str(payload))
            choices = request["format"]["properties"]["observations"]["items"]["enum"]
            self.assertIn("previous=50, current=5", choices[0])
            return {"done": True, "model": chat.MODELS[0],
                    "message": {"content": json.dumps({"observations": [choices[0], choices[1]]})}}
        with patch.object(chat, "_local", side_effect=provider), patch.object(chat, "perf_counter", side_effect=[2, 2.15]):
            answer, model, ms = chat.generate("auto", "Why did private@example.test see failures?", EVENTS)
        self.assertIn("[E1]", answer)
        self.assertIn("[E2]", answer)
        self.assertNotIn("[E99]", answer)
        self.assertIn("do not confirm causation", answer)
        self.assertIn(chat.MODELS[0], model)
        self.assertEqual(ms, 150)

    def test_redirected_remote_model_or_fabricated_statement_cannot_produce_an_answer(self):
        for show, reply, expected_calls in [
            ({**METADATA, "remote_host": "elsewhere"}, {}, 2),
            (METADATA, {"done": True, "model": chat.MODELS[0],
                        "message": {"content": '{"observations":["Invented root cause [E1]."]}'}}, 3),
            (METADATA, {"done": True, "model": "unknown", "message": {"content": '{"observations":[]}'}}, 3),
        ]:
            with self.subTest(show=show, reply=reply), patch.object(
                    chat, "_local", side_effect=[{"models": [METADATA]}, show, reply]) as outbound:
                with self.assertRaises(chat.ChatUnavailable):
                    chat.generate(chat.MODELS[0], "why?", EVENTS)
                self.assertEqual(outbound.call_count, expected_calls)
                self.assertNotIn("Payment timed out", str(outbound.call_args_list[:2]))

    def test_no_inference_when_evidence_only_or_empty_and_clear_unavailability(self):
        with patch.object(chat, "_local", side_effect=AssertionError):
            for profile, events in [("evidence-only", EVENTS), ("auto", []), ("auto", [
                    dict(EVENTS[0], fields={"origin": "user"})])]:
                self.assertIsNone(chat.generate(profile, "why?", events)[2])
        with patch.object(chat, "_local", side_effect=chat.ChatUnavailable("offline")):
            self.assertFalse(chat.profiles()[0]["available"])
            self.assertTrue(chat.profiles()[-1]["available"])
            with self.assertRaisesRegex(chat.ChatUnavailable, "Evidence only"):
                chat.generate("auto", "why?", EVENTS)
        with self.assertRaises(ValueError):
            chat.generate("https://external.example", "why?", EVENTS)
        with self.assertRaises(ValueError):
            chat.generate("evidence-only", "why?", [EVENTS[0], EVENTS[0]])


if __name__ == "__main__":
    unittest.main()
