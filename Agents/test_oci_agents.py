"""Exercise session lifecycle and output validation without network calls."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oci.exceptions import ServiceError

from Agents.models import RunbookResult
from Agents.oci_agents import AgentOutputError, OciAgents, PROMPTS, service_error_category


def response(text):
    return SimpleNamespace(data=SimpleNamespace(required_actions=[], message=SimpleNamespace(content=SimpleNamespace(text=text))))


class AgentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Mock()
        self.agent = OciAgents(self.client, {role: "endpoint" for role in PROMPTS})

    async def test_session_endpoint_creates_and_deletes_fresh_session(self):
        self.client.chat.side_effect = [ServiceError(400, "400", {}, "sessionId must be provided."),
                                        response('{"runbook_id":null,"reason":"None available"}')]
        self.client.create_session.return_value = SimpleNamespace(data=SimpleNamespace(id="test-session"))
        result = await self.agent.invoke("runbook", {"catalog": []}, RunbookResult)
        self.assertIsNone(result.runbook_id)
        self.assertEqual(self.client.chat.call_args_list[1].args[1].session_id, "test-session")
        self.client.delete_session.assert_called_once_with("endpoint", "test-session")

    async def test_invalid_output_is_retried_twice(self):
        self.client.chat.side_effect = [response("invalid"), response("still invalid"), response("invalid again")]
        with self.assertRaises(AgentOutputError):
            await self.agent.invoke("runbook", {}, RunbookResult)
        self.assertEqual(self.client.chat.call_count, 3)

    async def test_second_structured_retry_can_recover(self):
        self.client.chat.side_effect = [response("invalid"), response("still invalid"), response('{"runbook_id":null,"reason":"None"}')]
        result = await self.agent.invoke("runbook", {}, RunbookResult)
        self.assertIsNone(result.runbook_id)
        self.assertEqual(self.client.chat.call_count, 3)

    async def test_retry_explains_schema_error_without_repeating_invalid_output(self):
        self.client.chat.side_effect = [response('secret invalid data'), response('{"runbook_id":null,"reason":"None"}')]
        result = await self.agent.invoke("runbook", {}, RunbookResult)
        retry_prompt = self.client.chat.call_args_list[1].args[1].user_message
        self.assertIsNone(result.runbook_id)
        self.assertIn("json_invalid", retry_prompt)
        self.assertNotIn("secret invalid data", retry_prompt)

    async def test_json_code_fence_is_validated_without_retry(self):
        self.client.chat.return_value = response('```json\n{"runbook_id":null,"reason":"None available"}\n```')
        result = await self.agent.invoke("runbook", {}, RunbookResult)
        self.assertIsNone(result.runbook_id)
        self.assertEqual(self.client.chat.call_count, 1)

    async def test_json_with_surrounding_prose_is_not_accepted(self):
        self.client.chat.return_value = response('Here is the result:\n```json\n{"runbook_id":null,"reason":"x"}\n```')
        with self.assertRaises(AgentOutputError):
            await self.agent.invoke("runbook", {}, RunbookResult)

    async def test_empty_response_is_retried_and_reported_cleanly(self):
        self.client.chat.side_effect = [SimpleNamespace(data=None)] * 3
        with self.assertRaisesRegex(AgentOutputError, "Invalid structured output"):
            await self.agent.invoke("runbook", {}, RunbookResult)
        self.assertEqual(self.client.chat.call_count, 3)

    async def test_unexpected_tool_request_is_not_executed(self):
        self.client.chat.return_value = SimpleNamespace(data=SimpleNamespace(required_actions=["unexpected"]))
        with self.assertRaisesRegex(AgentOutputError, "unsupported tool action"):
            await self.agent.invoke("runbook", {}, RunbookResult)
        self.assertEqual(self.client.chat.call_count, 1)

    async def test_cleanup_happens_if_session_chat_fails(self):
        self.client.chat.side_effect = [ServiceError(400, "400", {}, "sessionId must be provided."), RuntimeError("failed")]
        self.client.create_session.return_value = SimpleNamespace(data=SimpleNamespace(id="test-session"))
        with self.assertRaises(RuntimeError):
            await self.agent.invoke("runbook", {}, RunbookResult)
        self.client.delete_session.assert_called_once_with("endpoint", "test-session")

    async def test_transient_service_error_is_retried_without_logging_message(self):
        self.client.chat.side_effect = [ServiceError(503, 'Unavailable', {}, 'private evidence marker'),
                                        response('{"runbook_id":null,"reason":"None"}')]
        with patch('Agents.oci_agents.asyncio.sleep') as sleep, self.assertLogs('Agents.oci_agents', level='WARNING') as logs:
            result = await self.agent.invoke('runbook', {}, RunbookResult)
        self.assertIsNone(result.runbook_id)
        sleep.assert_awaited_once()
        self.assertNotIn('private evidence marker', ' '.join(logs.output))
        self.assertEqual(self.client.chat.call_count, 2)

    async def test_client_error_is_not_retried(self):
        self.client.chat.side_effect = ServiceError(400, 'BadRequest', {}, 'invalid request')
        with self.assertRaises(ServiceError):
            await self.agent.invoke('runbook', {}, RunbookResult)
        self.assertEqual(self.client.chat.call_count, 1)

    def test_service_error_classification_never_returns_service_text(self):
        self.assertEqual(service_error_category(ServiceError(400, 'BadRequest', {}, 'input exceeds token limit private marker')), 'input_limit')
        self.assertEqual(service_error_category(ServiceError(400, 'BadRequest', {}, 'private marker')), 'other')
