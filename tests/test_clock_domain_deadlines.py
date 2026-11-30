"""Cross clock-domain deadline proofs.

The workbench has no real clock synchronization: every calibration is a
synthetic difference constraint over integer logical clocks. These tests pin
the distinction between a shared offset factor and independent offsets, the
refusal to guess when evidence is missing or contradictory, the rule that
later calibration can only tighten unpublished qualifications without
retroactively enlarging a granted envelope, and the requirement that a race
winner and the root seal cite the same still-valid proof.
"""
import json

from rpcbudget import open_ledger
from rpcbudget.plan import closure
from support import ROOT, Scenario


def child(call="c", domain="B", minimum=1, cap=20, service="svcB", retained=0):
    return dict(call=call, service=service, minimum=minimum, cap=cap,
                weight=1, retained=retained, domain=domain)


def constraint(a, b, lo, hi):
    return {"a": a, "b": b, "lo": lo, "hi": lo if hi is None else hi}


def link(frm, to, bound_ms):
    return {"frm": frm, "to": to, "bound_ms": bound_ms}


class ClockDomainDeadlines(Scenario):
    def policy(self, service="svcB"):
        return self.send("policy", service=service, revision=1, effective=0, bucket=10,
                         lookback=1, minimum=1, failure_pct=50, cooldown=5, probe_ms=4)

    def cross_root(self, deadline=10, domain="A", retained=0):
        return self.send("root", call="r", service="front", starts=0,
                         deadline=deadline, retained=retained, domain=domain)

    def independent_proof(self, proof="p", lo=-5, hi=5, net=7, domains=("A", "B")):
        return self.send("calibrate", proof=proof, domains=list(domains),
                         valid_from=0, valid_to=100,
                         constraints=[constraint(domains[1], domains[0], lo, hi)],
                         links=[link(domains[0], domains[1], net)])

    def cross_split(self, contract="absolute", at=1, spec=None, proof="p", parent="r"):
        return self.send("split", fanout="f", parent=parent, at=at,
                         children=[child() if spec is None else spec],
                         proof=proof, contract=contract if proof else None)

    def start_attempt(self, at=1, call="c", attempt="c1"):
        return self.send("start", call=call, attempt=attempt, kind="primary", at=at)

    def finish(self, arrived, attempt="c1", finished=None, **kw):
        return self.send("finish", attempt=attempt,
                         finished=arrived if finished is None else finished,
                         arrived=arrived, outcome="success", payload="x", **kw)

    # --- closure mathematics ---------------------------------------------------

    def test_closure_keeps_shared_factor_exact_and_combines_independent_extremes(self):
        # Independent ±5 readings: the pair interval is the full ten-millisecond span.
        bounds, ok = closure([("B", "A", -5, 5)], ["A", "B"])
        self.assertTrue(ok)
        self.assertEqual(bounds["B"]["A"], (-5, 5))
        # A shared factor is a [0, 0] constraint: the offset uncertainty collapses.
        shared, ok = closure([("B", "A", -5, 5), ("B", "A", 0, 0)], ["A", "B"])
        self.assertTrue(ok)
        self.assertEqual(shared["B"]["A"], (0, 0))
        # Chained domains transitively combine bounds instead of guessing a link.
        chained, ok = closure([("B", "A", -5, 5), ("C", "B", -2, 2)], ["A", "B", "C"])
        self.assertTrue(ok)
        self.assertEqual(chained["C"]["A"], (-7, 7))
        self.assertEqual(chained["A"]["C"], (-7, 7))
        # A negative cycle is a contradiction, not a tighter bound.
        _, ok = closure([("B", "A", 1, 5), ("A", "B", 1, 5)], ["A", "B"])
        self.assertFalse(ok)

    # --- shared vs independent offset factors ---------------------------------

    def test_shared_offset_factor_proves_the_eight_millisecond_interval_timely(self):
        self.cross_root()
        self.independent_proof()
        self.cross_split()
        self.policy()
        self.start_attempt()
        # Independent ±5 evidence: 8 ms of observed work could be 18 ms of root time.
        first = self.finish(9, finished=8)
        self.assertEqual(first["status"], "clock_evidence_unprovable")
        self.assertEqual(first["reason"], "deadline_unprovable")
        self.assertEqual(self.rows("attempts")[0]["state"], "running")
        # The shared calibration factor tightens the cross-domain upper bound to 8.
        tightened = self.send("calibrate", proof="p", domains=["A", "B"],
                              valid_from=0, valid_to=100,
                              constraints=[constraint("B", "A", 0, 0)], links=[])
        self.assertEqual(tightened["revision"], 2)
        self.assertEqual(tightened["offset_bounds"]["B"]["A"], [0, 0])
        second = self.finish(9, finished=8)
        self.assertEqual(second["status"], "winner_selected")
        winner = self.rows("winners")[0]
        self.assertEqual(winner["domain"], "B")
        self.assertEqual(winner["proof"], "p")
        self.assertTrue(self.ledger.audit()["verified"])

    def test_independent_offset_evidence_never_promotes_a_possibly_timely_result(self):
        self.cross_root()
        self.independent_proof()
        self.cross_split()
        self.policy()
        self.start_attempt()
        # Worst compatible reading is 9 - (-5) = 14, past the root deadline of 10.
        decision = self.finish(9, finished=8)
        self.assertEqual(decision["status"], "clock_evidence_unprovable")
        self.assertEqual(self.rows("winners"), [])
        # The attempt remains live, but a reading that is locally late still fences.
        late = self.finish(10, finished=10, effect="write")
        self.assertEqual(late["status"], "late_success")
        self.assertEqual(self.rows("undo_obligations")[0]["domain"], "B")

    def test_proofs_do_not_share_a_translation_cache(self):
        # Proof p carries the shared factor; proof q keeps independent offsets.
        self.cross_root()
        self.independent_proof(proof="p")
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        self.independent_proof(proof="q")
        # The envelope issued under q must not borrow p's zero-width translation.
        receipt = self.send("split", fanout="fq", parent="r", at=1,
                            children=[child("cq")], proof="q", contract="absolute")
        self.assertEqual(receipt["proof"], "q")
        self.policy()
        self.start_attempt(call="cq", attempt="q1")
        decision = self.send("finish", attempt="q1", finished=8, arrived=9,
                             outcome="success", payload="x")
        self.assertEqual(decision["status"], "clock_evidence_unprovable")

    # --- missing and contradictory evidence -----------------------------------

    def test_missing_calibration_is_unprovable_not_a_guessed_offset(self):
        self.cross_root()
        no_proof = self.cross_split(proof=None)
        self.assertEqual(no_proof["status"], "clock_evidence_missing")
        self.assertEqual(no_proof["reason"], "cross_domain_without_proof")
        self.assertEqual([r["call"] for r in self.rows("envelopes")], ["r"])
        # A proof without the offset path and network bound is likewise refused.
        self.send("calibrate", proof="empty", domains=["A", "B"], valid_from=0,
                  valid_to=100, constraints=[], links=[])
        blind = self.send("split", fanout="fb", parent="r", at=1,
                          children=[child("cb")], proof="empty", contract="absolute")
        self.assertEqual(blind["status"], "clock_evidence_missing")
        self.assertIn(blind["reason"], ("offset_unproven", "network_bound_missing"))

    def test_contradictory_calibration_is_rejected_and_keeps_prior_evidence(self):
        self.cross_root()
        self.independent_proof()
        clash = self.send("calibrate", proof="p", domains=["A", "B"],
                          valid_from=0, valid_to=100,
                          constraints=[constraint("B", "A", 6, 10)], links=[])
        self.assertEqual(clash["status"], "clock_proof_conflict")
        self.assertEqual(clash["reason"], "contradictory_offsets")
        proof = self.ledger.db.execute("SELECT revision FROM clock_proofs WHERE proof='p'").fetchone()
        self.assertEqual(proof["revision"], 1)
        self.assertEqual(len(self.rows("clock_constraints")), 1)
        # Relaxing a previously guaranteed network bound is also a contradiction.
        relaxed = self.send("calibrate", proof="p", domains=["A", "B"],
                            valid_from=0, valid_to=100, constraints=[],
                            links=[link("A", "B", 9)])
        self.assertEqual(relaxed["status"], "clock_proof_conflict")
        self.assertEqual(relaxed["reason"], "network_bound_relaxed")

    def test_calibration_outside_its_validity_interval_cannot_be_used(self):
        self.cross_root(deadline=120)
        self.independent_proof()
        wide_child = child("late-c", cap=110)
        expired = self.send("split", fanout="late", parent="r", at=100,
                            children=[wide_child], proof="p", contract="absolute")
        self.assertEqual(expired["status"], "clock_evidence_missing")
        self.assertEqual(expired["reason"], "proof_not_valid_at_split")
        self.cross_split(spec=child("c", cap=110))
        self.policy()
        # Inside the proof window and inside the envelope: admitted.
        inside = self.start_attempt(at=50)
        self.assertEqual(inside["status"], "attempt_started")
        # The same reading past the proof's validity interval can no longer be used.
        expired_start = self.send("start", call="c", attempt="late-one",
                                  kind="primary", at=100)
        self.assertEqual(expired_start["status"], "clock_evidence_missing")
        self.assertEqual(expired_start["reason"], "proof_not_valid_at_start")

    # --- post-issuance tightening without retroactive enlargement --------------

    def test_tightening_qualifies_unpublished_work_but_never_enlarges_a_grant(self):
        self.cross_root()
        self.independent_proof()
        issued = self.cross_split()
        granted = issued["allocations"][0]["millis"]
        self.policy()
        self.start_attempt()
        self.finish(9, finished=8)
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        envelope_after = self.rows("envelopes")[0]
        self.assertEqual(envelope_after["grant_ms"], granted)
        self.assertEqual(envelope_after["deadline"], 1 + granted)
        self.finish(9, finished=8)
        # A second, even tighter calibration cannot extend the already issued envelope.
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[link("A", "B", 2)])
        still = self.rows("envelopes")[0]
        self.assertEqual(still["grant_ms"], granted)
        self.assertEqual(still["deadline"], 1 + granted)

    def test_confirmed_winner_is_not_reopened_by_later_calibration(self):
        self.cross_root()
        self.independent_proof()
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        self.cross_split()
        self.policy()
        self.start_attempt()
        self.finish(9, finished=8)
        # A later attempt cannot dislodge a published winner, calibration notwithstanding.
        other = self.send("start", call="c", attempt="c2", kind="hedge", at=9, hedge_after=1)
        self.assertEqual(other["status"], "race_closed")
        self.assertEqual(len(self.rows("winners")), 1)

    # --- the two pre-issued contract styles ------------------------------------

    def test_hop_contract_prepays_network_bound_and_rejects_oversized_processing(self):
        self.cross_root()
        self.independent_proof(net=7)
        receipt = self.cross_split(contract="hop")
        # Root budget 10, split at 1: 9 ms remain, 7 ms guaranteed network prepay leaves 2.
        self.assertEqual(receipt["allocations"][0]["millis"], 2)
        self.assertEqual(receipt["allocations"][0]["deadline"], 3)
        self.policy()
        self.start_attempt()
        # Four milliseconds of child processing exceeds the three-millisecond class
        # contract (here a 2 ms grant after the root's own retained accounting);
        # switching to the wider absolute contract afterwards is not allowed.
        decision = self.finish(5, finished=5, effect="hop-write")
        self.assertEqual(decision["status"], "late_success")
        obligation = self.rows("undo_obligations")[0]
        self.assertEqual(obligation["domain"], "B")
        envelope = self.rows("envelopes")[0]
        self.assertEqual(envelope["contract"], "hop")

    def test_absolute_contract_admits_when_translation_holds_under_every_offset(self):
        # Root deadline 11 gives a strict ten-millisecond root budget at split time 1.
        self.cross_root(deadline=11)
        self.independent_proof()
        self.cross_split()
        self.policy()
        self.start_attempt()
        # Shared factor makes the root-frame interval exactly 8 ms <= 10 ms.
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        decision = self.finish(9, finished=8)
        self.assertEqual(decision["status"], "winner_selected")

    def test_contract_style_is_fixed_at_issuance(self):
        self.cross_root()
        self.independent_proof()
        self.cross_split(contract="hop")
        envelope = self.rows("envelopes")[0]
        self.assertEqual(envelope["contract"], "hop")
        # Even a perfect later calibration leaves the hop grant and fence untouched.
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        self.assertEqual(self.rows("envelopes")[0]["deadline"], envelope["deadline"])

    # --- seal and side-effect domain consistency -------------------------------

    def test_root_seal_requires_the_same_valid_proof_as_the_winners(self):
        self.cross_root(deadline=20)
        self.independent_proof(proof="p", net=7)
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        self.cross_split(spec=child("c", minimum=5, cap=10))
        self.policy()
        self.start_attempt()
        self.finish(6, finished=5)
        self.send("declare", root="r", at=2, mandatory=["c"], optional=[], quorum=0)
        sealed = self.send("seal", root="r", at=7)
        self.assertEqual(sealed["status"], "outcome_committed")
        self.assertEqual(sealed["evidence"]["accepted"]["c"]["proof"], "p")
        winner = self.rows("winners")[0]
        self.assertEqual((winner["proof"], winner["proof_revision"]), ("p", 2))

    def test_seal_refuses_when_the_cited_proof_expires_before_settlement(self):
        self.cross_root(deadline=20)
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=8,
                  constraints=[constraint("B", "A", 0, 0)], links=[link("A", "B", 7)])
        self.cross_split(spec=child("c", minimum=5, cap=10))
        self.policy()
        self.start_attempt(at=1)
        self.finish(6, finished=5)
        self.send("declare", root="r", at=2, mandatory=["c"], optional=[], quorum=0)
        conflict = self.send("seal", root="r", at=9)
        self.assertEqual(conflict["status"], "clock_seal_conflict")
        self.assertEqual(conflict["reason"], "proof_not_valid_at_seal")

    def test_seal_refuses_when_winners_cite_two_different_proofs(self):
        self.cross_root(deadline=40)
        self.send("calibrate", proof="p1", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[link("A", "B", 2)])
        self.send("calibrate", proof="p2", domains=["A", "B", "C"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0), constraint("C", "A", 0, 0)],
                  links=[link("A", "B", 2), link("A", "C", 2)])
        self.send("split", fanout="f1", parent="r", at=1,
                  children=[child("c1", cap=10)], proof="p1", contract="absolute")
        self.policy(service="svcB")
        self.start_attempt(call="c1", attempt="a1", at=2)
        self.finish(4, attempt="a1", finished=3)
        # A second cross-domain child under a different proof cannot share the seal.
        self.send("split", fanout="f2", parent="r", at=5,
                  children=[child("c2", domain="C", service="svcC", cap=10)],
                  proof="p2", contract="absolute")
        self.policy(service="svcC")
        self.send("start", call="c2", attempt="a2", kind="primary", at=6)
        self.send("finish", attempt="a2", finished=7, arrived=8, outcome="success", payload="y")
        self.send("declare", root="r", at=9, mandatory=["c1", "c2"], optional=[], quorum=0)
        conflict = self.send("seal", root="r", at=10)
        self.assertEqual(conflict["status"], "clock_seal_conflict")
        self.assertEqual(conflict["reason"], "multiple_proofs")
        self.assertEqual(conflict["proofs"], ["p1", "p2"])

    def test_side_effect_obligations_remain_booked_in_the_origin_domain(self):
        self.cross_root()
        self.independent_proof()
        self.cross_split()
        self.policy()
        self.start_attempt()
        # Locally late success still creates an undo obligation in domain B.
        self.finish(10, finished=10, effect="remote-write")
        undo = self.send("compensate", effect="remote-write", at=11, success=True,
                         receipt="undo-1")
        self.assertEqual(undo["status"], "undo_confirmed")
        self.assertEqual(self.rows("undo_obligations")[0]["domain"], "B")

    def test_probe_lease_is_settled_in_its_own_domain_after_tightening(self):
        # The circuit opens, a probe is leased under the original proof, and even
        # after a calibration revision the lease is still settled by its own token.
        self.cross_root(deadline=15)
        self.independent_proof()
        self.cross_split(spec=child("c", minimum=5, cap=20))
        self.send("policy", service="svcB", revision=1, effective=0, bucket=10,
                  lookback=1, minimum=1, failure_pct=50, cooldown=5, probe_ms=8)
        self.send("sample", sample="bad", service="svcB", observed=1, ingested=1,
                  outcome="error")
        blocked = self.start_attempt(at=2)
        self.assertEqual(blocked["circuit"]["status"], "circuit_open")
        leased = self.send("start", call="c", attempt="probe-one", kind="primary",
                           at=8, probe_token="lease-1")
        self.assertEqual(leased["status"], "attempt_started")
        self.assertEqual(leased["probe"], "lease-1")
        # First report is unprovable under independent evidence; lease stays open.
        first = self.finish(12, attempt="probe-one", finished=11)
        self.assertEqual(first["status"], "clock_evidence_unprovable")
        probe = self.ledger.db.execute("SELECT * FROM probes WHERE token='lease-1'").fetchone()
        self.assertEqual(probe["state"], "leased")
        # Tightening does not replace or migrate the old lease; its result closes it.
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        settled = self.finish(12, attempt="probe-one", finished=11)
        self.assertEqual(settled["status"], "winner_selected")
        self.assertEqual(settled["probe_result"], "circuit_closed")
        self.assertEqual(self.ledger.db.execute(
            "SELECT state FROM probes WHERE token='lease-1'").fetchone()["state"], "success")

    # --- structural limits ------------------------------------------------------

    def test_three_domains_four_constraints_and_one_cross_layer_are_enforced(self):
        self.cross_root()
        fourth = self.send("calibrate", proof="wide", domains=["A", "B", "C", "D"],
                           valid_from=0, valid_to=100, constraints=[], links=[])
        self.assertEqual(fourth["status"], "clock_proof_conflict")
        self.assertEqual(fourth["reason"], "domain_limit")
        self.independent_proof(proof="p", domains=("A", "B"))
        self.independent_proof(proof="chain", domains=("A", "C"), net=3)
        over = self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0,
                         valid_to=100,
                         constraints=[constraint("B", "A", -1, 1),
                                      constraint("B", "A", -2, 2),
                                      constraint("B", "A", -3, 3),
                                      constraint("B", "A", -4, 4)], links=[])
        self.assertEqual(over["status"], "clock_proof_conflict")
        self.assertEqual(over["reason"], "constraint_limit")
        # A second cross-domain hop on the same lineage is refused.
        self.send("calibrate", proof="deep", domains=["A", "B", "C"], valid_from=0,
                 valid_to=100,
                 constraints=[constraint("B", "A", 0, 0), constraint("C", "B", 0, 0)],
                 links=[link("A", "B", 2), link("B", "C", 2)])
        self.send("split", fanout="first", parent="r", at=1,
                  children=[child("mid", domain="B")], proof="deep", contract="absolute")
        second_hop = self.send("split", fanout="second", parent="mid", at=2,
                               children=[child("leaf", domain="C", service="svcC")],
                               proof="deep", contract="absolute")
        self.assertEqual(second_hop["status"], "clock_evidence_missing")
        self.assertEqual(second_hop["reason"], "cross_layer_limit")

    # --- backward compatibility -------------------------------------------------

    def test_single_domain_fixtures_keep_their_original_logic(self):
        outcomes = self.fixture("plan-normal", "plan")
        self.assertEqual(outcomes[1]["allocations"], [
            {"call": "analytics", "millis": 30, "deadline": 35},
            {"call": "billing", "millis": 55, "deadline": 60}])
        self.assertEqual(outcomes[1]["proof"], None)
        self.compare_fresh_replay()

    def test_race_fixture_runs_under_the_default_root_domain_without_a_proof(self):
        self.fixture("race-basis")
        race = self.fixture("race-normal", "race")
        self.assertEqual(race[-1]["status"], "winner_selected")
        winner = self.rows("winners")[0]
        self.assertIsNone(winner["proof"])
        self.assertEqual(winner["domain"], "root")
        self.compare_fresh_replay()

    def test_cross_domain_journal_replays_byte_for_byte(self):
        self.cross_root()
        self.independent_proof()
        self.cross_split()
        self.policy()
        self.start_attempt()
        self.finish(9, finished=8)
        self.send("calibrate", proof="p", domains=["A", "B"], valid_from=0, valid_to=100,
                  constraints=[constraint("B", "A", 0, 0)], links=[])
        self.finish(9, finished=8)
        self.compare_fresh_replay()
        self.assertTrue(self.ledger.audit()["verified"])
