import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import sys
import unittest
from unittest.mock import Mock, patch

from Application.proactive_svm import FEATURES, OracleShadowScorer, heldout_inputs_digest, train_shadow_model


NAME = "PLSVM_TEST_SHADOW"
START = datetime(2026, 10, 13, tzinfo=timezone.utc)
ATTRS = [(key.upper(), "NUMBER") for key in FEATURES]


def window(i=0):
    return {"service": "api-gateway", "start": (START + timedelta(minutes=2*i)).isoformat(),
            "coverage": "observed", "features": dict(zip(FEATURES, (15, 3, 1, 1)))}


def oracle():
    cursor = Mock()
    connection = Mock()
    connection.cursor.side_effect = lambda: nullcontext(cursor)
    return connection, cursor


class ShadowTest(unittest.TestCase):
    def test_probabilities_and_alignment_without_zero_imputation(self):
        db, cur = oracle()
        good = window()
        good["features"]["p95_ms"] = 8000
        cur.fetchall.side_effect = [ATTRS, [(1, 0, 0.95), (2, 1, 0.15)]]
        rows = OracleShadowScorer(db, NAME).score_windows([good, {"features": {}}, window(1)])
        self.assertEqual([r["verdict"] for r in rows], ["flagged", "unavailable", "normal"])
        self.assertEqual([r["score"] for r in rows], [0.95, None, 0.15])
        self.assertEqual(json.loads(cur.execute.call_args.kwargs["payload"]), [[15, 3, 1, 1]] * 2)

    def test_input_fingerprint_preserves_missing_coverage_counts_and_utc_identity(self):
        first, second = window(), window(1)
        original = heldout_inputs_digest([first, second])
        equivalent = dict(first, start=START.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat())
        self.assertEqual(original, heldout_inputs_digest([second, equivalent]))
        self.assertNotEqual(original, heldout_inputs_digest([first, dict(second, coverage="partial")]))
        second["features"]["warn_count"] = 0
        zero = heldout_inputs_digest([first, second])
        del second["features"]["warn_count"]
        self.assertNotEqual(zero, heldout_inputs_digest([first, second]))
        self.assertNotEqual(zero, original)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            heldout_inputs_digest([first, equivalent])

    def test_missing_and_partial_coverage_never_reach_database(self):
        db, _ = oracle()
        inputs = [dict(window(), coverage="partial"), {"features": {}}, {"coverage": "missing"}]
        self.assertTrue(all(r["verdict"] == "unavailable" for r in OracleShadowScorer(db, NAME).score_windows(inputs)))
        db.cursor.assert_not_called()

    def test_failed_or_incompatible_model_remains_unavailable(self):
        for results in ([[], []], [ATTRS + [("SPOOF", "VARCHAR2")]], [ATTRS, [(1, 0, float("nan"))]], [RuntimeError("simulated private detail")]):
            with self.subTest():
                db, cur = oracle()
                cur.fetchall.side_effect = results
                score, = OracleShadowScorer(db, NAME).score_windows([window()])
                self.assertEqual(score["verdict"], "unavailable")
                self.assertIsNone(score["score"])
                self.assertNotIn("private", str(score))

    def test_reject_untrusted_sql_identifiers(self):
        for name in ("X.OTHER", "PLSVM_Q FROM DUAL", "PLSVM_" + "A"*25):
            with self.assertRaises(ValueError):
                OracleShadowScorer(None, name)

    def test_training_checks_chronology_uniqueness_coverage_and_existing_model(self):
        train = [window(i) for i in range(32)]
        db, cur = oracle()
        with patch.dict(sys.modules, {"oracledb": Mock()}):
            for invalid in (train + [window(0)], train + [window(720)],
                            train + [dict(window(33), coverage="partial")],
                            train + [dict(window(34), rule_families=["checkout_latency"])]):
                with self.assertRaises(ValueError):
                    train_shadow_model(db, invalid, model_name=NAME, evaluation_start=START + timedelta(days=1))
            db.cursor.assert_not_called()
            cur.fetchone.return_value = (1,)
            with self.assertRaisesRegex(ValueError, "already exists"):
                train_shadow_model(db, train, model_name=NAME, evaluation_start=START + timedelta(days=1))
            self.assertEqual(cur.execute.call_count, 1)

    def test_one_class_build_uses_only_explicit_pre_cutoff_counts_and_no_staging_tables(self):
        db, cur = oracle()
        cur.fetchone.return_value = (0,)
        with patch.dict(sys.modules, {"oracledb": Mock()}):
            result = train_shadow_model(db, reversed([window(i) for i in range(32)]),
                                        model_name=NAME, evaluation_start=START + timedelta(days=1))
        sql, = cur.execute.call_args.args
        self.assertIn("CREATE_MODEL2", sql)
        self.assertIn("target_column_name=>NULL", sql)
        self.assertIn("[15,3,1,1]", cur.execute.call_args.kwargs["build_query"])
        self.assertEqual(result["training_windows"], 32)
        self.assertLess(result["training_end_exclusive"], result["evaluation_start"])
