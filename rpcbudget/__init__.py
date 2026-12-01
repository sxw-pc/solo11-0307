"""RPC deadline envelopes, circuit evidence, and caller commitments."""
from . import circuit, commitment, plan, race
from .store import Ledger

GROUPS = ("plan", "circuit", "race", "commit")
SCHEMA = plan.SCHEMA + circuit.SCHEMA + race.SCHEMA + commitment.SCHEMA
OPERATIONS = {
    "root": ("plan", plan.root), "split": ("plan", plan.split), "release": ("plan", plan.release),
    "negotiate": ("plan", plan.negotiate),
    "accept_shortening": ("plan", plan.accept_shortening),
    "policy": ("circuit", circuit.policy), "sample": ("circuit", circuit.sample),
    "permit": ("circuit", circuit.permit), "probe_result": ("circuit", circuit.probe_result),
    "start": ("race", race.start), "finish": ("race", race.finish),
    "compensate": ("race", race.compensate), "declare": ("commit", commitment.declare),
    "seal": ("commit", commitment.seal),
}


def open_ledger(path):
    return Ledger(path, SCHEMA, OPERATIONS)
