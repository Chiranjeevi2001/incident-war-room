# Synthetic data generator

PayLoom’s synthetic logs make an investigation measurable. The generator plants four known incidents into two days of background traffic. A payment can be traced across three to six of the eight services. The evaluator can then check the evidence, timeline and conclusion independently.

## Commands

Use Python 3.10 or later. Start in the component directory:

```sh
cd syntheticDataGenerator
```

Local generation, streaming and trace lookup use the standard library. Only the OCI publisher requires the optional Oracle Python SDK.

| Command | Output |
| --- | --- |
| `python3 -m payloom generate --run-id local-demo` | A local two-day dataset under `synthetic/payloom/local-demo/` |
| `python3 -m payloom stream --service-dir var/live-payloom --rate 20 --batch-size 10` | A local paced feed that flushes successive batches until stopped |
| `python3 -m payloom publish-day --dry-run` | Offline preview for the current IST date, including object keys and SHA-256 checksums |
| `python3 -m payloom publish-day --date 2026-12-15` | Upload or verify one simulated day for all eight services |
| `python3 -m payloom publish --run-id training-run` | Upload a named two-day dataset under a separate run prefix |
| `python3 -m payloom trace examples/daily e0000000000014` | A time-ordered list of observations and file/line citations for one payment |

For a two-day run, use `--start-date`, `--seed` and `--lines` to reproduce a particular run. The two-day `publish` command defaults to 300,000 records for 13–14 October 2026 (IST), seed 42. For a full-sized exercise choose 300,000–500,000 records. A 10,000-record smoke test keeps all four planted incidents, so its severity fractions differ from the full corpus.

## Records and object keys

Each UTF-8 JSON line has a millisecond timestamp with offset, level, service, trace ID, message and event-specific fields. Shared payment traces retain the same identifiers across service and date partitions. Synthetic credential and customer contact fields are redacted before serialization.

```text
synthetic/payloom/<run-id>/<service>/YYYY-MM-DD_log.jsonl
```

This path is for named two-day runs. The daily command writes directly under `synthetic/payloom/<service>/YYYY-MM-DD_log.jsonl`.

A full two-day run writes 16 objects, one per service and IST date. The direct publisher buffers the current simulated day in memory. It checks the compartment and bucket visibility, conditionally creates each object, then verifies the checksum and size. If the command stops, rerun with the same parameters to finish the missing objects. The command prints counts for records, bytes, new objects and objects already present.

## Publish directly to OCI

Install the OCI SDK in a virtual environment, copy the blank [environment template](.env.example) to `.env.local`, and fill in the destination values and expected tenancy OCID. A valid OCI profile must have access to inspect the private bucket and to create and verify its objects.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install oci
(umask 077 && cp -n .env.example .env.local)
```

| Environment variable | What to set |
| --- | --- |
| `PAYLOOM_TENANCY_OCID` | Expected tenancy for the daily publisher. The selected OCI profile must belong to it. |
| `OCI_BUCKET_NAME` | The existing private bucket name |
| `PAYLOOM_COMPARTMENT_OCID` | The compartment OCID expected on that bucket |
| `OCI_NAMESPACE` | The Object Storage namespace |
| `OCI_REGION` | The bucket's region |

After editing `.env.local`, load it into the current shell. Pick the profile that is already authenticated on your machine via `OCI_PROFILE`, if needed.

```sh
set -a
. ./.env.local
set +a
python3 -m payloom publish-day
```

Set `OCI_CLI_AUTH=security_token` for manual session sign-in or `OCI_CLI_AUTH=api_key` for an approved API-key profile. The daily command reads OCI settings from the environment. It generates and uploads redacted records directly.

## Daily uploads, backfills and cron

The daily command defaults to today in India Standard Time. It generates the full simulated calendar day even when it runs in the morning. December 14, 2026 is the first baseline day. The following day contains the four incidents. Each successive two-day cycle gets its own trace IDs. A backfill uses the same date, generator settings and object keys as the scheduled run.

```sh
# Preview a baseline day and an incident day.
python3 -m payloom publish-day --date 2026-12-14 --dry-run
python3 -m payloom publish-day --date 2026-12-15 --dry-run
```

Omit `--dry-run` to publish after configuring OCI. An identical rerun verifies and reuses existing objects. A size or checksum mismatch fails the run and preserves the existing object. The receipt includes each partition's key, record count, byte count and SHA-256.

For browser authentication, set `OCI_TENANCY_NAME`, `OCI_PROFILE`, `OCI_CLI_CONFIG_FILE`, and `OCI_CLI_AUTH=security_token` in your private environment. Complete sign-in to the intended tenancy:

```sh
oci session authenticate --tenancy-name "$OCI_TENANCY_NAME" --region "$OCI_REGION" \
  --profile-name "$OCI_PROFILE" --config-location "$OCI_CLI_CONFIG_FILE"
```

To review the scheduled command locally, run `scripts/run-daily.sh --dry-run` from this directory. The wrapper loads the private `.env.local`, uses `.venv/bin/python`, and appends output to `var/receipts/YYYY-MM-DD.log` for the execution date in IST. Override these with `PAYLOOM_ENV_FILE`, `PAYLOOM_PYTHON`, and `PAYLOOM_LOG_DIR` as needed.

The [crontab example](scripts/payloom.crontab.example) runs at 09:00 on a host whose scheduler uses India Standard Time. Replace its absolute path before installing it with `crontab -e`. If you already have a PayLoom job, replace that entry when switching runners. The Mac must be awake and any manually authenticated session must still be valid when cron runs.

## Services and planted incidents

The gateway receives merchant requests. Auth verifies credentials and sessions. Payments coordinates the transaction and requests a fraud score. Ledger records money movement through the database proxy. Notifications deliver receipts. The deployment service records releases and configuration changes. See the [service catalog](data/service_map.json) for the exact service IDs and dependencies.

| Incident | Observable chain |
| --- | --- |
| Night payment failures | A fraud pool configuration change precedes pool exhaustion, payment retries and gateway 504s. |
| Morning login errors | The auth certificate expires, the gateway records TLS failures, and merchant requests return 401s. |
| Ledger mismatch | Database failover causes a 90-second write disruption and 312 distinct payments exhaust ledger retries. |
| Slow checkout | A fourfold increase in traffic saturates the payments pool. WARN events and latency observations establish the slowdown. |

The targeted level mix is roughly 90% INFO, 8% WARN and 2% ERROR across all services combined. Routine events, unrelated warnings and a healthy control window give the investigator alternatives to test. The [evaluation key](evaluation/answer_key.json) belongs to the evaluator and stays outside the retrieval corpus.

## Implementation and verification

[Event generation](payloom/generator.py) · [Planted incidents](payloom/incidents.py) · [JSONL redaction](payloom/json_logs.py) · [OCI publisher](payloom/upload.py) · [Trace reader](payloom/trace_index.py)

From this directory, run `PAYLOOM_FULL_TEST=1 python3 -m unittest discover -v`. The suite exercises the generator and simulates OCI writes, checksum checks and recovery from a partial publish.
