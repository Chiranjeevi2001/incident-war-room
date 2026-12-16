import unittest
from typing import TypedDict
from types import SimpleNamespace

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from API.app import recovery_decision


class State(TypedDict):
    status: str


def review(state):
    interrupt({'type': 'report_review'})
    interrupt({'type': 'report_review'})
    return {'status': 'completed'}


class RecoveryCheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_write_recovery_for_each_pause_type(self):
        kinds = ('clarification', 'remediation_review', 'runbook_gap', 'runbook_publication', 'report_review', 'confirm_report_edit', 'followup_consent')
        for kind in kinds:
            with self.subTest(kind=kind):
                def pause(state):
                    interrupt({'type':kind})
                    return {'status':'completed'}
                builder = StateGraph(State)
                builder.add_node('pause',pause); builder.add_edge(START,'pause'); builder.add_edge('pause',END)
                graph = builder.compile(checkpointer=InMemorySaver())
                config = {'configurable':{'thread_id':'case-'+kind}}
                await graph.ainvoke({'status':'investigating'},config)
                snapshot = await graph.aget_state(config)
                pending={'checkpoint_id':snapshot.config['configurable']['checkpoint_id'],
                         'interrupt_id':snapshot.interrupts[0].id,'resume_marker':None,'answer':'decision'}
                inv=SimpleNamespace(graph=graph)
                self.assertEqual((await recovery_decision(inv,config['configurable']['thread_id'],pending))[0],'replay')
                await graph.checkpointer.aput_writes(snapshot.config,[('__resume__','decision')], '00000000-0000-0000-0000-000000000000')
                self.assertEqual((await recovery_decision(inv,config['configurable']['thread_id'],pending))[0],'continue')
                await graph.ainvoke(None,config)
                self.assertEqual((await recovery_decision(inv,config['configurable']['thread_id'],pending))[0],'advanced')

    async def test_new_interrupt_with_same_type_is_not_replayed(self):
        builder = StateGraph(State)
        builder.add_node('review', review)
        builder.add_edge(START, 'review')
        builder.add_edge('review', END)
        graph = builder.compile(checkpointer=InMemorySaver())
        config = {'configurable': {'thread_id': 'recovery-test'}}
        await graph.ainvoke({'status':'investigating'}, config)
        first = await graph.aget_state(config)
        pending = {'checkpoint_id':first.config['configurable']['checkpoint_id'], 'interrupt_id':first.interrupts[0].id, 'resume_marker':None, 'answer':'first'}
        inv = SimpleNamespace(graph=graph)
        self.assertEqual((await recovery_decision(inv, 'recovery-test', pending))[0], 'replay')
        await graph.checkpointer.aput_writes(first.config, [('__resume__','first')], '00000000-0000-0000-0000-000000000000')
        self.assertEqual((await recovery_decision(inv, 'recovery-test', pending))[0], 'continue')
        await graph.ainvoke(None, config)
        second = await graph.aget_state(config)
        self.assertNotEqual(first.interrupts[0].id, second.interrupts[0].id)
        self.assertEqual((await recovery_decision(inv, 'recovery-test', pending))[0], 'advanced')
        await graph.ainvoke(Command(resume='second'), config)
        self.assertEqual((await recovery_decision(inv, 'recovery-test', pending))[0], 'advanced')
