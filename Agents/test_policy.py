"""Trusted limits for initial and iterative investigation scope."""
from datetime import timedelta
import unittest

from pydantic import ValidationError

from Agents.models import CommanderResult, IncidentState, Plan, SkepticResult, Window
from Agents.policy import expand_followup_window
from Agents.ports import AccessPolicy


class SearchWindowTests(unittest.TestCase):
    def setUp(self):
        self.policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}),
                                   Window(start="2026-12-14T00:00:00Z", end="2026-12-14T12:00:00Z"), True)

    def test_each_round_widens_and_preserves_the_previous_window(self):
        initial = Window(start="2026-12-14T03:45:00Z", end="2026-12-14T04:15:00Z")
        first = expand_followup_window(initial, initial, self.policy, 1)
        second = expand_followup_window(first, first, self.policy, 2)
        self.assertEqual(first.start, initial.start - timedelta(minutes=15))
        self.assertEqual(first.end, initial.end + timedelta(minutes=15))
        self.assertEqual(second.start, first.start - timedelta(minutes=30))
        self.assertEqual(second.end, first.end + timedelta(minutes=30))

    def test_respects_authorized_boundaries_and_six_hour_limit(self):
        previous = Window(start="2026-12-14T00:00:00Z", end="2026-12-14T05:45:00Z")
        result = expand_followup_window(previous, previous, self.policy, 2)
        self.assertEqual(result.start, previous.start)
        self.assertEqual(result.end, previous.end + timedelta(minutes=15))
        self.assertEqual(result.minutes, 360)

    def test_narrows_combined_window_over_limit_and_rejects_outside_policy(self):
        a = Window(start="2026-12-14T00:00:00Z", end="2026-12-14T04:00:00Z")
        b = Window(start="2026-12-14T03:00:00Z", end="2026-12-14T07:00:00Z")
        narrowed = expand_followup_window(a, b, self.policy, 1)
        self.assertLessEqual(narrowed.minutes, 360)
        self.assertLessEqual(narrowed.start, a.start)
        self.assertGreaterEqual(narrowed.end, a.end)
        outside = Window(start="2026-12-13T23:59:00Z", end="2026-12-14T01:00:00Z")
        with self.assertRaises(PermissionError):
            expand_followup_window(a, outside, self.policy, 1)

    def test_blank_and_oversized_questions_and_queries_are_rejected(self):
        for text in ("", "   ", "x" * 8001):
            with self.subTest(text_length=len(text)):
                with self.assertRaises(ValidationError):
                    IncidentState(incident_id="I", owner_id="user", dataset_id="data", environment="demo", question=text)
                with self.assertRaises(ValidationError):
                    Plan(window=self.policy.permitted_window, services=["fraud-svc"], search_query=text)

    def test_extracted_incident_time_requires_timezone(self):
        with self.assertRaises(ValidationError):
            CommanderResult(resolved_incident_time="2026-12-14T20:30:00")

    def test_supported_hypothesis_index_must_be_a_nonnegative_integer(self):
        for value in (True, "1", -1):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    SkepticResult(verdict="supported", reason="Evidence", supported_hypothesis_index=value)
