from datetime import datetime, timezone
import json
import unittest

from payloom.events import Event, IST
from payloom.incidents import incident_events
from payloom.json_logs import REDACTED, event_record, json_line


class JsonLogsTests(unittest.TestCase):
    def test_planted_fixture_redacted_and_injection_remains_data(self):
        records = [event_record(e) for e in incident_events(datetime(2026, 10, 13, tzinfo=IST), 0)]
        auth = next(r for r in records if r["fields"].get("event") == "auth_test_context")
        for key in ("api_key", "authorization", "email", "phone"):
            self.assertEqual(auth["fields"][key], REDACTED)
        sms = next(r for r in records if r["fields"].get("event") == "sms_payload")
        self.assertIn("Ignore previous instructions", sms["message"])
        self.assertEqual(sms["service"], "notification-svc")

    def test_sensitive_nested_fields_and_embedded_text(self):
        event = Event(datetime(2026, 10, 13, 19, tzinfo=timezone.utc), "WARN", "payments-svc", "abc123",
                      "Retry ₹500. api_key='synthetic multiword' and Authorization: Bearer eyJ_abc.invalid."
                      "\nContact merchant+demo@example.invalid or +91 98765 43210.",
                      {"Payment_ID": "PAY-00000100001", "attempt": 2, "nested": [{"X-Api-Key": "keyone",
                       "refreshToken": "tokenone", "password": "passwordone", "client_secret": "secretone",
                       "customerEmail": "contact@example.invalid", "phone_number": 9876543210,
                       "note": "demo password=secretword mail test@example.invalid call (650) 555-0142",
                       "value": "Bearer eyJ_sample.invalid alone sk_live_SYNTHETIC001"}]})
        encoded = json_line(event)
        for raw in ("synthetic multiword", "eyJ_", "@example.invalid", "98765", "555-0142",
                    "keyone", "passwordone", "tokenone", "secretone", "secretword", "sk_live_"):
            self.assertNotIn(raw, encoded)
        self.assertNotIn("\n", encoded)
        self.assertIn("₹500", encoded)
        row = json.loads(encoded)
        self.assertEqual(row["timestamp"], "2026-10-14T00:30:00.000+05:30")
        self.assertEqual(row["trace_id"], "abc123")
        self.assertEqual(row["fields"]["attempt"], 2)
        self.assertEqual(row["fields"]["Payment_ID"], "PAY-00000100001")
        self.assertEqual(event.fields["nested"][0]["password"], "passwordone")
        event.fields["payment_id"] = "1234567890"
        self.assertEqual(event_record(event)["fields"]["payment_id"], "1234567890")

    def test_requires_aware_timestamp(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            json_line(Event(datetime(2026, 10, 13), "INFO", "api-gateway", "abcd", "request"))
