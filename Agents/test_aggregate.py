import unittest
from unittest.mock import Mock
from Agents.models import Plan, Window
from Agents.oracle_evidence import OracleEvidence
from Agents.ports import AccessPolicy
from RAG.retrieval.models import DatasetInfo, TimeWindow

class AggregateTests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_count_requires_complete_coverage_and_non_null_ids(self):
        window=Window(start='2026-12-15T14:15:00+05:30',end='2026-12-15T14:45:00+05:30')
        plan=Plan(window=window,services=['ledger-svc'],search_query='ledger retries')
        policy=AccessPolicy('user',frozenset({'D'}),frozenset({'ledger-svc'}),frozenset({'demo'}),window,True)
        store=Mock()
        store.dataset.return_value=DatasetInfo(dataset_id='D',model='m',dimensions=1,region='r',services=['ledger-svc'],window=TimeWindow.model_validate(window.model_dump()),coverage_verified=True)
        store.table.return_value='PLP1_R_EVENTS'; store.read.return_value=[(312,312,312)]
        evidence=OracleEvidence(None,None,None,store=store,models=Mock())
        result=await evidence.count_distinct('D',plan,policy,service='ledger-svc',event_name='ledger_retry_exhausted',field='payment_id')
        self.assertEqual(result['value'],312)
        sql,binds=store.read.call_args.args
        self.assertIn('count(distinct',sql.lower()); self.assertEqual(binds['event_name'],'ledger_retry_exhausted')
        store.read.return_value=[(312,311,311)]
        with self.assertRaisesRegex(ValueError,'incomplete'):
            await evidence.count_distinct('D',plan,policy,service='ledger-svc',event_name='ledger_retry_exhausted',field='payment_id')
        with self.assertRaises(ValueError):
            await evidence.count_distinct('D',plan,policy,service='ledger-svc',event_name='x',field='malicious')
        store.dataset.return_value=store.dataset.return_value.model_copy(update={'coverage_verified':False})
        with self.assertRaisesRegex(ValueError,'coverage'):
            await evidence.count_distinct('D',plan,policy,service='ledger-svc',event_name='ledger_retry_exhausted',field='payment_id')
