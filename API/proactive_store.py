"""Local case inbox for a single authorized feed. Graph reports stay in the graph store."""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from random import uniform
from pathlib import Path
import sqlite3
import time

from Application import proactive_rules
from Application.proactive_rules import EPISODE_GAP, WINDOW, detect_episodes, instant, window_start


def now():
    return datetime.now(timezone.utc).isoformat()


def as_utc(stamp):
    value = datetime.fromisoformat(stamp)
    if value.utcoffset() is None:
        raise ValueError("Expected an offset-aware timestamp")
    return value.astimezone(timezone.utc).isoformat()


LANDING_FAMILIES = {
    "gateway_504_pct": proactive_rules.AVAILABILITY, "payment_success_pct": proactive_rules.AVAILABILITY,
    "p95_ms": proactive_rules.LATENCY, "worker_utilization": proactive_rules.LATENCY,
}
OVERVIEW_RUN_LIMIT = 20
OVERVIEW_TRIGGER_LIMIT = 40


class Inbox:
    def __init__(self, directory, feed_id, mode):
        self.mode = mode
        self.feed_id = feed_id
        self.path = Path(directory) / (sha256(f"{mode}:{feed_id}".encode()).hexdigest() + ".sqlite3")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS snapshots (
                    dataset TEXT PRIMARY KEY, published TEXT NOT NULL, ingested TEXT);
                CREATE TABLE IF NOT EXISTS windows (
                    dataset TEXT, service TEXT, start TEXT, window_json TEXT NOT NULL,
                    rule TEXT NOT NULL, svm TEXT, verdict TEXT DEFAULT 'unavailable',
                    PRIMARY KEY(dataset, service, start));
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY, dataset TEXT NOT NULL, family TEXT NOT NULL,
                    start TEXT NOT NULL, last_trigger TEXT NOT NULL, recovered TEXT,
                    episode TEXT NOT NULL, investigation TEXT, state TEXT DEFAULT 'pending',
                    attempts INTEGER DEFAULT 0, retry_at REAL DEFAULT 0, dispatched TEXT);
                CREATE TABLE IF NOT EXISTS signals (
                    version TEXT, family TEXT, event_id TEXT, case_id TEXT NOT NULL, PRIMARY KEY(version,family,event_id));
                CREATE TABLE IF NOT EXISTS snapshot_overviews (
                    dataset TEXT PRIMARY KEY, ready_utc TEXT NOT NULL, summary TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS overview_by_ready ON snapshot_overviews(ready_utc DESC, dataset);
                CREATE INDEX IF NOT EXISTS win_time ON windows(start, service);
                CREATE INDEX IF NOT EXISTS cases_by_family ON cases(family,last_trigger);
                CREATE INDEX IF NOT EXISTS cases_by_recovery ON cases(family,recovered) WHERE recovered IS NOT NULL;
            """)

        # Upgrade previously projected inboxes atomically; workers can restart concurrently.
        with self.db(write=True) as db:
            if "version" not in {column["name"] for column in db.execute("PRAGMA table_info(signals)")}:
                db.execute("ALTER TABLE signals RENAME TO legacy_signals")
                db.execute("""CREATE TABLE signals (version TEXT, family TEXT, event_id TEXT,
                    case_id TEXT NOT NULL, PRIMARY KEY(version,family,event_id))""")
                db.execute("""INSERT INTO signals SELECT json_extract(c.episode,'$.rule_version'),
                    s.family,s.event_id,s.case_id FROM legacy_signals s JOIN cases c ON c.id=s.case_id""")
                db.execute("DROP TABLE legacy_signals")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_observations'").fetchone():
                db.execute("""CREATE TABLE case_observations (case_id TEXT NOT NULL, dataset TEXT NOT NULL,
                    reason TEXT NOT NULL, PRIMARY KEY(case_id,dataset))""")
                # The older schema retained only the originating snapshot for each case.
                db.execute("INSERT INTO case_observations SELECT id,dataset,'new_case' FROM cases")

            db.execute("CREATE INDEX IF NOT EXISTS observations_by_dataset ON case_observations(dataset,case_id)")
            # Materialize the bounded landing projections once for pre-overview inboxes.
            # Exact log coverage was not retained by older snapshots.
            for row in db.execute("""SELECT s.dataset,s.published FROM snapshots s
                LEFT JOIN snapshot_overviews v ON v.dataset=s.dataset WHERE v.dataset IS NULL"""):
                windows = [json.loads(w[0]) for w in db.execute(
                    "SELECT window_json FROM windows WHERE dataset=?", (row["dataset"],))]
                self._save_overview(db, row["dataset"], row["published"], None, windows, detect_episodes(windows))

    @contextmanager
    def db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def contains(self, dataset):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM snapshots WHERE dataset=?", (dataset,)).fetchone())

    def project(self, receipt):
        if receipt.get("feed_id", self.feed_id) != self.feed_id:
            raise ValueError("Receipt outside configured feed")
        dataset = receipt["dataset_id"]
        windows = receipt["windows"]
        with self.db(write=True) as db:
            if db.execute("SELECT 1 FROM snapshots WHERE dataset=?", (dataset,)).fetchone():
                return
            episodes = detect_episodes(windows)
            flagged = {(k["service"], as_utc(k["start"])) for e in episodes for k in e["window_keys"]}
            for w in windows:
                service, start = w["service"], as_utc(w["start"])
                rule = "flagged" if (service,start) in flagged else "clear"
                if rule == "clear" and not w["features"].get("event_count"):
                    rule = "unknown"
                db.execute("INSERT INTO windows(dataset, service, start, window_json, rule) VALUES (?,?,?,?,?)",
                           (dataset, service, start, json.dumps(w), rule))
            normals = sorted((m for w in windows for m in w["measurements"] if m["state"] == "normal"),
                             key=lambda m: as_utc(m["timestamp"]))
            i = 0
            for e in sorted(episodes,key=lambda e:as_utc(e["start"])):
                while i < len(normals) and as_utc(normals[i]["timestamp"]) < as_utc(e["start"]):
                    self._additional_recovery(db,normals[i])
                    i += 1
                self._merge_episode(db, dataset, e)
            for measurement in normals[i:]:
                self._additional_recovery(db,measurement)
            db.execute("INSERT INTO snapshots VALUES (?,?,?)",
                       (dataset, receipt["ready_at"], receipt["ingested_at"]))
            self._save_overview(db, dataset, receipt["ready_at"], receipt.get("coverage"), windows, episodes)

    def _merge_episode(self, db, dataset, episode):
        triggers = sorted(episode["triggers"], key=lambda t: (as_utc(t["timestamp"]), t["event_id"]))
        family, version = episode["family"], episode["rule_version"]
        ids = json.dumps([t["event_id"] for t in triggers])
        owners = dict(db.execute("""SELECT event_id,case_id FROM signals WHERE version=? AND family=?
            AND event_id IN (SELECT value FROM json_each(?))""", (version, family, ids)))
        for case_id in set(owners.values()):
            self._observe(db, case_id, dataset, "same_signal")
        fresh = [t for t in triggers if t["event_id"] not in owners]

        # A later snapshot can omit a recovery that the inbox has already observed.
        # Split around those boundaries before testing temporal proximity.
        if fresh:
            radius = EPISODE_GAP + WINDOW
            lower = (window_start(instant(fresh[0]["timestamp"])) - radius).isoformat()
            upper = (window_start(instant(fresh[-1]["timestamp"])) + radius + WINDOW).isoformat()
            boundaries = [r[0] for r in db.execute("""SELECT recovered FROM cases WHERE family=?
                AND json_extract(episode,'$.rule_version')=? AND recovered>=? AND recovered<?
                ORDER BY recovered""", (family, version, lower, upper))]
            groups = []
            for trigger in fresh:
                stamp = as_utc(trigger["timestamp"])
                band = bisect_right(boundaries, stamp)
                slot = window_start(instant(stamp))
                if not groups or band != previous_band or slot - previous_slot > radius:
                    groups.append([])
                groups[-1].append(trigger)
                previous_band, previous_slot = band, slot
            for group in groups:
                self._admit_fresh(db, dataset, episode, group, boundaries)

        # A repeated signal may carry recovery evidence that was missing in the first receipt.
        for measurement in episode["recoveries"]:
            self._additional_recovery(db, measurement, version)

    @staticmethod
    def _observe(db, case_id, dataset, reason):
        # A mixed snapshot that repeats old events and adds new ones counts once.
        db.execute("""INSERT INTO case_observations VALUES(?,?,?)
            ON CONFLICT(case_id,dataset) DO UPDATE SET reason=excluded.reason
            WHERE case_observations.reason='same_signal' AND excluded.reason='same_episode'""",
                   (case_id, dataset, reason))

    def _admit_fresh(self, db, dataset, episode, triggers, boundaries):
        family, version = episode["family"], episode["rule_version"]
        start, end = as_utc(triggers[0]["timestamp"]), as_utc(triggers[-1]["timestamp"])
        radius = EPISODE_GAP + WINDOW
        lower = (window_start(instant(start)) - radius).isoformat()
        upper = (window_start(instant(end)) + radius + WINDOW).isoformat()
        rows = db.execute("""SELECT * FROM cases WHERE family=? AND last_trigger>=?
            AND json_extract(episode,'$.rule_version')=? AND json_extract(episode,'$.triggers[0].timestamp')<?""",
                          (family, lower, version, upper))
        band = bisect_right(boundaries, start)
        matches = []
        for row in rows:
            if bisect_right(boundaries, row["last_trigger"]) != band:
                continue
            if row["recovered"]:
                prior = json.loads(row["episode"])
                # A late observation can belong to the closed interval only when its
                # metric was demonstrably recovered after that observation.
                if start < as_utc(prior["triggers"][0]["timestamp"]) or end >= row["recovered"]:
                    continue
                last_normal = {}
                for normal in prior["recoveries"]:
                    metric = normal["metric"]
                    last_normal[metric] = max(last_normal.get(metric, ""), as_utc(normal["timestamp"]))
                if any(last_normal.get(t["metric"], "") < as_utc(t["timestamp"]) for t in triggers):
                    continue
            matches.append(row)
        if len(matches) == 1:
            existing = matches[0]
            case_id = existing["id"]
            merged = json.loads(existing["episode"])
            reason = "same_episode"
        else:
            # If more than one earlier episode is plausible, establish a separate case.
            case_id = sha256(json.dumps([self.feed_id,self.mode,version,family,triggers[0]["event_id"]]).encode()).hexdigest()
            services = {t["service"] for t in triggers}
            service = "api-gateway" if "api-gateway" in services else triggers[0]["service"]
            merged = dict(episode, service=service, triggers=[], recoveries=[], start=start)
            db.execute("INSERT INTO cases(id,dataset,family,start,last_trigger,episode) VALUES(?,?,?,?,?,?)",
                       (case_id, dataset, family, start, end, json.dumps(merged)))
            reason = "new_case"
        merged["triggers"] = sorted(merged["triggers"] + triggers, key=lambda t: (as_utc(t["timestamp"]), t["event_id"]))
        merged["services"] = sorted({t["service"] for t in merged["triggers"]})
        merged["end"] = as_utc(merged["triggers"][-1]["timestamp"])
        slots = {(window_start(instant(t["timestamp"])).isoformat(), t["service"]) for t in merged["triggers"]}
        merged["window_keys"] = [dict(start=slot, service=service) for slot, service in sorted(slots)]
        db.execute("UPDATE cases SET episode=?,last_trigger=?,recovered=? WHERE id=?",
                   (json.dumps(merged), merged["end"], self._recovery(merged), case_id))
        db.executemany("INSERT INTO signals(version,family,event_id,case_id) VALUES(?,?,?,?)",
                       [(version, family, t["event_id"], case_id) for t in triggers])
        self._observe(db, case_id, dataset, reason)

    @staticmethod
    def _recovery(episode):
        pending = set()
        recovery = None
        observations = [(v, True) for v in episode["triggers"]] + [(v, False) for v in episode["recoveries"]]
        for v, breach in sorted(observations, key=lambda pair: (as_utc(pair[0]["timestamp"]), not pair[1])):
            if breach:
                pending.add(v["metric"])
                recovery = None
            else:
                pending.discard(v["metric"])
                if not pending:
                    recovery = as_utc(v["timestamp"])
        return recovery

    def _additional_recovery(self, db, m, version=None):
        # A separate snapshot may contain only recovery measurements.
        stamp = as_utc(m["timestamp"])
        for row in db.execute("""SELECT id,episode FROM cases WHERE recovered IS NULL
                AND json_extract(episode,'$.rule_version')=?
                AND json_extract(episode,'$.triggers[0].timestamp')<=? ORDER BY last_trigger DESC""",
                              (version or proactive_rules.RULE_VERSION, stamp)):
            e = json.loads(row["episode"])
            if not any(t["metric"] == m["metric"] and as_utc(t["timestamp"]) <= stamp for t in e["triggers"]):
                continue
            if m["event_id"] not in {v["event_id"] for v in e["recoveries"]}:
                e["recoveries"].append(m)
                db.execute("UPDATE cases SET episode=?,recovered=? WHERE id=?",
                           (json.dumps(e),self._recovery(e),row["id"]))
            break

    def next_start(self):
        with self.db(write=True) as db:
            item = db.execute("""SELECT * FROM cases WHERE investigation IS NULL
                                 AND (attempts<8 OR state='dispatching')
                                 AND retry_at<=? ORDER BY start LIMIT 1""",(time.time(),)).fetchone()
            if item:
                db.execute("UPDATE cases SET state='dispatching', attempts=MIN(attempts+1,8), retry_at=? WHERE id=?",
                           (time.time()+60,item["id"]))
                return dict(item)

    def start_result(self, case_id, investigation=None, status="retrying"):
        with self.db(write=True) as db:
            if investigation:
                db.execute("UPDATE cases SET investigation=?,state='linked',dispatched=? WHERE id=? AND investigation IS NULL",
                           (investigation,now(),case_id))
            else:
                row = db.execute("SELECT attempts FROM cases WHERE id=?",(case_id,)).fetchone()
                db.execute("UPDATE cases SET state=?,retry_at=? WHERE id=? AND investigation IS NULL",
                           (status if row[0]<8 else "dispatch_failed",time.time()+min(300,2**row[0])*uniform(0.8,1.2),case_id))

    def retry_failed(self, case_id):
        """Let a local operator retry a terminal dispatch using the original idempotency key."""
        with self.db(write=True) as db:
            return db.execute("""UPDATE cases SET state='pending',attempts=0,retry_at=0
                WHERE id=? AND state='dispatch_failed' AND investigation IS NULL""", (case_id,)).rowcount == 1

    def next_windows(self, count=200):
        with self.db() as db:
            return [(row[0],json.loads(row[1])) for row in db.execute(
                "SELECT dataset,window_json FROM windows WHERE svm IS NULL ORDER BY start,service LIMIT ?",(count,))]

    def set_scores(self, dataset_windows, scores):
        if len(scores) != len(dataset_windows):
            raise ValueError("Expected exactly one SVM result per input window")
        with self.db(write=True) as db:
            for (dataset,w),score in zip(dataset_windows,scores):
                if score["verdict"] not in {"normal","flagged","unavailable"}:
                    raise ValueError("Unexpected SVM verdict")
                db.execute("UPDATE windows SET svm=?,verdict=? WHERE dataset=? AND service=? AND start=?",
                           (json.dumps(score),score["verdict"],dataset,w["service"],as_utc(w["start"])))

    @staticmethod
    def _save_overview(db, dataset, ready_at, coverage, windows, episodes):
        # Persist actual triggering event IDs before the case accumulates later signals.
        # A high latency reading alone can be unpaired and must not gain a case link.
        trigger_keys = {(e["family"], t["event_id"]) for e in episodes for t in e["triggers"]}
        owners = defaultdict(list)
        if trigger_keys:
            for row in db.execute("""WITH requested AS (
                    SELECT json_extract(value,'$[0]') AS family,json_extract(value,'$[1]') AS event_id FROM json_each(?))
                SELECT s.family,s.event_id,c.id FROM requested r
                JOIN case_observations o ON o.dataset=?
                JOIN cases c ON c.id=o.case_id AND c.family=r.family
                JOIN signals s ON s.version=json_extract(c.episode,'$.rule_version')
                     AND s.family=r.family AND s.event_id=r.event_id AND s.case_id=c.id
                ORDER BY c.id""", (json.dumps(sorted(trigger_keys)), dataset)):
                owners[row["family"], row["event_id"]].append(row["id"])
        latest, triggers = {}, {}
        for window in windows:
            for m in window["measurements"]:
                metric = m["metric"]
                if metric not in LANDING_FAMILIES:
                    continue
                reading = {k: m[k] for k in ("event_id", "service", "timestamp", "metric",
                                               "values", "state", "object_key", "line")}
                reading["threshold"] = proactive_rules.measurement_threshold(metric, reading["values"])
                event_id = reading["event_id"]
                trigger_key = (LANDING_FAMILIES[metric], event_id)
                reading["case_ids"] = owners.get(trigger_key, [])
                order = (reading["timestamp"], event_id)
                if metric not in latest or order > latest[metric][0]:
                    latest[metric] = (order, reading)
                if trigger_key in trigger_keys:
                    triggers[metric, event_id] = reading

        ordered = sorted(triggers.values(), key=lambda r: (r["timestamp"], r["event_id"]), reverse=True)
        summary = dict(coverage=coverage, window_start=min((w["start"] for w in windows), default=None),
                       window_end=max((w["end"] for w in windows), default=None), window_count=len(windows),
                       event_count=sum(w["features"].get("event_count", 0) for w in windows),
                       flagged_windows=sum(bool(w["rule_families"]) for w in windows),
                       trigger_count=len(ordered), triggers=ordered[:OVERVIEW_TRIGGER_LIMIT],
                       latest=[v[1] for v in latest.values()])
        db.execute("INSERT INTO snapshot_overviews VALUES (?,?,?)",
                   (dataset, as_utc(ready_at), json.dumps(summary, separators=(",", ":"))))

    def overview(self):
        # Independent of /proactive window pagination. Snapshot summaries stay small even
        # when a two-day receipt has thousands of windows. Only graph IDs resolve at read time.
        runs, signals = [], {}
        with self.db() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT v.dataset,v.ready_utc,v.summary,s.ingested FROM snapshot_overviews v
                JOIN snapshots s ON s.dataset=v.dataset ORDER BY v.ready_utc DESC,v.dataset LIMIT ?""",
                              (OVERVIEW_RUN_LIMIT,)).fetchall()
            observations = defaultdict(dict)
            for obs in db.execute("""SELECT o.dataset,o.case_id,o.reason,c.family,c.investigation,
                    json_extract(c.episode,'$.summary') AS summary FROM case_observations o
                JOIN cases c ON c.id=o.case_id
                WHERE o.dataset IN (SELECT value FROM json_each(?))""",
                                  (json.dumps([row["dataset"] for row in rows]),)):
                observations[obs["dataset"]][obs["case_id"]] = dict(
                    case_id=obs["case_id"], investigation_id=obs["investigation"], reason=obs["reason"],
                    family=obs["family"], summary=obs["summary"])
            for row in rows:
                dataset = row["dataset"]
                links = observations[dataset]
                run = json.loads(row["summary"])
                newest = run.pop("latest")
                for reading in newest + run["triggers"]:
                    reading["dataset_id"] = dataset
                    reading["links"] = [links[i] for i in reading.pop("case_ids") if i in links]
                opened = sum(link["reason"] == "new_case" for link in links.values())
                run.update(dataset_id=dataset, ready_at=row["ready_utc"], ingested_at=row["ingested"],
                           new_cases=opened, reused_cases=len(links) - opened)
                runs.append(run)
                for reading in newest:
                    metric = reading["metric"]
                    order = (reading["timestamp"], reading["event_id"])
                    # READY rows are newest first. Exact replays retain the most recent receipt's link.
                    if metric not in signals or order > signals[metric][0]:
                        signals[metric] = (order, reading)
        return dict(available=True, mode=self.mode, runs=runs, signals=[v[1] for v in signals.values()])

    def page(self, start, end, service, rule, shadow, limit, offset, case_id=None):
        filters, args = [], []
        for clause, value in (("start>=?",start),("start<?",end),("service=?",service),("rule=?",rule),("verdict=?",shadow)):
            if value is not None:
                filters.append(clause)
                args.append(value)
        if case_id:
            filters.append("0=1")
        where = (" WHERE "+" AND ".join(filters)) if filters else ""
        with self.db() as db:
            tally = db.execute("SELECT count(*), count(CASE WHEN rule='flagged' THEN 1 END), count(CASE WHEN verdict='flagged' THEN 1 END) FROM windows"+where,args).fetchone()
            windows = []
            for r in db.execute("SELECT * FROM windows"+where+" ORDER BY start DESC,service,dataset LIMIT ? OFFSET ?",[*args,limit,offset]):
                w = json.loads(r["window_json"])
                w.update(dataset_id=r["dataset"],rule=r["rule"],shadow=json.loads(r["svm"]) if r["svm"] else
                         {"verdict":"unavailable","reason":"Awaiting shadow evaluation","score":None,"model":None})
                windows.append(w)
            cases = []
            select_cases = "SELECT c.*,s.ingested,s.published FROM cases c JOIN snapshots s ON s.dataset=c.dataset"
            if case_id:
                select_cases += " WHERE c.id=?"
            rows = db.execute(select_cases+" ORDER BY c.start DESC LIMIT 100", (case_id,) if case_id else ()).fetchall()
            by_case = defaultdict(list)
            for row in db.execute("""SELECT o.case_id,o.dataset,o.reason FROM case_observations o
                    JOIN snapshots s ON s.dataset=o.dataset
                    WHERE o.case_id IN (SELECT value FROM json_each(?))
                    ORDER BY o.reason!='new_case',s.published,o.dataset""",
                                  (json.dumps([c["id"] for c in rows]),)):
                by_case[row["case_id"]].append(dict(dataset_id=row["dataset"], reason=row["reason"]))
            for row in rows:
                observations = by_case[row["id"]]
                reuse = dict(observations=observations, reused_snapshot_count=sum(o["reason"] != "new_case" for o in observations))
                e = json.loads(row["episode"])
                inv = row["investigation"]
                cases.append(dict(id=row["id"],dataset_id=row["dataset"],family=e["family"],service=e["service"],
                                  services=e["services"],start=row["start"],recovered=row["recovered"],summary=e["summary"],
                                  status=row["state"],investigation_id=inv,mode=self.mode,reuse=reuse,
                                  ingested_at=row["ingested"],ready_at=row["published"],dispatched_at=row["dispatched"],
                                  detail_url=f"/v1.html?investigation={inv}&from=proactive" if inv else None,
                                  evidence=e["triggers"][:12],recoveries=e["recoveries"][:4]))
        return dict(cases=cases,windows=windows,available=True,mode=self.mode,window_total=tally[0],
                    rules_flagged=tally[1],shadow_flagged=tally[2])


if __name__ == "__main__":
    import argparse
    import os
    from RAG.ingestion.proactive_feed import configured_feed

    parser = argparse.ArgumentParser(description="Retry a failed local dispatch in the configured feed.")
    parser.add_argument("--retry-failed", metavar="CASE_ID", required=True)
    args = parser.parse_args()
    feed = configured_feed()
    if not feed:
        parser.error("Configure the feed used by the graph")
    inbox = Inbox(Path(os.getenv("PAYLOOM_PROACTIVE_DIR", "var/proactive")), feed.feed_id, "ingestion")
    if not inbox.retry_failed(args.retry_failed):
        parser.exit(1, "No failed case with this ID in the configured feed.\n")
