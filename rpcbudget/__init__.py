"""RPC deadline envelopes, circuit evidence, and caller commitments."""
from . import circuit, commitment, plan, race
from .store import Ledger

GROUPS = ("plan", "circuit", "race", "commit")
SCHEMA = plan.SCHEMA + circuit.SCHEMA + race.SCHEMA + commitment.SCHEMA
OPERATIONS = {
    "root": ("plan", plan.root), "split": ("plan", plan.split), "release": ("plan", plan.release),
    "policy": ("circuit", circuit.policy), "sample": ("circuit", circuit.sample),
    "permit": ("circuit", circuit.permit), "probe_result": ("circuit", circuit.probe_result),
    "health_complete": ("circuit", circuit.record_complete),
    "health_censor": ("circuit", circuit.record_censor),
    "start": ("race", race.start), "finish": ("race", race.finish),
    "cancel": ("race", race.cancel),
    "observe_endpoint": ("race", race.observe_endpoint),
    "compensate": ("race", race.compensate),
    "experiment_plan": ("circuit", circuit.experiment_plan),
    "experiment_complete": ("circuit", circuit.experiment_complete), "declare": ("commit", commitment.declare),
    "seal": ("commit", commitment.seal),
}


def open_ledger(path):
    return Ledger(path, SCHEMA, OPERATIONS)
