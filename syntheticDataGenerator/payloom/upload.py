"""Publish redacted PayLoom service/day partitions to a private OCI bucket."""
import argparse
import base64
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import hashlib
from io import BytesIO
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sys

from .events import Event, IST, SERVICES
from .generator import iter_events
from .json_logs import event_record, json_line


_DESTINATION_ENV = ("OCI_NAMESPACE", "OCI_BUCKET_NAME", "PAYLOOM_COMPARTMENT_OCID", "OCI_REGION")
_DAILY_DESTINATION_ENV = (*_DESTINATION_ENV, "PAYLOOM_TENANCY_OCID")
_DAILY_EPOCH = date(2026, 12, 14)
_DAILY_PREFIX = "synthetic/payloom/"


class PublishError(ValueError):
    """An operator-facing error that does not include destination or credential values."""


@dataclass(frozen=True)
class Partition:
    path: Path
    key: str
    size: int
    sha256: str
    records: int


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


def _invalid_constant(_value):
    raise ValueError("Expected a finite JSON value")


def _validate_file(path, day, service):
    checksum = hashlib.sha256()
    size = records = 0
    with path.open("rb") as source:
        for number, raw in enumerate(source, 1):
            try:
                row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
                stamp = datetime.fromisoformat(row["timestamp"])
                if (not raw.endswith(b"\n") or not isinstance(row["fields"], dict)
                        or not isinstance(row["message"], str)):
                    raise ValueError
                event = Event(stamp, row["level"], row["service"], row["trace_id"],
                              row["message"], row["fields"])
                if row["service"] != service or event_record(event) != row or stamp.date() != day:
                    raise ValueError
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"Invalid or unredacted record in {path.name} ({service}, line {number})") from exc
            checksum.update(raw)
            size += len(raw)
            records += 1
    if records == 0:
        raise ValueError(f"Empty partition: {path}")
    digest = base64.b64encode(checksum.digest()).decode("ascii")
    return size, digest, records


def _run_prefix(run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        raise ValueError("Run ID must be a single alphanumeric-prefixed path component")
    return f"synthetic/payloom/{run_id}/"


def partitions(directory, run_id):
    prefix = _run_prefix(run_id)
    files = []
    for service in SERVICES:
        folder = directory / service
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"Expected service directory: {service}")
        paths = sorted(folder.glob("*.jsonl"))
        if not paths:
            raise ValueError(f"No daily JSONL files for {service}")
        for path in paths:
            if path.is_symlink() or not path.is_file() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}_log\.jsonl", path.name):
                raise ValueError(f"Invalid daily partition: {path.name}")
            day = date.fromisoformat(path.name[:10])
            key = f"{prefix}{service}/{path.name}"
            files.append(Partition(path, key, *_validate_file(path, day, service)))
    return files


def _verify(client, namespace, bucket, headers, part):
    if str(headers.get("content-length")) != str(part.size):
        raise PublishError(f"Remote size or SHA-256 differs for {part.key}")
    digest = headers.get("opc-content-sha256")
    if digest is None:
        # Objects created without an explicit checksum algorithm may expose only MD5.
        # Verify their actual bytes before treating a retry as already complete.
        condition = {"if_match": headers["etag"]} if "etag" in headers else {}
        response = client.get_object(namespace, bucket, part.key, **condition)
        checksum = hashlib.sha256()
        with response.data as content:
            for block in content.iter_content(chunk_size=1024 * 1024):
                checksum.update(block)
        digest = base64.b64encode(checksum.digest()).decode("ascii")
    if digest != part.sha256:
        raise PublishError(f"Remote size or SHA-256 differs for {part.key}")


def _check_bucket(client, namespace, bucket, compartment_id):
    info = client.get_bucket(namespace, bucket).data
    if info.compartment_id != compartment_id or info.public_access_type != "NoPublicAccess":
        raise PublishError("Bucket must be private and belong to the requested compartment OCID")


def _already_present(client, service_error, namespace, bucket, part):
    try:
        remote = client.head_object(namespace, bucket, part.key)
    except service_error as exc:
        if exc.status != 404:
            raise
        return False
    _verify(client, namespace, bucket, remote.headers, part)
    return True


def _create_verified(client, service_error, namespace, bucket, part, body):
    try:
        client.put_object(namespace, bucket, part.key, body, if_none_match="*",
                          content_type="application/x-ndjson", content_length=part.size,
                          opc_checksum_algorithm="SHA256", opc_content_sha256=part.sha256)
        created = True
    except service_error as exc:
        if exc.status != 412:
            raise
        # Another writer won the conditional create. Its bytes must match.
        created = False
    _verify(client, namespace, bucket, client.head_object(namespace, bucket, part.key).headers, part)
    return created


def _report(prefix, parts, created=None):
    receipt = {"prefix": prefix, "objects": len(parts), "records": sum(part.records for part in parts),
               "bytes": sum(part.size for part in parts)}
    if created is not None:
        receipt.update(created=created, already_present=len(parts) - created)
    return receipt


def upload_run(client, service_error, directory, run_id, namespace, bucket, compartment_id):
    parts = partitions(directory, run_id)
    _check_bucket(client, namespace, bucket, compartment_id)
    pending = [part for part in parts if not _already_present(client, service_error, namespace, bucket, part)]
    created = 0
    for part in pending:
        # Recheck the exact bytes being transmitted if the local run changed after validation.
        body = part.path.read_bytes()
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        if digest != part.sha256:
            raise ValueError(f"Local partition changed after validation: {part.path}")
        created += _create_verified(client, service_error, namespace, bucket, part, body)
    return _report(_run_prefix(run_id), parts, created)


def _day_partitions(prefix, day, events):
    buffers = defaultdict(BytesIO)
    counts = Counter()
    for event in events:
        line = (json_line(event) + "\n").encode("utf-8")
        buffers[event.service].write(line)
        counts[event.service] += 1

    for service in sorted(buffers):
        relative = Path(service, f"{day.isoformat()}_log.jsonl")
        body = buffers.pop(service).getvalue()
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        part = Partition(relative, prefix + relative.as_posix(), len(body), digest, counts[service])
        yield part, body


def _publish_day(client, service_error, namespace, bucket, prefix, day, events):
    parts = []
    created = 0
    for part, body in _day_partitions(prefix, day, events):
        if not _already_present(client, service_error, namespace, bucket, part):
            created += _create_verified(client, service_error, namespace, bucket, part, body)
        parts.append(part)
    return parts, created


def publish_run(client, service_error, *, start_date, lines, seed, run_id, namespace, bucket, compartment_id):
    """Generate directly into OCI. Only one IST day's service buffers are retained."""
    prefix = _run_prefix(run_id)
    _check_bucket(client, namespace, bucket, compartment_id)
    start = datetime.combine(start_date, time.min, tzinfo=IST)
    events = iter_events(start, lines, seed)
    parts = []
    created = 0
    for day, batch in groupby(events, key=lambda event: event.timestamp.astimezone(IST).date()):
        day_parts, day_created = _publish_day(client, service_error, namespace, bucket, prefix, day, batch)
        parts.extend(day_parts)
        created += day_created
    return _report(prefix, parts, created)


def _daily_events(day):
    # Pin the cycle origin so backfills and retries reproduce the original service files.
    offset = (day - _DAILY_EPOCH).days
    cycle, day_in_cycle = divmod(offset, 2)
    first = day - timedelta(days=day_in_cycle)
    if cycle < 0 or first > date.max - timedelta(days=2):
        raise ValueError("Requested date is outside the daily generator range (starts 2026-12-14)")
    start = datetime.combine(first, time.min, tzinfo=IST)
    for event in iter_events(start, 300_000, 42, cycle):
        event_day = event.timestamp.date()
        if event_day > day:
            break
        if event_day == day:
            yield event


def _daily_receipt(day, parts, created=None):
    if len(parts) != len(SERVICES):
        raise PublishError("Incomplete daily service coverage")
    receipt = _report(_DAILY_PREFIX, parts, created)
    receipt.update(day=day.isoformat(), mode="dry-run" if created is None else "publish")
    receipt["partitions"] = [
        {"key": part.key, "records": part.records, "bytes": part.size, "sha256_base64": part.sha256}
        for part in parts
    ]
    return receipt


def preview_day(day):
    parts = [part for part, _ in _day_partitions(_DAILY_PREFIX, day, _daily_events(day))]
    return _daily_receipt(day, parts)


def publish_day(client, service_error, *, day, namespace, bucket, compartment_id):
    _check_bucket(client, namespace, bucket, compartment_id)
    parts, created = _publish_day(client, service_error, namespace, bucket,
                                  _DAILY_PREFIX, day, _daily_events(day))
    return _daily_receipt(day, parts, created)


def add_storage_options(parser, *, daily=False):
    required = _DAILY_DESTINATION_ENV if daily else _DESTINATION_ENV
    parser.epilog = "Required destination environment variables: " + ", ".join(required)
    profile = os.environ.get("OCI_PROFILE") or os.environ.get("OCI_CLI_PROFILE", "DEFAULT")
    config_file = Path(os.environ.get("OCI_CLI_CONFIG_FILE") or "~/.oci/config")
    auth = os.environ.get("OCI_CLI_AUTH") or "api_key"
    if daily:
        parser.set_defaults(config_file=config_file, profile=profile, auth=auth)
        return
    parser.add_argument("--config-file", type=Path, default=config_file)
    parser.add_argument("--profile", default=profile)
    parser.add_argument("--auth", choices=("api_key", "security_token"),
                        default=auth)


def run_oci_command(args):
    daily = args.command == "publish-day"
    required = _DAILY_DESTINATION_ENV if daily else _DESTINATION_ENV
    destination = {key: os.environ.get(key, "").strip() for key in required}
    missing = [key for key, value in destination.items() if not value]
    if missing:
        print("Set the required OCI environment variables: " + ", ".join(missing), file=sys.stderr)
        return 1
    try:
        import oci
    except ImportError:
        print("Install the optional OCI Python SDK (python -m pip install oci) to publish logs.", file=sys.stderr)
        return 1
    try:
        config = oci.config.from_file(str(args.config_file.expanduser()), args.profile)
        if daily and config.get("tenancy") != destination["PAYLOOM_TENANCY_OCID"]:
            raise PublishError("OCI profile does not match the expected tenancy")
        config["region"] = destination["OCI_REGION"]
        options = {}
        if args.auth == "security_token":
            token = Path(config["security_token_file"]).expanduser().read_text().strip()
            key = oci.signer.load_private_key_from_file(str(Path(config["key_file"]).expanduser()),
                                                        config.get("pass_phrase"))
            options["signer"] = oci.auth.signers.SecurityTokenSigner(token, key)
        elif args.auth != "api_key":
            raise PublishError("Supported OCI authentication modes are api_key and security_token")
        client = oci.object_storage.ObjectStorageClient(config, **options)
        location = dict(namespace=destination["OCI_NAMESPACE"], bucket=destination["OCI_BUCKET_NAME"],
                        compartment_id=destination["PAYLOOM_COMPARTMENT_OCID"])
        if daily:
            result = publish_day(client, oci.exceptions.ServiceError, day=args.date, **location)
        elif args.command == "publish":
            result = publish_run(client, oci.exceptions.ServiceError, start_date=args.start_date,
                                 lines=args.lines, seed=args.seed, run_id=args.run_id, **location)
        else:
            result = upload_run(client, oci.exceptions.ServiceError, args.directory,
                                args.run_id or args.directory.resolve().name, **location)
    except oci.exceptions.ServiceError as exc:
        print(f"OCI upload failed (HTTP {exc.status})", file=sys.stderr)
        return 1
    except oci.exceptions.ClientError as exc:
        print(f"OCI client configuration or request failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    except PublishError as exc:
        print(f"Upload failed: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError) as exc:
        print(f"Check the upload input and OCI configuration ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Upload a completed daily PayLoom JSONL directory.")
    parser.set_defaults(command="upload")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--run-id", help="defaults to the dataset directory name")
    add_storage_options(parser)
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("Unrecognized upload arguments. See --help for supported options.")
    return run_oci_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
