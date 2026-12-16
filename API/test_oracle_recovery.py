"""Opt-in Oracle checkpoint recovery matrix; configure a dedicated test user."""
import os
import unittest
from types import SimpleNamespace
from typing import TypedDict
from uuid import uuid4

import oracledb
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver
from Agents.runtime import pool_options
from API.app import capture_action, recovery_decision

class State(TypedDict):
    status: str

@unittest.skipUnless(os.getenv('PAYLOOM_ORACLE_RECOVERY_TEST') == '1', 'requires a dedicated Oracle test schema')
class OracleRecoveryMatrix(unittest.IsolatedAsyncioTestCase):
    async def test_each_pause_before_and_after_resume_write(self):
        pool=oracledb.create_pool_async(**pool_options('PAYLOOM_CHECKPOINT_DB'))
        saver=AsyncOracleSaver(pool)
        threads=[]
        try:
            await saver.setup()
            for kind in ('clarification','remediation_review','runbook_gap','runbook_publication','report_review','confirm_report_edit','followup_consent'):
                with self.subTest(kind=kind):
                    def node(state):
                        interrupt({'type':kind,'question':'test'})
                        return {'status':'completed'}
                    builder=StateGraph(State); builder.add_node('node',node); builder.add_edge(START,'node'); builder.add_edge('node',END)
                    graph=builder.compile(checkpointer=saver); investigator=SimpleNamespace(graph=graph)
                    thread='recovery-test-'+str(uuid4()); threads.append(thread)
                    config={'configurable':{'thread_id':thread}}
                    await graph.ainvoke({'status':'investigating'},config)
                    snapshot=await graph.aget_state(config); action=await capture_action(investigator,thread,snapshot)
                    pending={'checkpoint_id':action['checkpoint_id'],'interrupt_id':action['interrupt_id'],
                             'resume_marker':action['resume_marker'],'answer':'test decision'}
                    self.assertEqual((await recovery_decision(investigator,thread,pending))[0],'replay')
                    await saver.aput_writes(snapshot.config,[('__resume__','test decision')], '00000000-0000-0000-0000-000000000000')
                    self.assertEqual((await recovery_decision(investigator,thread,pending))[0],'continue')
                    await graph.ainvoke(None,config)
                    self.assertEqual((await recovery_decision(investigator,thread,pending))[0],'advanced')
        finally:
            for thread in threads:
                await saver.adelete_thread(thread)
            await pool.close()
