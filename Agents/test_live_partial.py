"""Opt-in live OCI evidence adapters with a local store and mock reasoning.

This test sends synthetic text to OCI and can incur charges. It does not test
the managed reasoning endpoint, Oracle SQL, or Oracle checkpoint persistence.
"""
import os
from pathlib import Path
import unittest

import oci
from dotenv import load_dotenv
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents import models
from Agents.guardrails import OciGuardrails
from Agents.models import IncidentState, Window
from Agents.oracle_evidence import OracleEvidence
from Agents.ports import AccessPolicy
from Agents.processing import SharedProcessing
from Agents.runtime import sdk_config
from Agents.service import Investigator
from Agents.test_integration import IncidentAgent
from RAG.retrieval.cloud import OCIModels
from RAG.retrieval.test_retrieval import MemoryStore, SERVICES, WINDOW, fixture_events


@unittest.skipUnless(os.environ.get("PAYLOOM_PARTIAL_LIVE_TEST") == "1", "set PAYLOOM_PARTIAL_LIVE_TEST=1 for billable OCI calls")
class PartialLiveIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_real_oci_adapters_with_local_evidence_and_mock_agents(self):
        env_file = Path(os.environ.get("PAYLOOM_ENV_FILE", Path(__file__).with_name(".env"))).expanduser()
        load_dotenv(env_file, override=False, interpolate=False)
        config, signer = sdk_config()
        kwargs = {"timeout": (3, 35), "retry_strategy": oci.retry.NoneRetryStrategy()}
        if signer:
            kwargs["signer"] = signer
        embed_region = os.environ["PAYLOOM_EMBEDDING_REGION"]
        guard_region = os.environ["PAYLOOM_GUARDRAILS_REGION"]
        embed_client = oci.generative_ai_inference.GenerativeAiInferenceClient(dict(config, region=embed_region), **kwargs)
        guard_client = oci.generative_ai_inference.GenerativeAiInferenceClient(dict(config, region=guard_region), **kwargs)
        ai = OCIModels(embed_client, os.environ["PAYLOOM_EMBEDDING_COMPARTMENT_OCID"], embed_region)
        evidence = OracleEvidence(None, None, None, store=MemoryStore(fixture_events()), models=ai)
        guard = OciGuardrails(guard_client, os.environ["PAYLOOM_GUARDRAILS_COMPARTMENT_OCID"])
        policy = AccessPolicy("engineer", frozenset({"D"}), frozenset(SERVICES), frozenset({"demo"}),
                              Window.model_validate(WINDOW.model_dump()), True)
        names = [n for n, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", n) for n in names]))
        app = Investigator(agent=IncidentAgent(), guardrails=guard, evidence=evidence,
                           processing=SharedProcessing(evidence), policy=policy, checkpointer=saver)
        midpoint = WINDOW.start + (WINDOW.end - WINDOW.start) / 2
        thread, _ = await app.start(IncidentState(incident_id="INC-synthetic", owner_id="engineer", dataset_id="D",
            question="Why did payments fail?", environment="demo", incident_time=midpoint))
        graph_config = {"configurable": {"thread_id": thread}}
        snapshot = await app.graph.aget_state(graph_config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "runbook_gap")
        self.assertTrue(snapshot.values["timeline"])
        self.assertTrue(all(event.original_timestamp for event in snapshot.values["timeline"]))
        await app.resume(thread, {"action": "skip"})
        snapshot = await app.graph.aget_state(graph_config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        result = await app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "approve"})
        self.assertEqual(result["status"], "completed")
