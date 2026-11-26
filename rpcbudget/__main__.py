"""Run fixtures, inspect the business projections, and replay recorded commands."""
import argparse
import json
from pathlib import Path
import sys

from . import open_ledger, GROUPS
from .domain import Invalid
from .store import records


FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def apply_file(ledger, file, group=None, hexadecimal=False):
    outcomes = []
    for number, raw in records(file):
        try:
            if hexadecimal:
                raw = bytes.fromhex(raw.decode("ascii"))
            outcomes.append(ledger.apply(raw, group))
        except ValueError as error:
            raise Invalid(f"{file}:{number}: {error}") from error
    return outcomes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="workbench.sqlite", help="path to the SQLite state file")
    commands = parser.add_subparsers(dest="command", required=True)
    for group in (*GROUPS, "apply"):
        commands.add_parser(group).add_argument("fixture", type=Path)
    demo = commands.add_parser("demo")
    demo.add_argument("--fixture", type=Path, default=FIXTURES / "demo.jsonl")
    commands.add_parser("audit")
    commands.add_parser("snapshot")
    commands.add_parser("export").add_argument("file", type=Path)
    commands.add_parser("restore").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        with open_ledger(args.db) as ledger:
            command = args.command
            if command == "audit":
                output = ledger.audit()
            elif command == "snapshot":
                output = ledger.snapshot()
            elif command == "export":
                ledger.export(args.file)
                output = {"exported": str(args.file)}
            elif command == "restore":
                output = apply_file(ledger, args.file, hexadecimal=True)
            else:
                group = command if command in GROUPS else None
                output = apply_file(ledger, args.fixture, group)
        print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        if command == "audit" and not output["verified"]:
            return 1
    except (Invalid, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
