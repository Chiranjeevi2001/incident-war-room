import unittest

from API.store import StoreError, validate_action_target


class ActionTargetTests(unittest.TestCase):
    def test_high_risk_requires_exact_runbook_id(self):
        state = {"current_action": {"type":"remediation_review", "proposal_id":"p", "runbook":{"id":"RB-15", "risk":"high"}}}
        with self.assertRaises(StoreError):
            validate_action_target("remediation_review", {"proposal_id":"p", "decision":"approved"}, state)
        validate_action_target("remediation_review", {"proposal_id":"p", "decision":"approved", "confirmation_runbook_id":"RB-15"}, state)
        validate_action_target("remediation_review", {"proposal_id":"p", "decision":"rejected"}, state)
    def test_stale_proposal_and_wrong_action_are_rejected(self):
        state = {"current_action": {"type": "remediation_review", "proposal_id": "new"}}
        with self.assertRaises(StoreError):
            validate_action_target("remediation_review", {"proposal_id": "old"}, state)
        with self.assertRaises(StoreError):
            validate_action_target("report_review", {"report_id": "new"}, state)

    def test_legacy_report_target_and_citations(self):
        state = {"report_id": "r", "timeline": [{"event_id": "e"}]}
        validate_action_target("report_review", {"report_id": "r", "decision": "edit_and_approve", "cited_event_ids": ["e"]}, state)
        with self.assertRaises(StoreError):
            validate_action_target("report_review", {"report_id": "r", "decision": "edit_and_approve", "cited_event_ids": ["unknown"]}, state)
        with self.assertRaises(StoreError):
            validate_action_target("report_review", {"report_id": "r", "decision": "approve", "edited_text": "extra"}, state)
