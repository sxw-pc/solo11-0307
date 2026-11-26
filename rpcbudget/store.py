"""Atomic command receipts and independent replay from exact recorded input bytes."""
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .domain import Invalid, identity


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def distinct_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def reject_constant(value):
    raise Invalid(f"unsupported JSON constant: {value}")


def decode(raw):
    try:
        return json.loads(raw, object_pairs_hook=distinct_object, parse_constant=reject_constant)
    except (UnicodeError, ValueError) as error:
        raise Invalid(f"invalid JSON: {error}") from error


class Ledger:
    def __init__(self, path, schema, operations):
        self.schema = schema
        self.operations = operations
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        try:
            self.db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS journal(
                    seq INTEGER PRIMARY KEY, event TEXT UNIQUE NOT NULL,
                    raw BLOB NOT NULL, sha256 TEXT NOT NULL, result TEXT NOT NULL
                );
            """ + schema + "COMMIT;")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def apply(self, raw, group=None):
        if not isinstance(raw, bytes):
            raise Invalid("command must be UTF-encoded bytes")
        event = decode(raw)
        if not isinstance(event, dict) or set(event) != {"id", "op", "data"}:
            raise Invalid("command requires exactly id, op and data")
        key = identity(event["id"])
        op = identity(event["op"])
        if op not in self.operations or not isinstance(event["data"], dict):
            raise Invalid("unknown operation or invalid command data")
        owner, action = self.operations[op]
        if group is not None and owner != group:
            raise Invalid(f"{op} belongs to {owner}, not {group}")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = self.db.execute("SELECT raw,result FROM journal WHERE event=?", (key,)).fetchone()
            if old:
                if raw != old["raw"]:
                    raise Invalid(f"event {key} already exists with different bytes")
                result = json.loads(old["result"])
            else:
                try:
                    result = action(self.db, **event["data"])
                except TypeError as error:
                    # Distinguish a malformed envelope from a programming error inside the handler.
                    from inspect import signature
                    try:
                        signature(action).bind(self.db, **event["data"])
                    except TypeError as binding_error:
                        raise Invalid(str(binding_error)) from error
                    raise
                self.db.execute("INSERT INTO journal(event,raw,sha256,result) VALUES(?,?,?,?)",
                                (key, raw, digest(raw), encode(result)))
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def snapshot(self):
        names = self.db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                                AND name != 'journal' AND name NOT LIKE 'sqlite_%'
                                ORDER BY name""").fetchall()
        tables = {}
        for (name,) in names:
            rows = (dict(row) for row in self.db.execute(f'SELECT * FROM "{name}"'))
            tables[name] = sorted(rows, key=encode)
        return tables

    def audit(self):
        self.db.execute("BEGIN")
        try:
            events = self.db.execute("SELECT * FROM journal ORDER BY seq").fetchall()
            expected = self.snapshot()
        finally:
            self.db.rollback()
        with TemporaryDirectory(prefix="middleware-replay-") as directory:
            path = Path(directory) / "fresh.sqlite"
            assert not path.exists()
            with Ledger(path, self.schema, self.operations) as replay:
                for row in events:
                    if digest(row["raw"]) != row["sha256"]:
                        return {"verified": False, "event": row["event"], "reason": "raw_digest"}
                    event = decode(row["raw"])
                    if event["id"] != row["event"]:
                        return {"verified": False, "event": row["event"], "reason": "event_identity"}
                    if encode(replay.apply(row["raw"])) != row["result"]:
                        return {"verified": False, "event": row["event"], "reason": "decision"}
                actual = replay.snapshot()
        differences = sorted(t for t in expected.keys() | actual.keys()
                             if expected.get(t) != actual.get(t))
        return {"verified": not differences, "decisions": len(events),
                "tables": len(expected), "differences": differences,
                "state_sha256": digest(encode(actual).encode("utf-8"))}

    def export(self, destination):
        """Write exact replayable bytes as length-independent hexadecimal lines."""
        rows = self.db.execute("SELECT raw FROM journal ORDER BY seq")
        with Path(destination).open("x", encoding="ascii", newline="\n") as stream:
            for (raw,) in rows:
                stream.write(raw.hex() + "\n")


def records(path):
    for number, raw in enumerate(Path(path).read_bytes().splitlines(), 1):
        if raw.strip():
            yield number, raw
