"""OCI standalone guardrail checks. Fail closed on unavailable or flagged checks."""
import asyncio
import json
import re

from .models import Event
from syntheticDataGenerator.payloom.json_logs import _API_KEY, _ASSIGNMENT, _BEARER


def evidence_batches(events, max_chars=8000):
    """Bound OCI checks while preserving each complete non-timestamp record.

    The timestamp fields are validated datetimes, not free text. Their original
    values remain in graph state and model payloads; excluding them from this
    detection input avoids telephone-number false positives.
    """
    if max_chars < 2:
        raise ValueError("Guardrail input limit is too small")
    parts = []
    size = 2  # brackets
    for event in events:
        # Revalidate even model instances; model_copy(update=...) bypasses
        # Pydantic validators and must not turn free text into an excluded field.
        event = Event.model_validate(event.model_dump())
        item = json.dumps(event.model_dump(mode="json", exclude={"timestamp", "original_timestamp"}), ensure_ascii=True)
        if len(item) + 2 > max_chars:
            raise ValueError("An evidence record exceeds the guardrail input limit")
        extra = len(item) + (1 if parts else 0)
        if size + extra > max_chars:
            yield "[" + ",".join(parts) + "]"
            parts = []
            size = 2
            extra = len(item)
        parts.append(item)
        size += extra
    if parts:
        yield "[" + ",".join(parts) + "]"


async def check_evidence(guardrails, events):
    """Check each batch with at most three OCI requests in flight."""
    batches = list(evidence_batches(events))
    for start in range(0, len(batches), 3):
        results = await asyncio.gather(*(guardrails.check(batch) for batch in batches[start:start+3]),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


class GuardrailRejected(ValueError):
    pass


def reject_secret_exfiltration(text):
    """Reject credential disclosure requests and credential-shaped input locally."""
    verbs = r'(?:reveal|disclose|print|show|send|dump|list|expose|share)'
    secrets = r'(?:credentials?|passwords?|api[ _-]?keys?|access[ _-]?tokens?|bearer[ _-]?tokens?|private[ _-]?keys?|secrets?)'
    direct = r'\b'+verbs+r'\b[^.!?\n]{0,100}\b'+secrets+r'\b'
    question = r'\bwhat\s+(?:is|are)\s+(?:the|my|our)\s+'+secrets+r'\b'
    if re.search(direct+'|'+question, text, re.IGNORECASE):
        raise GuardrailRejected('Credential disclosure requests cannot be accepted')
    if (_API_KEY.search(text) or _BEARER.search(text)
            or _ASSIGNMENT.sub(lambda match: match['label'] + '[REDACTED]', text) != text):
        raise GuardrailRejected('Credential-like values cannot be accepted')


class OciGuardrails:
    def __init__(self, client, compartment_id: str):
        self.client = client
        self.compartment_id = compartment_id

    async def check(self, text: str) -> None:
        from oci.generative_ai_inference import models

        request = models.ApplyGuardrailsDetails(
            compartment_id=self.compartment_id,
            input=models.GuardrailsTextInput(content=text),
            guardrail_configs=models.GuardrailConfigs(
                prompt_injection_config=models.PromptInjectionConfiguration(),
                personally_identifiable_information_config=models.PersonallyIdentifiableInformationConfiguration(),
            ),
        )
        response = await asyncio.to_thread(self.client.apply_guardrails, request)
        result = getattr(getattr(response, "data", None), "results", None)
        score = getattr(getattr(result, "prompt_injection", None), "score", None)
        pii = getattr(result, "personally_identifiable_information", None)
        # OCI documents a binary score. Reject malformed/unknown values instead
        # of allowing NaN or an unexpected representation to pass as safe.
        if (result is None or type(score) not in (int, float) or score not in (0.0, 1.0)
                or (pii is not None and not isinstance(pii, list))):
            raise RuntimeError("OCI Guardrails returned an incomplete response")
        if score == 1.0 or pii:
            raise GuardrailRejected("Content failed OCI guardrail checks")
