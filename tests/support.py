import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from rpcbudget import open_ledger
from rpcbudget.domain import Invalid
from rpcbudget.store import records

ROOT = Path(__file__).resolve().parent.parent


class Scenario(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="middleware-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "work.sqlite"
        self.assertFalse(self.path.exists())
        self.ledger = open_ledger(self.path)
        self.addCleanup(lambda: self.ledger.db.close())
        self.n = 0

    def send(self, op, **data):
        self.n += 1
        return self.ledger.apply(json.dumps({"id":f"cmd-{self.n}","op":op,"data":data}).encode())

    def fixture(self, name, group=None):
        return [self.ledger.apply(raw, group) for _,raw in records(ROOT / "fixtures" / f"{name}.jsonl")]

    def rows(self, table):
        return self.ledger.snapshot()[table]

    def reopen(self):
        self.ledger.db.close()
        self.ledger = open_ledger(self.path)

    def compare_fresh_replay(self):
        destination = self.root / "fresh.sqlite"
        export = self.root / "evidence.hex"
        before = self.ledger.snapshot()
        self.ledger.export(export)
        self.assertFalse(destination.exists())
        with open_ledger(destination) as replay:
            output = [replay.apply(bytes.fromhex(raw.decode("ascii"))) for _,raw in records(export)]
            self.assertEqual(before, replay.snapshot())
            self.assertEqual(replay.audit(), self.ledger.audit())
        return output

    def interrupt(self, table):
        """Inject a SQLite failure after earlier writes in the same business command."""
        self.ledger.db.execute(f"CREATE TEMP TRIGGER fail_write BEFORE INSERT ON {table} "
                               "BEGIN SELECT RAISE(ABORT,'injected write failure'); END")
