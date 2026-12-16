import unittest
from evaluation.golden import score

class FakeStore:
    def table(self, name): return name
    def read(self, sql, binds):
        assert ':window_start' in sql and ':window_end' in sql
        assert 'window_start' in binds and 'window_end' in binds
        return [('e','fraud-svc',{'fields':{'event':'pool_exhausted'}})]

class GoldenScoringTests(unittest.TestCase):
    def test_citation_validity_and_recall_are_measured_from_ids(self):
        row={'case':'P1','status':'completed','before_ids':['e'],'after_ids':[],
             'citations':['e','missing'],'timeline_ids':['e'],'answer':'Result'}
        result=score([row],FakeStore(),'D')[0]
        self.assertEqual(result['citation_validity'],.5)
        self.assertEqual(result['recall_before_at_12'],1.0)
        self.assertEqual(result['recall_after_at_12'],0.0)
        self.assertFalse(result['root_cause_keyword_match'])
