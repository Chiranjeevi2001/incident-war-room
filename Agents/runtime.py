"""Create OCI-backed investigator dependencies from local configuration."""
import os
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import oci
import oracledb
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver

from .guardrails import OciGuardrails
from .oci_agents import OciAgents
from .oracle_evidence import OracleEvidence
from .processing import SharedProcessing
from .service import Investigator

logger = logging.getLogger(__name__)


class ReloadingSecurityTokenSigner(oci.auth.signers.SecurityTokenSigner):
    """Use the current on-disk OCI session when signing each new request."""
    def __init__(self, token_path, key_path, pass_phrase=None):
        self.token_path = Path(token_path).expanduser()
        self.key_path = Path(key_path).expanduser()
        self.pass_phrase = pass_phrase
        self._lock = threading.Lock()
        self._token = None
        self._key_version = None
        self._delegate = None
        self._current_signer()

    def _current_signer(self):
        with self._lock:
            token = self.token_path.read_text().strip()
            if not token:
                raise ValueError("OCI session token is unavailable")
            stat = self.key_path.stat()
            key_version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if self._delegate is None or token != self._token or key_version != self._key_version:
                key = oci.signer.load_private_key_from_file(str(self.key_path), self.pass_phrase)
                delegate = oci.auth.signers.SecurityTokenSigner(token, key)
                self._delegate, self._token, self._key_version = delegate, token, key_version
            return self._delegate

    def __call__(self, request, enforce_content_headers=True):
        return self._current_signer()(request, enforce_content_headers=enforce_content_headers)


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Missing configuration: {name}")
    return value


def sdk_config():
    path = str(Path(os.environ.get("OCI_CLI_CONFIG_FILE", "~/.oci/config")).expanduser())
    config = oci.config.from_file(path, os.environ.get("OCI_PROFILE", "DEFAULT"))
    if os.environ.get("PAYLOOM_OCI_KEY_FILE"):
        config["key_file"] = str(Path(os.environ["PAYLOOM_OCI_KEY_FILE"]).expanduser())
    if config.get("security_token_file"):
        return config, ReloadingSecurityTokenSigner(config["security_token_file"], config["key_file"], config.get("pass_phrase"))
    return config, None


def pool_options(prefix):
    options = {"user": required(prefix + "_USER"), "password": required(prefix + "_PASSWORD"),
               "dsn": required(prefix + "_DSN"), "min": 1, "max": 4, "increment": 1}
    # The documented checkpoint variables omit the DB segment. Accept the
    # previously used spelling too, but reject conflicting configuration.
    wallet_prefix = "PAYLOOM_CHECKPOINT" if prefix == "PAYLOOM_CHECKPOINT_DB" else prefix

    def wallet_setting(suffix):
        name = wallet_prefix + suffix
        alias = prefix + suffix
        primary = os.environ.get(name) or None
        legacy = os.environ.get(alias) or None
        if primary and legacy and primary != legacy:
            raise ValueError(f"Conflicting wallet configuration: {name} and {alias}")
        return primary or legacy

    wallet = wallet_setting("_WALLET_DIR")
    if wallet:
        password = wallet_setting("_WALLET_PASSWORD")
        if not password:
            raise ValueError(f"Missing configuration: {wallet_prefix}_WALLET_PASSWORD")
        wallet = str(Path(wallet).expanduser())
        options.update(config_dir=wallet, wallet_location=wallet, wallet_password=password)
    return options


@asynccontextmanager
async def configured_investigator(*, policy, processing=None, on_progress=None):
    """Build an investigator for a trusted principal; caller keeps context open."""
    config, signer = sdk_config()
    signer_options = {"signer": signer} if signer else {}
    agent_region = required("PAYLOOM_AGENT_REGION")
    guard_region = required("PAYLOOM_GUARDRAILS_REGION")
    embed_region = required("PAYLOOM_EMBEDDING_REGION")
    agent_config = dict(config, region=agent_region)
    guard_config = dict(config, region=guard_region)
    embed_config = dict(config, region=embed_region)
    clients = []
    pool = None
    checkpoint_pool = None
    try:
        agent_client = oci.generative_ai_agent_runtime.GenerativeAiAgentRuntimeClient(agent_config, **signer_options)
        clients.append(agent_client)
        guard_client = oci.generative_ai_inference.GenerativeAiInferenceClient(guard_config, **signer_options)
        clients.append(guard_client)
        embed_client = oci.generative_ai_inference.GenerativeAiInferenceClient(embed_config, **signer_options)
        clients.append(embed_client)
        agent = OciAgents(agent_client, {
            role: required(f"PAYLOOM_{role.upper()}_AGENT_ENDPOINT_ID")
            for role in ("commander", "analyst", "skeptic", "runbook", "scribe")
        })
        guardrails = OciGuardrails(guard_client, required("PAYLOOM_GUARDRAILS_COMPARTMENT_OCID"))
        pool = oracledb.create_pool(**pool_options("PAYLOOM_DB"))
        from . import models
        names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        serializer = JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names])
        checkpoint_pool = oracledb.create_pool_async(**pool_options("PAYLOOM_CHECKPOINT_DB"))
        saver = AsyncOracleSaver(checkpoint_pool, serde=serializer)
        await saver.setup()
        evidence = OracleEvidence(pool, embed_client, required("PAYLOOM_EMBEDDING_COMPARTMENT_OCID"),
                                  region=embed_region, schema=os.environ.get("PAYLOOM_DB_SCHEMA") or None)
        yield Investigator(agent=agent, guardrails=guardrails, evidence=evidence,
                           processing=processing or SharedProcessing(evidence), policy=policy, checkpointer=saver,
                           on_progress=on_progress)
    finally:
        try:
            if checkpoint_pool is not None:
                await checkpoint_pool.close()
        finally:
            try:
                if pool is not None:
                    pool.close()
            finally:
                for client in reversed(clients):
                    try:
                        client.base_client.session.close()
                    except Exception as exc:
                        logger.warning("OCI client cleanup failed error_type=%s", type(exc).__name__)
