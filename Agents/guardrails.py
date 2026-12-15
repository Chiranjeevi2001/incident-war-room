"""OCI standalone guardrail checks. Fail closed on unavailable or flagged checks."""
import asyncio


class GuardrailRejected(ValueError):
    pass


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
        result = (await asyncio.to_thread(self.client.apply_guardrails, request)).data.results
        if result is None or result.prompt_injection is None or result.prompt_injection.score is None:
            raise RuntimeError("OCI Guardrails returned an incomplete response")
        if result.prompt_injection.score > 0 or result.personally_identifiable_information:
            raise GuardrailRejected("Content failed OCI guardrail checks")
