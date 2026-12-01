"""RPC deadline envelopes, circuit evidence, and caller commitments."""
from . import circuit, commitment, plan, race
from .store import Ledger

GROUPS = ("plan", "circuit", "race", "commit")
SCHEMA = plan.SCHEMA + circuit.SCHEMA + race.SCHEMA + commitment.SCHEMA
OPERATIONS = {
    "root": ("plan", plan.root), "split": ("plan", plan.split), "release": ("plan", plan.release),
    "policy": ("circuit", circuit.policy), "sample": ("circuit", circuit.sample),
    "permit": ("circuit", circuit.permit), "probe_result": ("circuit", circuit.probe_result),
    "start": ("race", race.start), "finish": ("race", race.finish),
    "compensate": ("race", race.compensate),
    "enroll_authority": ("race", race.enroll_authority),
    "declare": ("commit", commitment.declare),
    "seal": ("commit", commitment.seal),
    "authorize_write": ("commit", commitment.authorize_write),
}


def open_ledger(path):
    return Ledger(path, SCHEMA, OPERATIONS)
