"""Integration interfaces implemented by the application and evidence teams."""
from dataclasses import dataclass
from typing import Protocol

from .models import Chunk, Event, EvidenceBatch, Plan, RankingBatch, TimelineBatch, Window


@dataclass(frozen=True)
class AccessPolicy:
    principal_id: str
    dataset_ids: frozenset[str]
    services: frozenset[str]
    environments: frozenset[str]
    permitted_window: Window
    can_review: bool = False


class EvidencePort(Protocol):
    async def search(self, dataset_id: str, plan: Plan, policy: AccessPolicy) -> EvidenceBatch: ...
    async def resolve(self, dataset_id: str, event_ids: list[str], plan: Plan, policy: AccessPolicy) -> list[Event]: ...


class ProcessingPort(Protocol):
    async def rank(self, question: str, candidates: list[Chunk], plan: Plan, policy: AccessPolicy) -> RankingBatch: ...
    async def timeline(self, dataset_id: str, chunks: list[Chunk], groups: list[dict], plan: Plan, policy: AccessPolicy) -> TimelineBatch: ...


class GuardrailPort(Protocol):
    async def check(self, text: str) -> None: ...
