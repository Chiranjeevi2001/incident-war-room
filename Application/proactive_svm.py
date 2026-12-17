"""Oracle One-Class SVM observation of original, two-minute service windows.

Only four continuously available counts have a healthy synthetic baseline. Sparse
monitor readings remain absent. A score is Oracle's probability of class zero.
This module has no investigation, queue, or dispatcher dependency.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import re


FEATURES = ("event_count", "request_count", "warn_count", "error_count")
FEATURE_VERSION = "payloom-counts-2m-v1"
BATCH_SIZE = 96
WINDOW_WIDTH = timedelta(minutes=2)
_COLUMNS = ", ".join(f"{name} NUMBER PATH '$[{i}]' ERROR ON ERROR"
                     for i, name in enumerate(FEATURES))
_TABLE = "JSON_TABLE({}, '$[*]' COLUMNS (case_id FOR ORDINALITY, " + _COLUMNS + "))"
_USING = ", ".join(FEATURES)


def _model_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"PLSVM_[A-Z0-9_]{1,24}", value):
        raise ValueError("Use an unqualified upper-case PLSVM_ model name of at most 30 characters")
    return value


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware event timestamp")
    return value.astimezone(timezone.utc)


def heldout_inputs_digest(windows):
    """Identify the complete evaluation matrix, including uncovered windows and missing counts."""
    matrix = []
    seen = set()
    for w in windows:
        key = (_utc(w["start"]).isoformat(), w["service"])
        if key in seen:
            raise ValueError("Duplicate held-out service window")
        seen.add(key)
        counts = [w["features"].get(feature) for feature in FEATURES]
        matrix.append([*key, w["coverage"], counts])
    matrix.sort(key=lambda row: (row[0], row[1]))
    encoded = json.dumps(matrix, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _counts(window):
    if not isinstance(window, dict) or window.get("coverage", "observed") != "observed":
        return None
    features = window.get("features")
    if not isinstance(features, dict):
        return None
    counts = [features.get(name) for name in FEATURES]
    if any(type(n) is not int or not 0 <= n <= 500_000 for n in counts):
        return None
    events, requests, warns, errors = counts
    if not events or requests > events or warns + errors > events:
        return None
    return counts


def unavailable(model, reason):
    return {"verdict": "unavailable", "score": None, "model": model, "reason": reason}


class OracleShadowScorer:
    def __init__(self, connection, model_name):
        self.connection = connection
        self.model_name = _model_name(model_name)

    def score_windows(self, windows):
        """Return an aligned verdict for every input. A DB failure never admits a case."""
        windows = list(windows)
        results = [unavailable(self.model_name, "insufficient_window_coverage") for _ in windows]
        valid = [(i, counts) for i, w in enumerate(windows) if (counts := _counts(w)) is not None]
        if not valid:
            return results
        sql = f"""SELECT case_id, PREDICTION({self.model_name} USING {_USING}),
                   PREDICTION_PROBABILITY({self.model_name}, 0 USING {_USING})
                   FROM {_TABLE.format(':payload')} ORDER BY case_id"""
        try:
            with self.connection.cursor() as cur:
                # A similarly named classification model with a target or different
                # feature schema must not silently produce 'normal' shadow verdicts.
                cur.execute("""SELECT a.attribute_name, a.data_type FROM user_mining_models m
                    JOIN user_mining_model_attributes a ON a.model_name=m.model_name
                    WHERE m.model_name=:name
                      AND m.algorithm IN ('SUPPORT_VECTOR_MACHINE','SUPPORT_VECTOR_MACHINES')
                      AND m.mining_function IN ('CLASSIFICATION','ANOMALY_DETECTION')
                      AND NOT EXISTS (SELECT 1 FROM user_mining_model_attributes t
                          WHERE t.model_name=m.model_name AND t.target='YES')
                      AND a.usage_type='ACTIVE'""", name=self.model_name)
                attrs = {(field.lower(), dtype) for field, dtype in cur.fetchall()}
                if attrs != {(feature, 'NUMBER') for feature in FEATURES}:
                    for i, _ in valid:
                        results[i] = unavailable(self.model_name, "model_missing_or_incompatible")
                    return results
                for offset in range(0, len(valid), BATCH_SIZE):
                    batch = valid[offset:offset + BATCH_SIZE]
                    payload = json.dumps([counts for _, counts in batch], separators=(",", ":"))
                    cur.execute(sql, payload=payload)
                    rows = cur.fetchall()
                    if len(rows) != len(batch):
                        raise ValueError("incomplete_score_batch")
                    for ordinal, ((index, _), (case_id, label, probability)) in enumerate(zip(batch, rows), 1):
                        if case_id != ordinal or label not in (0, 1) or probability is None:
                            raise ValueError("invalid_score")
                        probability = float(probability)
                        if not math.isfinite(probability) or not 0 <= probability <= 1:
                            raise ValueError("invalid_probability")
                        results[index] = {"verdict": "flagged" if label == 0 else "normal",
                                          "score": probability, "model": self.model_name, "reason": None}
        except Exception:
            # Do not leak connection information. Keep complete earlier batches,
            # and identify unscored observed windows independently of missing data.
            for i, _ in valid:
                if results[i]["verdict"] == "unavailable":
                    results[i] = unavailable(self.model_name, "oracle_scoring_unavailable")
        return results


def train_shadow_model(connection, windows, *, model_name, evaluation_start):
    """Build a new schema-local model from certified healthy, pre-evaluation windows.

    Use a dedicated connection outside an ingestion transaction. Only validated
    counts enter the build query. CREATE_MODEL2 creates the model with no auxiliary
    training table and fails on an existing name, including a concurrent creation.
    """
    name = _model_name(model_name)
    cutoff = _utc(evaluation_start)
    baseline = {}
    for w in windows:
        start = _utc(w["start"])
        if start + WINDOW_WIDTH > cutoff:
            raise ValueError("Training window overlaps or follows the evaluation cutoff")
        if start.minute % 2 or start.second or start.microsecond:
            raise ValueError("Expected aligned two-minute windows")
        key = (start, w["service"])
        counts = _counts(w)
        if counts is None or w.get("rule_families"):
            raise ValueError("Training requires complete healthy windows")
        if key in baseline:
            raise ValueError("Duplicate training window")
        baseline[key] = counts
    if not 32 <= len(baseline) <= 5_760:
        raise ValueError("Expected 32–5760 observed service windows in a healthy synthetic day")
    keys = sorted(baseline)
    if keys[-1][0] + WINDOW_WIDTH - keys[0][0] > timedelta(days=1):
        raise ValueError("Expected baseline windows from a single day")
    payload = json.dumps([baseline[k] for k in keys], separators=(",", ":"))
    # CREATE_MODEL2 executes its own query and cannot bind an outer cursor's
    # variables. The JSON here contains only bounded integers and punctuation.
    # Each literal fits the standard Oracle SQL 4000-byte literal limit.
    source = " || ".join(f"TO_CLOB('{payload[i:i + 3000]}')" for i in range(0, len(payload), 3000))
    query = "SELECT case_id, " + _USING + " FROM " + _TABLE.format(source)
    with connection.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM user_mining_models WHERE model_name=:name", name=name)
        if cur.fetchone()[0]:
            raise ValueError("The designated model name already exists")
        import oracledb
        cur.setinputsizes(build_query=oracledb.DB_TYPE_CLOB)
        cur.execute("""DECLARE settings DBMS_DATA_MINING.SETTING_LIST;
            BEGIN
              settings(DBMS_DATA_MINING.ALGO_NAME) := DBMS_DATA_MINING.ALGO_SUPPORT_VECTOR_MACHINES;
              settings(DBMS_DATA_MINING.PREP_AUTO) := DBMS_DATA_MINING.PREP_AUTO_ON;
              settings(DBMS_DATA_MINING.SVMS_KERNEL_FUNCTION) := DBMS_DATA_MINING.SVMS_GAUSSIAN;
              settings(DBMS_DATA_MINING.SVMS_OUTLIER_RATE) := '0.01';
              DBMS_DATA_MINING.CREATE_MODEL2(model_name=>:name,
                mining_function=>DBMS_DATA_MINING.CLASSIFICATION, data_query=>:build_query,
                set_list=>settings, case_id_column_name=>'CASE_ID', target_column_name=>NULL);
            END;""", name=name, build_query=query)
    return {"model": name, "features": list(FEATURES), "feature_version": FEATURE_VERSION,
            "training_windows": len(keys), "training_start": keys[0][0].isoformat(),
            "training_end_exclusive": (keys[-1][0] + WINDOW_WIDTH).isoformat(),
            "evaluation_start": cutoff.isoformat(), "outlier_rate": 0.01,
            "kernel": "gaussian", "training_counts_sha256": sha256(payload.encode()).hexdigest()}
