"""Configuration and resource-lifecycle tests with no network calls."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from Agents.runtime import ReloadingSecurityTokenSigner, configured_investigator, pool_options
from Agents.models import Window
from Agents.ports import AccessPolicy
from Agents.oracle_evidence import OracleEvidence


class EvidenceSchemaTest(unittest.TestCase):
    def test_other_schema_qualifies_evidence_tables_and_rejects_invalid_names(self):
        evidence = OracleEvidence(Mock(), Mock(), "fixture", schema="PAYLOOMADMIN", models=Mock())
        self.assertEqual(evidence.store.table("PLP1_DATASETS"), '"PAYLOOMADMIN".PLP1_DATASETS')
        with self.assertRaises(ValueError):
            OracleEvidence(Mock(), Mock(), "fixture", schema="bad.schema", models=Mock())


class SessionSignerTest(unittest.TestCase):
    def test_refreshed_token_is_used_for_subsequent_requests(self):
        with TemporaryDirectory() as directory:
            token_path, key_path = Path(directory)/'token', Path(directory)/'key'
            token_path.write_text('first-token')
            key_path.write_text('fixture-key')
            first, second = Mock(return_value='first-signed'), Mock(return_value='second-signed')
            with patch('Agents.runtime.oci.signer.load_private_key_from_file', return_value=object()) as load, \
                 patch('Agents.runtime.oci.auth.signers.SecurityTokenSigner', side_effect=[first,second]) as make:
                signer = ReloadingSecurityTokenSigner(token_path, key_path)
                self.assertEqual(signer('request-1'), 'first-signed')
                token_path.write_text('second-token')
                self.assertEqual(signer('request-2'), 'second-signed')
                self.assertEqual(signer('request-3'), 'second-signed')
            self.assertEqual(load.call_count, 2)
            self.assertEqual(make.call_count, 2)
            second.assert_any_call('request-2', enforce_content_headers=True)

    def test_empty_refreshed_token_fails_closed(self):
        with TemporaryDirectory() as directory:
            token_path, key_path = Path(directory)/'token', Path(directory)/'key'
            token_path.write_text('first-token')
            key_path.write_text('fixture-key')
            with patch('Agents.runtime.oci.signer.load_private_key_from_file', return_value=object()), \
                 patch('Agents.runtime.oci.auth.signers.SecurityTokenSigner', return_value=Mock()):
                signer = ReloadingSecurityTokenSigner(token_path, key_path)
                token_path.write_text('')
                with self.assertRaisesRegex(ValueError, 'session token is unavailable'):
                    signer('request')

    def test_replaced_key_is_reloaded_even_if_token_is_unchanged(self):
        with TemporaryDirectory() as directory:
            token_path, key_path = Path(directory)/'token', Path(directory)/'key'
            token_path.write_text('first-token')
            key_path.write_text('first-key')
            first, second = Mock(), Mock()
            with patch('Agents.runtime.oci.signer.load_private_key_from_file', return_value=object()) as load, \
                 patch('Agents.runtime.oci.auth.signers.SecurityTokenSigner', side_effect=[first,second]):
                signer = ReloadingSecurityTokenSigner(token_path, key_path)
                replacement = Path(directory)/'replacement'
                replacement.write_text('replacement-key')
                replacement.replace(key_path)
                signer('request')
            self.assertEqual(load.call_count, 2)
            second.assert_called_once_with('request', enforce_content_headers=True)


class PoolOptionsTest(unittest.TestCase):
    def setUp(self):
        self.base = {"PAYLOOM_CHECKPOINT_DB_USER": "fixture-user", "PAYLOOM_CHECKPOINT_DB_PASSWORD": "fixture-password",
                     "PAYLOOM_CHECKPOINT_DB_DSN": "fixture-dsn"}

    def test_documented_checkpoint_wallet_names_are_used(self):
        env = {**self.base, "PAYLOOM_CHECKPOINT_WALLET_DIR": "/tmp/fixture-wallet",
               "PAYLOOM_CHECKPOINT_WALLET_PASSWORD": "fixture-wallet-password"}
        with patch.dict(os.environ, env, clear=True):
            result = pool_options("PAYLOOM_CHECKPOINT_DB")
        self.assertEqual(result["wallet_location"], "/tmp/fixture-wallet")
        self.assertEqual(result["config_dir"], "/tmp/fixture-wallet")
        self.assertEqual(result["wallet_password"], "fixture-wallet-password")

    def test_legacy_wallet_names_are_supported(self):
        env = {**self.base, "PAYLOOM_CHECKPOINT_DB_WALLET_DIR": "/tmp/fixture-wallet",
               "PAYLOOM_CHECKPOINT_DB_WALLET_PASSWORD": "fixture-wallet-password"}
        with patch.dict(os.environ, env, clear=True):
            result = pool_options("PAYLOOM_CHECKPOINT_DB")
        self.assertEqual(result["wallet_location"], "/tmp/fixture-wallet")

    def test_conflicting_wallet_names_fail_without_disclosing_values(self):
        env = {**self.base, "PAYLOOM_CHECKPOINT_WALLET_DIR": "/tmp/first-wallet",
               "PAYLOOM_CHECKPOINT_DB_WALLET_DIR": "/tmp/second-wallet"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "Conflicting wallet configuration") as error:
                pool_options("PAYLOOM_CHECKPOINT_DB")
        self.assertNotIn("/tmp/first-wallet", str(error.exception))
        self.assertNotIn("/tmp/second-wallet", str(error.exception))

    def test_wallet_requires_password_and_wallet_free_tls_still_works(self):
        with patch.dict(os.environ, self.base, clear=True):
            result = pool_options("PAYLOOM_CHECKPOINT_DB")
        self.assertNotIn("wallet_location", result)
        with patch.dict(os.environ, {**self.base, "PAYLOOM_CHECKPOINT_WALLET_DIR": "/tmp/fixture-wallet"}, clear=True):
            with self.assertRaisesRegex(ValueError, "PAYLOOM_CHECKPOINT_WALLET_PASSWORD"):
                pool_options("PAYLOOM_CHECKPOINT_DB")

    def test_evidence_wallet_names_are_unchanged(self):
        env = {"PAYLOOM_DB_USER": "fixture-user", "PAYLOOM_DB_PASSWORD": "fixture-password",
               "PAYLOOM_DB_DSN": "fixture-dsn", "PAYLOOM_DB_WALLET_DIR": "/tmp/fixture-wallet",
               "PAYLOOM_DB_WALLET_PASSWORD": "fixture-wallet-password"}
        with patch.dict(os.environ, env, clear=True):
            result = pool_options("PAYLOOM_DB")
        self.assertEqual(result["wallet_location"], "/tmp/fixture-wallet")


class RuntimeCleanupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = {"PAYLOOM_AGENT_REGION": "region", "PAYLOOM_GUARDRAILS_REGION": "region",
                    "PAYLOOM_EMBEDDING_REGION": "region", "PAYLOOM_GUARDRAILS_COMPARTMENT_OCID": "compartment",
                    "PAYLOOM_EMBEDDING_COMPARTMENT_OCID": "compartment",
                    "PAYLOOM_DB_USER": "fixture", "PAYLOOM_DB_PASSWORD": "fixture", "PAYLOOM_DB_DSN": "fixture",
                    "PAYLOOM_CHECKPOINT_DB_USER": "fixture", "PAYLOOM_CHECKPOINT_DB_PASSWORD": "fixture",
                    "PAYLOOM_CHECKPOINT_DB_DSN": "fixture"}
        for role in ("COMMANDER", "ANALYST", "SKEPTIC", "RUNBOOK", "SCRIBE"):
            self.env[f"PAYLOOM_{role}_AGENT_ENDPOINT_ID"] = "fixture-endpoint"
        self.clients = [SimpleNamespace(base_client=SimpleNamespace(session=Mock())) for _ in range(3)]

    async def test_startup_failure_closes_created_clients(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch("Agents.runtime.sdk_config", return_value=({}, None)), \
             patch("Agents.runtime.oci.generative_ai_agent_runtime.GenerativeAiAgentRuntimeClient", return_value=self.clients[0]), \
             patch("Agents.runtime.oci.generative_ai_inference.GenerativeAiInferenceClient", side_effect=self.clients[1:]), \
             patch("Agents.runtime.oracledb.create_pool", side_effect=RuntimeError("fixture connection failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture connection failure"):
                async with configured_investigator(policy=object()):
                    self.fail("startup should not succeed")
        for client in self.clients:
            client.base_client.session.close.assert_called_once_with()

    async def test_checkpoint_setup_failure_closes_both_pools_and_clients(self):
        pool = Mock()
        checkpoint_pool = SimpleNamespace(close=AsyncMock())
        saver = SimpleNamespace(setup=AsyncMock(side_effect=RuntimeError("fixture setup failure")))
        with patch.dict(os.environ, self.env, clear=True), \
             patch("Agents.runtime.sdk_config", return_value=({}, None)), \
             patch("Agents.runtime.oci.generative_ai_agent_runtime.GenerativeAiAgentRuntimeClient", return_value=self.clients[0]), \
             patch("Agents.runtime.oci.generative_ai_inference.GenerativeAiInferenceClient", side_effect=self.clients[1:]), \
             patch("Agents.runtime.oracledb.create_pool", return_value=pool), \
             patch("Agents.runtime.oracledb.create_pool_async", return_value=checkpoint_pool), \
             patch("Agents.runtime.AsyncOracleSaver", return_value=saver):
            with self.assertRaisesRegex(RuntimeError, "fixture setup failure"):
                async with configured_investigator(policy=object()):
                    self.fail("startup should not succeed")
        checkpoint_pool.close.assert_awaited_once_with()
        pool.close.assert_called_once_with()
        for client in self.clients:
            client.base_client.session.close.assert_called_once_with()

    async def test_actual_saver_startup_uses_async_pool_and_closes_it(self):
        from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver
        pool = Mock()
        checkpoint_pool = SimpleNamespace(close=AsyncMock())
        cursor = SimpleNamespace(execute=AsyncMock(), fetchone=AsyncMock(return_value=None),
                                 connection=SimpleNamespace(commit=AsyncMock()))

        @asynccontextmanager
        async def fake_cursor(_saver):
            yield cursor

        policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}),
                              Window(start="2026-12-14T20:00:00Z", end="2026-12-14T21:00:00Z"), True)
        with patch.dict(os.environ, self.env, clear=True), \
             patch("Agents.runtime.sdk_config", return_value=({}, None)), \
             patch("Agents.runtime.oci.generative_ai_agent_runtime.GenerativeAiAgentRuntimeClient", return_value=self.clients[0]), \
             patch("Agents.runtime.oci.generative_ai_inference.GenerativeAiInferenceClient", side_effect=self.clients[1:]), \
             patch("Agents.runtime.oracledb.create_pool", return_value=pool), \
             patch("Agents.runtime.oracledb.create_pool_async", return_value=checkpoint_pool) as make_checkpoint_pool, \
             patch.object(AsyncOracleSaver, "_cursor", fake_cursor):
            async with configured_investigator(policy=policy) as app:
                self.assertIsInstance(app.graph.checkpointer, AsyncOracleSaver)
                self.assertIs(app.graph.checkpointer.conn, checkpoint_pool)
                self.assertEqual(make_checkpoint_pool.call_args.kwargs["min"], 1)
                self.assertGreater(cursor.execute.await_count, 1)
                self.assertGreater(cursor.connection.commit.await_count, 0)
        checkpoint_pool.close.assert_awaited_once_with()
        pool.close.assert_called_once_with()
        for client in self.clients:
            client.base_client.session.close.assert_called_once_with()
