"""Load the six-service PayLoom INC-001 incident window from OCI into Oracle 26ai."""
import argparse
from datetime import date, datetime, time
from getpass import getpass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from syntheticDataGenerator.payloom.events import IST
from . import pilot_db, sample


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Set the environment variable {name}")
    return value


def cloud():
    import oci
    from types import SimpleNamespace

    region = required("OCI_REGION")
    if region != sample.REGION:
        raise ValueError(f"This ingestion pilot uses {sample.REGION}")
    cfg = oci.config.from_file(
        str(Path(os.environ.get("OCI_CLI_CONFIG_FILE", "~/.oci/config")).expanduser()),
        os.environ.get("OCI_PROFILE", "DEFAULT"),
    )
    dest = {
        "tenancy_id": required("PAYLOOM_TENANCY_OCID"),
        "compartment_id": required("PAYLOOM_COMPARTMENT_OCID"),
        "bucket_id": required("PAYLOOM_BUCKET_OCID"),
        "bucket": required("OCI_BUCKET_NAME"),
        "namespace": required("OCI_NAMESPACE"),
        "region": region,
    }
    if cfg["tenancy"] != dest["tenancy_id"] or cfg["region"] != region:
        raise ValueError("OCI profile and configured tenancy or region differ")
    signer = None
    if cfg.get("security_token_file"):
        token = Path(cfg["security_token_file"]).expanduser().read_text().strip()
        key = oci.signer.load_private_key_from_file(
            str(Path(cfg["key_file"]).expanduser()), cfg.get("pass_phrase")
        )
        signer = oci.auth.signers.SecurityTokenSigner(token, key)
    return SimpleNamespace(config=cfg, signer=signer, dest=dest)


def source_manifest(storage, dest, day, services=sample.SERVICES):
    ns, bucket = dest["namespace"], dest["bucket"]
    info = storage.get_bucket(ns, bucket).data
    if (info.id, info.compartment_id, info.namespace, info.name) != (
        dest["bucket_id"], dest["compartment_id"], ns, bucket
    ):
        raise ValueError("Unexpected Object Storage bucket identity")
    selected = []
    for service in services:
        key = f"synthetic/payloom/{service}/{day.isoformat()}_log.jsonl"
        cursor = None
        matches = []
        while True:
            page = storage.list_objects(ns, bucket, prefix=key, start=cursor, fields="name,size,etag,md5").data
            matches.extend(obj for obj in page.objects if obj.name == key)
            if not page.next_start_with:
                break
            if page.next_start_with == cursor:
                raise ValueError("Repeated Object Storage page cursor")
            cursor = page.next_start_with
        if len(matches) != 1:
            raise ValueError(f"Expected one daily source at {key}")
        obj = matches[0]
        selected.append({"key": key, "etag": obj.etag, "size": obj.size, "md5": obj.md5})
    return selected


def connect():
    import oracledb

    user = required("PAYLOOM_DB_USER")
    if user.strip().upper() in {"SYS", "SYSTEM", "ADMIN"}:
        raise ValueError("Use the dedicated loader account")
    options = {}
    wallet = os.environ.get("PAYLOOM_DB_WALLET_DIR")
    if wallet:
        directory = str(Path(wallet).expanduser())
        options.update(wallet_location=directory, config_dir=directory,
                       wallet_password=required("PAYLOOM_DB_WALLET_PASSWORD"))
    return oracledb.connect(
        user=user, dsn=required("PAYLOOM_DB_DSN"),
        password=os.environ.get("PAYLOOM_DB_PASSWORD") or getpass("PayLoom loader password: "),
        **options,
    )


def incident_window(day):
    return datetime.combine(day, time(1, 45), IST), datetime.combine(day, time(2, 15), IST)


def evaluation_windows(day):
    """Exact slices around four incidents and a normal-traffic control."""
    pairs = [((1, 40), (2, 40)), ((4, 40), (5, 20)), ((8, 55), (9, 35)),
             ((14, 10), (14, 50)), ((19, 40), (20, 20))]
    return [(datetime.combine(day, time(*left), IST), datetime.combine(day, time(*right), IST)) for left, right in pairs]


def run(day, work, tokenizer_path, *, evaluation=False):
    import oci
    from tokenizers import Tokenizer
    from . import audit

    windows = evaluation_windows(day) if evaluation else None
    start, end = (windows[0][0], windows[-1][1]) if windows else incident_window(day)
    services = sample.ALL_SERVICES if evaluation else sample.SERVICES
    config = sample.embedding_config(tokenizer_path, start, end, services=services, windows=windows)
    tok = Tokenizer.from_file(str(tokenizer_path))
    tok.no_padding()
    tok.no_truncation()
    region = cloud()
    options = {"signer": region.signer} if region.signer else {}
    storage = oci.object_storage.ObjectStorageClient(region.config, **options)
    manifest = source_manifest(storage, region.dest, day, services)
    sources, events = [], []
    for item in manifest:
        source, selected = sample.read_object(storage, region.dest, item, day, start, end, windows=windows)
        sources.append(source)
        events.extend(selected)
    event_limit = 50000 if evaluation else 5000
    if len(events) > event_limit:
        raise ValueError(f"This import supports at most {event_limit:,} selected events")
    chunks = sample.build_chunks(events, lambda text: len(tok.encode(text, add_special_tokens=False).ids))
    chunk_limit = 10000 if evaluation else 2000
    if len(chunks) > chunk_limit:
        raise ValueError(f"This import supports at most {chunk_limit:,} chunks")
    with connect() as conn:
        pilot_db.ensure_schema(conn)
        new_vectors = sample.embed_cached(work, region, config, chunks)
        dataset = pilot_db.load_pilot(conn, config, sources, events, chunks)
        checks = audit.verify(conn, dataset["dataset_id"], sources, events, chunks, start, end, windows=windows)
    return {"dataset": dataset, "new_document_vectors": new_vectors, "audit": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="Daily partition date in IST")
    parser.add_argument("--evaluation", action="store_true", help="Import exact slices covering the four test incidents and a normal-traffic control")
    args = parser.parse_args()
    os.umask(0o077)
    work = Path(required("PAYLOOM_PILOT_WORK")).expanduser().resolve()
    if work.is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("Choose a private checkpoint directory outside the checkout")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    if work.stat().st_mode & 0o077 or work.stat().st_uid != os.getuid():
        raise ValueError("Use a checkpoint directory owned by and accessible only to the loader user")
    receipt = run(args.date, work, Path(required("PAYLOOM_TOKENIZER_PATH")).expanduser(), evaluation=args.evaluation)
    payload = json.dumps(receipt, indent=2, allow_nan=False)
    with NamedTemporaryFile(mode="w", dir=work, delete=False, encoding="utf-8") as stream:
        temp_path = Path(stream.name)
        try:
            stream.write(payload + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            temp_path.replace(work / f"{receipt['dataset']['dataset_id']}-receipt.json")
        finally:
            temp_path.unlink(missing_ok=True)
    print(payload)


if __name__ == "__main__":
    main()
