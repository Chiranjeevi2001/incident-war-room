"""Local replay edge and restart regressions. No provider connection is created."""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from fastapi.testclient import TestClient

from Application.proactive_svm import FEATURE_VERSION, FEATURES, heldout_inputs_digest
from evaluation.proactive_replay import create_app, score_reader
from syntheticDataGenerator.payloom.events import IST
from syntheticDataGenerator.payloom.incidents import incident_events
from syntheticDataGenerator.payloom.json_logs import event_record


class ReplayTests(unittest.TestCase):
    def test_scores_require_same_window_features_and_missingness(self):
        win = dict(start='2026-10-14T00:00:00Z',service='payments-svc',coverage='observed',features=dict(event_count=20))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'receipt.json'
            score = dict(model='PLSVM_TEST',verdict='normal',reason=None,score=0.1)
            artifact = dict(training_day_ist='2026-10-13', model='PLSVM_TEST', feature_version=FEATURE_VERSION,
                            features=list(FEATURES), windows=[dict(start=win['start'],service=win['service'],**score)],
                            heldout_inputs_sha256=heldout_inputs_digest([win]))
            path.write_text(json.dumps(artifact))
            def match(w):
                return score_reader(path, [dict(windows=[w])])
            self.assertEqual(match(win)([win]), [score])
            for features in [dict(event_count=21),dict(event_count=20,error_count=0)]:
                with self.assertRaisesRegex(ValueError, 'input counts'):
                    match(dict(win,features=features))

    def test_ready_dispatch_checkpoint_restart_and_human_rejection(self):
        def await_status(client, path, matches):
            end = monotonic()+8
            while monotonic()<end:
                response = client.get(path)
                self.assertEqual(response.status_code,200,response.text)
                result=response.json()
                if matches(result):
                    return result
                sleep(.05)
            self.fail(f'Graph did not reach expected state at {path}')
        with TemporaryDirectory() as tmp:
            private = Path(tmp)
            source = private/'replay.jsonl'
            with source.open('w') as f:
                for i,e in enumerate(incident_events(datetime(2026,10,13,tzinfo=IST),0),1):
                    key=f'synthetic/payloom/{e.service}/{e.timestamp.date()}_log.jsonl'
                    f.write(json.dumps(dict(event_id=f'E{i}',source_id=e.service,object_key=key,line=i,record=event_record(e)))+'\n')
            def client():
                return TestClient(create_app(source,private,wait_for_ready=True),base_url='http://localhost')
            with client() as http:
                self.assertEqual(http.get('/api/v1/proactive').json()['cases'],[])
                (private/'publish-ready').touch()
                cases=await_status(http, '/api/v1/proactive', lambda p:len(p['cases'])==2 and all(
                    c['status']=='awaiting_remediation_review' for c in p['cases']))['cases']
                first,second=cases
                for case in cases:
                    self.assertLessEqual(datetime.fromisoformat(case['queued_at']), datetime.fromisoformat(case['first_finding_at']))
                    self.assertIsNone(case['review_at'])
                route='/api/v1/investigations/'+first['investigation_id']
                detail=http.get(route).json()
                self.assertTrue(detail['hypotheses'][0]['supporting_event_ids'])
                stale=dict(proposal_id=detail['current_action']['proposal_id'],expected_revision=900,decision='rejected')
                self.assertEqual(http.post(route+'/remediation-reviews',headers={'Idempotency-Key':'stale'},json=stale).status_code,409)
                foreign=second['evidence'][0]['event_id']
                self.assertEqual(http.get(route+'/evidence/'+foreign).status_code,404)
            with client() as http:
                again=http.get(route).json()
                self.assertEqual(again['current_action'],detail['current_action'])
                answer=dict(stale,expected_revision=detail['revision'])
                self.assertEqual(http.post(route+'/remediation-reviews',headers={'Idempotency-Key':'reject'},json=answer).status_code,202)
                result=await_status(http,route,lambda r:r['status']=='awaiting_report_review')
                self.assertTrue(result['report']['cited_event_ids'])
                page=http.get('/api/v1/proactive').json()
                self.assertEqual({c['investigation_id'] for c in page['cases']},{first['investigation_id'],second['investigation_id']})
                reviewed = next(c for c in page['cases'] if c['investigation_id'] == first['investigation_id'])
                self.assertLessEqual(datetime.fromisoformat(reviewed['first_finding_at']), datetime.fromisoformat(reviewed['review_at']))
                self.assertIsNone(next(c for c in page['cases'] if c['investigation_id'] == second['investigation_id'])['review_at'])
