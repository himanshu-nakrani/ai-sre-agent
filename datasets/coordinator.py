#!/usr/bin/env python3
"""Single-writer exact-path append queue for validated synthetic shards.

The release worktree owns only datasets/<dataset>.jsonl.  Shards are read from
the generation worktree, revalidated, globally deduplicated, and appended in
whole 1000-record batches.  No sibling data files or manifests are produced.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from validate import DATASETS, ValidationError, full_hash, iter_valid_records, load_line
from semantic_validate import validate_file, validate_record, validate_alert_correlations

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path("/root/git/ai-sre-agent")
DATA = ROOT / "datasets"
SHARDS = SOURCE / "datasets" / ".work" / "release-v11-shards"
WORK = DATA / ".work"
DB_PATH = WORK / "append.sqlite3"
BATCH = 1000
LIMIT = 100 * 1024 * 1024
EXPECTED_PROVENANCE = {
    "generator_version": "mistral-synthetic-v11",
    "seed": "mistral-eval-2027-01-01-v11",
    "generator_sha256": "51af9222fed29cc4d2dbf61879cfb71e548de57eec11a5df4f52052593d3e8c2",
}


def require_release_provenance(receipt: dict[str, Any]) -> None:
    if receipt.get("provenance") != EXPECTED_PROVENANCE:
        raise ValidationError(f"shard provenance does not match the frozen v11 release contract: {receipt.get('provenance')}")
TARGETS = {"incident_scenarios": 150000, "root_cause_grading": 100000, "remediation_approval": 100000, "alert_triage": 150000}
SHARD_RE = re.compile(r"_(\d+)_(\d+)\.jsonl$")


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def connect() -> sqlite3.Connection:
    WORK.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=300)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=300000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS state (
            dataset TEXT PRIMARY KEY, next_start INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0, batch INTEGER NOT NULL DEFAULT 1,
            bytes INTEGER NOT NULL DEFAULT 0, sha256 TEXT NOT NULL DEFAULT '',
            done INTEGER NOT NULL DEFAULT 0, stop_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS seen (
            dataset TEXT NOT NULL, content_hash TEXT NOT NULL,
            full_hash TEXT NOT NULL, record_id TEXT NOT NULL,
            PRIMARY KEY(dataset, content_hash), UNIQUE(dataset, record_id)
        );
        CREATE TABLE IF NOT EXISTS pending (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, dataset TEXT NOT NULL,
            record_id TEXT NOT NULL, content_hash TEXT NOT NULL,
            full_hash TEXT NOT NULL, line TEXT NOT NULL,
            source_path TEXT NOT NULL, source_line INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS pending_order ON pending(dataset, seq);
        CREATE TABLE IF NOT EXISTS shards (
            dataset TEXT NOT NULL, path TEXT NOT NULL, start INTEGER NOT NULL,
            end INTEGER NOT NULL, sha256 TEXT NOT NULL, records INTEGER NOT NULL,
            bytes INTEGER NOT NULL, status TEXT NOT NULL,
            PRIMARY KEY(dataset, path)
        );
        CREATE TABLE IF NOT EXISTS batches (
            dataset TEXT NOT NULL, batch INTEGER NOT NULL, path TEXT NOT NULL,
            records INTEGER NOT NULL, bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
            first_id TEXT NOT NULL, last_id TEXT NOT NULL,
            before_bytes INTEGER NOT NULL, after_bytes INTEGER NOT NULL,
            before_sha256 TEXT NOT NULL, after_sha256 TEXT NOT NULL,
            status TEXT NOT NULL, commit_sha TEXT, pushed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(dataset, batch)
        );
        CREATE TABLE IF NOT EXISTS errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, dataset TEXT NOT NULL,
            path TEXT NOT NULL, error TEXT NOT NULL, created_at TEXT NOT NULL
        );
    """)
    for dataset in DATASETS:
        db.execute("INSERT OR IGNORE INTO state(dataset) VALUES (?)", (dataset,))
    db.commit()
    for dataset in DATASETS:
        initialize_existing(db, dataset)
    return db


def initialize_existing(db: sqlite3.Connection, dataset: str) -> None:
    """Recover state from an exact file if the ignored DB was lost.

    Existing records are loaded into the dedupe index.  Shards are then scanned
    from ordinal zero; already released records are skipped as idempotent dupes.
    """
    state = db.execute("SELECT * FROM state WHERE dataset=?", (dataset,)).fetchone()
    path = DATA / f"{dataset}.jsonl"
    if state["total"] or state["bytes"] or not path.exists():
        recover_append(db, dataset)
        return
    receipt = validate_file(dataset, path, keep_duplicates=False)
    if dataset == "alert_triage":
        validate_alert_correlations([path])
    if receipt["records"] % BATCH:
        raise ValidationError(f"existing {path} is not on a 1000-record boundary")
    with db:
        for _, record, logical_hash in iter_valid_records(dataset, path, keep_duplicates=False):
            db.execute("INSERT INTO seen(dataset,content_hash,full_hash,record_id) VALUES (?,?,?,?)",
                       (dataset, logical_hash, full_hash(record), record["id"]))
        db.execute("UPDATE state SET total=?,bytes=?,sha256=?,batch=? WHERE dataset=?",
                   (receipt["records"], receipt["bytes"], receipt["sha256"], receipt["records"] // BATCH + 1, dataset))
    if receipt["bytes"] >= LIMIT or receipt["records"] >= TARGETS[dataset]:
        db.execute("UPDATE state SET done=1,stop_reason='existing boundary' WHERE dataset=?", (dataset,))
        db.commit()


def recover_append(db: sqlite3.Connection, dataset: str) -> None:
    """Remove only an uncommitted partial append after verifying its prefix."""
    state = db.execute("SELECT * FROM state WHERE dataset=?", (dataset,)).fetchone()
    path = DATA / f"{dataset}.jsonl"
    if not path.exists():
        if state["bytes"]:
            raise ValidationError(f"missing released file {path}")
        return
    actual = path.stat().st_size
    if actual == state["bytes"]:
        if state["sha256"] and sha_file(path) != state["sha256"]:
            raise ValidationError(f"released file hash mismatch: {path}")
        return
    if actual < state["bytes"]:
        raise ValidationError(f"released file shrank unexpectedly: {path}")
    # A crash during append can leave a tail.  Verify the old prefix before
    # truncating only that coordinator-owned, uncommitted tail.
    h = hashlib.sha256()
    with path.open("rb") as f:
        remaining = state["bytes"]
        while remaining:
            block = f.read(min(1024 * 1024, remaining))
            if not block:
                raise ValidationError(f"cannot read released prefix: {path}")
            h.update(block)
            remaining -= len(block)
    if state["sha256"] and h.hexdigest() != state["sha256"]:
        raise ValidationError(f"partial append prefix mismatch; quarantine required: {path}")
    with path.open("r+b") as f:
        f.truncate(state["bytes"])
        f.flush()
        os.fsync(f.fileno())


def shard_bounds(path: Path) -> tuple[int, int] | None:
    m = SHARD_RE.search(path.name)
    return (int(m.group(1)), int(m.group(2))) if m else None


def find_shard(dataset: str, start: int) -> Path | None:
    folder = SHARDS / dataset
    if not folder.exists():
        return None
    found = []
    for path in folder.glob("*.jsonl"):
        bounds = shard_bounds(path)
        if bounds and bounds[0] == start:
            found.append((bounds[1], path))
    if not found:
        return None
    found.sort(key=lambda x: (x[0], str(x[1])))
    first_hash = sha_file(found[0][1])
    for _, path in found[1:]:
        if sha_file(path) != first_hash:
            raise ValidationError(f"conflicting shards for {dataset} at {start}")
    return found[0][1]


def error(db: sqlite3.Connection, dataset: str, path: str, exc: Exception) -> None:
    db.execute("INSERT INTO errors(dataset,path,error,created_at) VALUES (?,?,?,?)", (dataset, path, str(exc), now()))
    db.commit()


def consume_shard(db: sqlite3.Connection, dataset: str, path: Path, start: int, end: int) -> dict[str, Any]:
    # Complete validation happens before any state mutation.
    receipt = validate_file(dataset, path, keep_duplicates=True)
    require_release_provenance(receipt)
    if dataset == "alert_triage":
        validate_alert_correlations([path])
    inserted = duplicates = 0
    try:
        with db:
            for line_no, record, logical_hash in iter_valid_records(dataset, path, keep_duplicates=True):
                rid = record["id"]
                full = full_hash(record)
                by_id = db.execute("SELECT full_hash FROM seen WHERE dataset=? AND record_id=?", (dataset, rid)).fetchone()
                if by_id and by_id["full_hash"] != full:
                    raise ValidationError(f"same ID with different content: {rid}")
                by_content = db.execute("SELECT record_id FROM seen WHERE dataset=? AND content_hash=?", (dataset, logical_hash)).fetchone()
                if by_id or by_content:
                    duplicates += 1
                    continue
                line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
                db.execute("INSERT INTO seen(dataset,content_hash,full_hash,record_id) VALUES (?,?,?,?)", (dataset, logical_hash, full, rid))
                db.execute("INSERT INTO pending(dataset,record_id,content_hash,full_hash,line,source_path,source_line) VALUES (?,?,?,?,?,?,?)",
                           (dataset, rid, logical_hash, full, line, str(path), line_no))
                inserted += 1
            db.execute("INSERT OR REPLACE INTO shards(dataset,path,start,end,sha256,records,bytes,status) VALUES (?,?,?,?,?,?,?,'consumed')",
                       (dataset, str(path), start, end, receipt["sha256"], receipt["records"], receipt["bytes"]))
            db.execute("UPDATE state SET next_start=? WHERE dataset=?", (end, dataset))
    except Exception as exc:
        error(db, dataset, str(path), exc)
        raise
    return {"shard": str(path), "records": receipt["records"], "inserted": inserted, "duplicates": duplicates, "sha256": receipt["sha256"]}


def validate_tail(dataset: str, path: Path, offset: int, expected_records: int) -> None:
    count = 0
    with path.open("rb") as f:
        f.seek(offset)
        for line_no, raw in enumerate(f, 1):
            if not raw.strip():
                raise ValidationError(f"blank appended line at {path}:{line_no}")
            record = load_line(raw.decode("utf-8"))
            errors = validate_record(dataset, record)
            if errors:
                raise ValidationError(f"invalid appended record {path}:{line_no}: {errors}")
            count += 1
    if count != expected_records:
        raise ValidationError(f"appended record count mismatch: {count} != {expected_records}")


def emit(db: sqlite3.Connection, dataset: str) -> dict[str, Any] | None:
    state = db.execute("SELECT * FROM state WHERE dataset=?", (dataset,)).fetchone()
    if state["done"] or state["total"] >= TARGETS[dataset]:
        return None
    rows = db.execute("SELECT * FROM pending WHERE dataset=? ORDER BY seq LIMIT ?", (dataset, BATCH)).fetchall()
    if len(rows) < BATCH or state["total"] + BATCH > TARGETS[dataset]:
        return None
    path = DATA / f"{dataset}.jsonl"
    payload = ("\n".join(row["line"] for row in rows) + "\n").encode("utf-8")
    before = path.stat().st_size if path.exists() else 0
    if before != state["bytes"]:
        recover_append(db, dataset)
        before = path.stat().st_size if path.exists() else 0
    if before + len(payload) >= LIMIT:
        with db:
            db.execute("UPDATE state SET done=1,stop_reason=? WHERE dataset=?", (f"size cap: next batch would reach {before + len(payload)} bytes", dataset))
        return {"stopped": True, "dataset": dataset, "total": state["total"], "bytes": before, "reason": "size_cap", "next_batch_bytes": len(payload)}
    batch = state["batch"]
    before_sha = sha_file(path) if before else ""
    after_sha = hashlib.sha256()
    if before:
        with path.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                after_sha.update(block)
    after_sha.update(payload)
    digest = after_sha.hexdigest()
    first_id, last_id = rows[0]["record_id"], rows[-1]["record_id"]
    seq_start, seq_end = rows[0]["seq"], rows[-1]["seq"]
    existing = db.execute("SELECT * FROM batches WHERE dataset=? AND batch=?", (dataset, batch)).fetchone()
    if existing:
        raise ValidationError(f"batch already exists: {dataset} #{batch}")
    # Validate every serialized record before touching the release file.
    for row in rows:
        record = load_line(row["line"])
        errors = validate_record(dataset, record)
        if errors:
            raise ValidationError(f"pending record invalid: {errors}")
    try:
        with path.open("ab") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        validate_tail(dataset, path, before, BATCH)
        if path.stat().st_size != before + len(payload) or sha_file(path) != digest:
            raise ValidationError(f"append verification failed: {path}")
        # The file append and its metadata become visible together.  If the
        # process dies before this transaction, recovery truncates the tail and
        # leaves the pending rows available for a retry.
        with db:
            db.execute("""INSERT INTO batches(dataset,batch,path,records,bytes,first_id,last_id,before_bytes,after_bytes,before_sha256,after_sha256,status,sha256)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,'ready',?)""",
                       (dataset, batch, str(path.relative_to(ROOT)), BATCH, len(payload), first_id, last_id,
                        before, before + len(payload), before_sha, digest, digest))
            db.execute("DELETE FROM pending WHERE dataset=? AND seq BETWEEN ? AND ?", (dataset, seq_start, seq_end))
            db.execute("UPDATE state SET total=total+1000,batch=batch+1,bytes=?,sha256=? WHERE dataset=?",
                       (before + len(payload), digest, dataset))
    except Exception as exc:
        error(db, dataset, str(path), exc)
        raise
    return {"dataset": dataset, "batch": batch, "total": state["total"] + BATCH, "path": str(path.relative_to(ROOT)),
            "records": BATCH, "bytes": len(payload), "file_bytes": before + len(payload), "sha256": digest,
            "first_id": first_id, "last_id": last_id}


def next_batch(db: sqlite3.Connection, dataset: str) -> dict[str, Any] | None:
    # Never create a new append while an earlier batch awaits commit/push.
    waiting = db.execute("SELECT * FROM batches WHERE dataset=? AND pushed=0 ORDER BY batch LIMIT 1", (dataset,)).fetchone()
    if waiting:
        return {"dataset": dataset, "batch": waiting["batch"], "total": waiting["batch"] * BATCH,
                "path": waiting["path"], "records": waiting["records"], "bytes": waiting["bytes"],
                "file_bytes": waiting["after_bytes"], "sha256": waiting["after_sha256"],
                "first_id": waiting["first_id"], "last_id": waiting["last_id"],
                "commit_sha": waiting["commit_sha"], "pushed": bool(waiting["pushed"]), "existing": True,
                "status": waiting["status"]}
    state = db.execute("SELECT * FROM state WHERE dataset=?", (dataset,)).fetchone()
    if state["done"] or state["total"] >= TARGETS[dataset]:
        return {"stopped": True, "dataset": dataset, "total": state["total"], "bytes": state["bytes"], "reason": state["stop_reason"] or "target"}
    result = emit(db, dataset)
    if result is not None:
        return result
    path = find_shard(dataset, state["next_start"])
    if path is None:
        return None
    bounds = shard_bounds(path)
    assert bounds is not None
    consume_shard(db, dataset, path, *bounds)
    return emit(db, dataset)


def mark_committed(db: sqlite3.Connection, dataset: str, batch: int, sha: str) -> None:
    with db:
        db.execute("UPDATE batches SET commit_sha=?,status='committed' WHERE dataset=? AND batch=?", (sha, dataset, batch))


def mark_pushed(db: sqlite3.Connection, dataset: str, batch: int) -> None:
    with db:
        db.execute("UPDATE batches SET pushed=1,status='pushed' WHERE dataset=? AND batch=?", (dataset, batch))


def status(db: sqlite3.Connection) -> dict[str, Any]:
    states = [dict(row) for row in db.execute("SELECT * FROM state ORDER BY dataset")]
    batches = [dict(row) for row in db.execute("SELECT dataset,batch,path,records,bytes,after_bytes,after_sha256,status,commit_sha,pushed FROM batches ORDER BY dataset,batch")]
    errors = [dict(row) for row in db.execute("SELECT * FROM errors ORDER BY id")]
    return {"states": states, "batches": batches, "errors": errors}


def validate_release(db: sqlite3.Connection, dataset: str) -> dict[str, Any]:
    path = DATA / f"{dataset}.jsonl"
    if not path.exists():
        return {"dataset": dataset, "records": 0, "valid": True, "bytes": 0}
    receipt = validate_file(dataset, path, keep_duplicates=False)
    require_release_provenance(receipt)
    if dataset == "alert_triage":
        receipt["cross_record"] = validate_alert_correlations([path])
    state = db.execute("SELECT * FROM state WHERE dataset=?", (dataset,)).fetchone()
    if receipt["records"] != state["total"] or receipt["bytes"] != state["bytes"] or receipt["sha256"] != state["sha256"]:
        raise ValidationError(f"release/state mismatch for {dataset}")
    return receipt


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("next", "status", "validate"))
    p.add_argument("dataset", choices=DATASETS, nargs="?")
    args = p.parse_args()
    db = connect()
    try:
        if args.command == "next":
            if not args.dataset:
                p.error("next requires dataset")
            print(json.dumps(next_batch(db, args.dataset), sort_keys=True))
        elif args.command == "validate":
            if not args.dataset:
                p.error("validate requires dataset")
            print(json.dumps(validate_release(db, args.dataset), sort_keys=True))
        else:
            print(json.dumps(status(db), sort_keys=True))
    finally:
        db.close()


if __name__ == "__main__":
    main()
