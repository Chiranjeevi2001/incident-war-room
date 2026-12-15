"""Start and resume a single authorized investigation."""
from contextlib import asynccontextmanager
from uuid import uuid4

from langgraph.types import Command
from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .graph import build_graph
from .models import IncidentState
from .policy import validate_request


@asynccontextmanager
async def oracle_checkpointer(connection_string):
    """Keep this context open while graph requests are being processed."""
    allowed_models = [("Agents.models", name) for name in (
        "Window", "Plan", "Chunk", "Event", "Hypothesis", "CommanderResult",
        "AnalystResult", "SkepticResult", "RunbookResult", "Report", "IncidentState",
    )]
    serializer = JsonPlusSerializer(allowed_msgpack_modules=allowed_models)
    async with AsyncOracleSaver.from_conn_string(connection_string, serde=serializer) as saver:
        await saver.setup()
        yield saver


class Investigator:
    def __init__(self, *, agent, guardrails, evidence, processing, policy, checkpointer):
        self.policy = policy
        self.graph = build_graph(agent=agent, guardrails=guardrails, evidence=evidence,
                                 processing=processing, policy=policy, checkpointer=checkpointer)

    async def start(self, request: IncidentState):
        validate_request(request, self.policy)
        # Only request fields cross the API trust boundary.
        request = IncidentState(
            incident_id=request.incident_id, owner_id=self.policy.principal_id,
            dataset_id=request.dataset_id, question=request.question,
            incident_time=request.incident_time, timezone=request.timezone,
            service_hint=request.service_hint, environment=request.environment,
        )
        thread_id = str(uuid4())
        config = {"configurable": {"thread_id": thread_id}}
        result = await self.graph.ainvoke(request, config)
        return thread_id, result

    async def resume(self, thread_id: str, answer):
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = await self.graph.aget_state(config)
        if not snapshot.values:
            raise LookupError("Investigation thread not found")
        state = IncidentState.model_validate(snapshot.values)
        validate_request(state, self.policy)
        if not snapshot.interrupts:
            raise ValueError("Investigation is not awaiting a response")
        return await self.graph.ainvoke(Command(resume=answer), config)
