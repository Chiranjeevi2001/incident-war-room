"""Create OCI-backed investigator dependencies from local configuration."""
import os
from contextlib import asynccontextmanager
from pathlib import Path

import oci
import oracledb
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver

from .guardrails import OciGuardrails
from .oci_agents import OciAgents
from .oracle_evidence import OracleEvidence
from .service import Investigator


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Missing configuration: {name}")
    return value


def sdk_config():
    path = str(Path(os.environ.get("OCI_CLI_CONFIG_FILE", "~/.oci/config")).expanduser())
    config = oci.config.from_file(path, os.environ.get("OCI_PROFILE", "DEFAULT"))
    if config.get("security_token_file"):
        token = Path(config["security_token_file"]).expanduser().read_text().strip()
        key = oci.signer.load_private_key_from_file(config["key_file"], config.get("pass_phrase"))
        return config, oci.auth.signers.SecurityTokenSigner(token, key)
    return config, None


def pool_options(prefix):
    options = {"user": required(prefix + "_USER"), "password": required(prefix + "_PASSWORD"),
               "dsn": required(prefix + "_DSN"), "min": 1, "max": 4, "increment": 1}
    wallet = os.environ.get(prefix + "_WALLET_DIR")
    if wallet:
        options.update(config_dir=wallet, wallet_location=wallet,
                       wallet_password=required(prefix + "_WALLET_PASSWORD"))
    return options


@asynccontextmanager
async def configured_investigator(*, processing, policy):
    """Build an investigator for a trusted principal; caller keeps context open."""
    config, signer = sdk_config()
    signer_options = {"signer": signer} if signer else {}
    agent_region = required("PAYLOOM_AGENT_REGION")
    guard_region = required("PAYLOOM_GUARDRAILS_REGION")
    embed_region = required("PAYLOOM_EMBEDDING_REGION")
    agent_config = dict(config, region=agent_region)
    guard_config = dict(config, region=guard_region)
    embed_config = dict(config, region=embed_region)
    agent_client = oci.generative_ai_agent_runtime.GenerativeAiAgentRuntimeClient(agent_config, **signer_options)
    guard_client = oci.generative_ai_inference.GenerativeAiInferenceClient(guard_config, **signer_options)
    embed_client = oci.generative_ai_inference.GenerativeAiInferenceClient(embed_config, **signer_options)
    agent = OciAgents(agent_client, {
        role: required(f"PAYLOOM_{role.upper()}_AGENT_ENDPOINT_ID")
        for role in ("commander", "analyst", "skeptic", "runbook", "scribe")
    })
    guardrails = OciGuardrails(guard_client, required("PAYLOOM_GUARDRAILS_COMPARTMENT_OCID"))
    pool = oracledb.create_pool(**pool_options("PAYLOOM_DB"))
    checkpoint_pool = oracledb.create_pool_async(**pool_options("PAYLOOM_CHECKPOINT_DB"))
    from . import models
    names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
    serializer = JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names])
    saver = AsyncOracleSaver(checkpoint_pool, serde=serializer)
    try:
        await saver.setup()
        evidence = OracleEvidence(pool, embed_client, required("PAYLOOM_EMBEDDING_COMPARTMENT_OCID"))
        yield Investigator(agent=agent, guardrails=guardrails, evidence=evidence,
                           processing=processing, policy=policy, checkpointer=saver)
    finally:
        await checkpoint_pool.close()
        pool.close()
