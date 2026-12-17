"""Check Oracle publication and delivery contracts without Oracle or network access."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from RAG.ingestion import proactive_feed as bridge
from RAG.ingestion.pilot import pilot_db, sample


class Duplicate(Exception):
    pass


DRIVER = SimpleNamespace(DB_TYPE_TIMESTAMP='timestamp', DB_TYPE_JSON='json', DB_TYPE_VECTOR='vector',
                         DB_TYPE_LONG='long', IntegrityError=Duplicate)
FEED = bridge.Feed('test', 'live', 'ns', 'logs', 'synthetic/payloom', ['api-gateway'])
KEY = 'synthetic/payloom/api-gateway/2026-12-01_log.jsonl'
CONFIG = dict(source_start='2026-12-01T00:00:00Z', source_end='2026-12-01T00:04:00Z', services=['api-gateway'])


class PublicationTests(TestCase):
    def setUp(self):
        self.conn = MagicMock(autocommit=False)
        self.cur = self.conn.cursor.return_value.__enter__.return_value
        self.cur.rowcount = 1
        self.cur.fetchone.return_value = (0,)
        self.s = dict(key=KEY, etag='e', sha256='a' * 64, size=124, namespace='ns', bucket='logs', version_id=None)
        rec = dict(timestamp='2026-12-01T00:00:10Z', service='api-gateway', level='WARN', trace_id='trace',
                   message='timeout rate increased', fields=dict(event='gateway_504_spike', observed_pct=23, baseline_pct=1, status=504))
        self.events = [dict(key=KEY, line=7, record=rec)]
        self.chunks = sample.build_chunks(self.events, len)
        self.chunks[0]['vector'] = [0.5] * 1536
        self.counts = dict(sources=1, events=1, chunks=1, chunk_events=1)
        for mocked in (patch.dict('sys.modules', oracledb=DRIVER), patch.object(pilot_db, 'counts', return_value=self.counts),
                       patch.object(bridge, 'configured_feed', return_value=FEED)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def load(self):
        return pilot_db.load_pilot(self.conn, CONFIG, [self.s], self.events, self.chunks)

    def test_original_refs_and_atomic_ready_receipt(self):
        receipt = self.load()
        statements = [call.args for call in self.cur.execute.call_args_list]
        self.assertIn("state='READY'", statements[-2][0])
        sql, args = statements[-1]
        self.assertIn('INSERT INTO PLP1_PROACTIVE_READY', sql)
        feed, dataset, _, ingested, payload = args
        self.assertEqual((feed, dataset), (FEED.feed_id, receipt['dataset_id']))
        self.assertIsInstance(ingested, datetime)
        window, missing = payload['windows']
        self.assertEqual(missing['coverage'], 'missing')
        ev, = window['measurements']
        sid = pilot_db.digest(['ns', 'logs', KEY, None, 'e', 'a' * 64])
        self.assertEqual((ev['source_id'], ev['event_id'], ev['object_key'], ev['line']),
                         (sid, pilot_db.digest([sid, 7]), KEY, 7))
        self.conn.commit.assert_called_once()
        self.conn.rollback.assert_not_called()

    def test_unapproved_sources_and_staging_failure(self):
        self.s['bucket'] = 'unknown'
        self.load()
        self.assertFalse(any('PROACTIVE_READY' in call.args[0] for call in self.cur.execute.call_args_list))
        self.s['bucket'] = 'logs'
        self.conn.reset_mock()
        def reject_receipt(sql, *args, **kwargs):
            if 'INSERT INTO PLP1_PROACTIVE_READY' in sql:
                raise RuntimeError('storage failure')
        self.cur.execute.side_effect = reject_receipt
        with self.assertRaisesRegex(RuntimeError, 'storage'):
            self.load()
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_ready_duplicate_never_emits_another_receipt(self):
        def duplicate(sql, *args, **kwargs):
            if 'INSERT INTO PLP1_DATASETS' in sql:
                raise Duplicate(SimpleNamespace(code=1))
        self.cur.execute.side_effect = duplicate
        self.cur.fetchone.return_value = ('READY',)
        self.assertTrue(self.load()['reused'])
        self.assertFalse(any('PROACTIVE_READY' in c.args[0] for c in self.cur.execute.call_args_list))

    def test_consumer_pin_and_ack(self):
        stamp = datetime(2026, 12, 1)
        self.cur.__iter__.return_value = iter([('d', 'm', stamp, stamp, json.dumps(dict(coverage=[], windows=[], services=[])))])
        receipt, = bridge.read_pending(self.conn, FEED, dataset_id='d', schema='EVIDENCE')
        sql, binds = self.cur.execute.call_args.args
        self.assertIn('d.manifest_sha256=r.manifest_sha256', sql)
        self.assertIn("WHERE d.state='READY' AND r.feed_id=:feed", sql)
        self.assertIn('EVIDENCE.PLP1_PROACTIVE_READY', sql)
        self.assertEqual(binds['feed'], FEED.feed_id)
        self.assertEqual(binds['dataset'], 'd')
        self.assertEqual(receipt['ready_at'], stamp.replace(tzinfo=timezone.utc).isoformat())
        bridge.acknowledge(self.conn, FEED, 'd', schema='EVIDENCE')
        self.assertIn('consumed_utc IS NULL', self.cur.execute.call_args.args[0])
        self.assertEqual(self.cur.execute.call_args.kwargs, dict(feed=FEED.feed_id, dataset='d'))
        self.conn.commit.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'schema'):
            bridge.read_pending(self.conn, FEED, schema='OTHER.NAME')

    def test_backfill_rejects_foreign_manifest_before_event_read(self):
        self.cur.fetchone.side_effect = [('m', json.dumps(CONFIG)), None]
        self.cur.fetchall.return_value = [('sid', 'ns', 'other', KEY)]
        with self.assertRaisesRegex(ValueError, 'Eligible'):
            bridge.backfill_ready(self.conn, FEED, 'd')
        self.assertFalse(any('PLP1_R_EVENTS' in c.args[0] for c in self.cur.execute.call_args_list))
        self.conn.rollback.assert_called_once()

    def test_backfill_reads_stored_ids_and_preserves_unknown_ingest_time(self):
        self.cur.fetchone.side_effect = [('m', json.dumps(CONFIG)), None]
        self.cur.fetchall.return_value = [('sid', 'ns', 'logs', KEY)]
        record = self.events[0]['record']
        self.cur.__iter__.return_value = iter([('eid', 'sid', 7, 'api-gateway', None, 'trace', 'WARN', json.dumps(record))])
        self.assertTrue(bridge.backfill_ready(self.conn, FEED, 'd'))
        _, binds = self.cur.execute.call_args.args
        self.assertIsNone(binds[3])
        self.assertEqual(binds[-1]['windows'][0]['measurements'][0]['event_id'], 'eid')
        self.conn.commit.assert_called_once()
