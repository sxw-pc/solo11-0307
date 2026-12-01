"""Censored health evidence: hedge cancellations must not fabricate outcomes.

Scenario from the field note, one synthetic service and one revision, at most
twenty synthetic attempts, no network:

* ten requests against the same revision;
* two observe a real success at ~8ms;
* eight have their primary attempt cancelled at ~1ms because a hedge replica
  replied first, and the service endpoint was never observed.

The eight cancellations are *dependently* censored (the cancel is caused by
another replica's result), so they cannot be dropped, cannot be treated as
independent right-censoring and cannot be relabelled as failures or successes.
Health decisions therefore carry assumption-free worst-case bounds plus an
explicitly labelled finite-sample bound, and ordinary traffic stays blocked
until a pre-registered, hedge-independent probe experiment adds real evidence.
"""
import json

from rpcbudget.circuit import cp_upper, health_bounds
from rpcbudget.domain import Invalid
from support import Scenario

SERVICE = "svc"


class CensoredHealth(Scenario):
    def policy(self, failure_pct=50, bucket=1000, lookback=3, probe_ms=50):
        return self.send("policy", service=SERVICE, revision=1, effective=0, bucket=bucket,
                         lookback=lookback, minimum=2, failure_pct=failure_pct,
                         cooldown=5, probe_ms=probe_ms)

    def history(self, censor_op="health_censor"):
        """Eight hedge-won cancellations at ~1ms, two observed successes at ~8ms."""
        for i in range(10):
            t0 = 10 * i
            call = f"r{i:02d}"
            if i < 8:
                status = self.send(
                    censor_op, sample=f"{call}-p", service=SERVICE,
                    observed=t0 + 10, ingested=t0 + 10, attempt=f"{call}-p", call=call,
                    stop_reason="hedge_won", stopped_at=t0 + 10)["status"]
                self.assertEqual(status, "censor_recorded")
            else:
                status = self.send(
                    "health_complete", sample=f"{call}-p", service=SERVICE,
                    observed=t0 + 80, ingested=t0 + 80, outcome="success",
                    attempt=f"{call}-p", call=call)["status"]
                self.assertEqual(status, "complete_recorded")

    def health_rows(self):
        return {r["sample"]: r for r in self.rows("health_observations")}

    # ------------------------------------------------------------------ bounds
    def test_two_successes_eight_censored_keep_unknown_tail_in_the_bounds(self):
        self.policy()
        self.history()
        verdict = self.send("permit", service=SERVICE, at=1000)
        # The unknown tail is part of the evidence, not deleted or labelled.
        self.assertEqual(verdict["status"], "health_unproven")
        self.assertEqual((verdict["n"], verdict["successes"], verdict["failures"],
                          verdict["censored"]), (10, 2, 0, 8))
        self.assertAlmostEqual(verdict["coverage"], 0.2)
        # Assumption-free interval on the underlying failure fraction.
        self.assertEqual(verdict["worst_lower"], 0.0)
        self.assertEqual(verdict["worst_upper"], 0.8)
        # The finite-sample bound is labelled and confined to the observed block.
        self.assertAlmostEqual(verdict["cp_upper_complete"], cp_upper(0, 2))
        self.assertAlmostEqual(verdict["mixed_upper"],
                               health_bounds(2, 0, 8)["mixed_upper"])
        self.assertIn("informative", verdict["assumptions"])
        # Two successes must never be reported as a precise zero failure rate.
        self.assertGreater(verdict["worst_upper"], 0.0)
        for row in self.health_rows().values():
            if row["kind"] == "censored":
                self.assertIsNone(row["outcome"])
                self.assertEqual(row["stop_reason"], "hedge_won")
                self.assertIsNotNone(row["stopped_at"])

    def test_unknown_tail_itself_changes_the_health_verdict(self):
        # Same service/policy, two ledgers differing only in whether the eight
        # unseen units are (a) fully observed successes or (b) censored.
        self.policy()
        self.history()
        self.assertEqual(self.send("permit", service=SERVICE, at=1000)["status"],
                         "health_unproven")
        other = self.__class__()
        other.setUp()
        try:
            other.policy()
            for i in range(10):
                other.send("health_complete", sample=f"s{i}", service=SERVICE,
                           observed=10 * i + 5, ingested=10 * i + 5,
                           outcome="success", attempt=f"a{i}", call=f"c{i}")
            self.assertEqual(other.send("permit", service=SERVICE, at=1000)["status"],
                             "permit")
        finally:
            other.ledger.db.close()

    def test_censoring_cannot_be_dropped_into_a_precise_rate(self):
        # Deleting the eight censored units would leave 0/2 failures = 0%.
        self.policy()
        self.history()
        honest = self.send("permit", service=SERVICE, at=1000)
        naively_deleted = health_bounds(2, 0, 0)  # what a "drop them" report would claim
        self.assertEqual(naively_deleted["worst_upper"], 0.0)
        self.assertNotEqual(honest["worst_upper"], naively_deleted["worst_upper"])
        # And the conservative answer is the blocking one, not a fabricated 0%.
        self.assertNotEqual(honest["status"], "permit")

    # ------------------------------------------------------- race fact timeline
    def _race_call(self, call, t0, hedge_gap=10, win="hedge", effect=None):
        self.send("start", call=call, attempt=f"{call}-p", kind="primary", at=t0)
        self.send("start", call=call, attempt=f"{call}-h", kind="hedge",
                  at=t0 + hedge_gap, hedge_after=hedge_gap)
        if win == "hedge":
            self.send("finish", attempt=f"{call}-h", finished=t0 + hedge_gap,
                      arrived=t0 + hedge_gap, outcome="success", payload="fast")
            return self.send("cancel", attempt=f"{call}-p", at=t0 + hedge_gap,
                             reason="hedge_won", effect=effect)
        self.send("finish", attempt=f"{call}-p", finished=t0 + 30,
                  arrived=t0 + 30, outcome="success", payload="slow")
        return self.send("cancel", attempt=f"{call}-h", at=t0 + 30,
                         reason="hedge_won", effect=effect)

    def test_race_records_start_stop_and_endpoint_separately_without_fake_timeout(self):
        self.send("root", call="root", service="front", starts=0, deadline=100000, retained=5)
        self.send("split", fanout="f", parent="root", at=0, children=[
            dict(call="r00", service=SERVICE, minimum=50, cap=200, weight=1, retained=0)])
        self.policy()
        cancel = self._race_call("r00", t0=10, effect="side-write")
        self.assertEqual(cancel["status"], "cancelled")
        # The primary owns one censored health unit; the hedge owns none.
        self.assertEqual(cancel["health"]["status"], "censor_recorded")
        facts = {r["fact"]: r for r in self.rows("attempt_facts")
                 if r["attempt"] == "r00-p"}
        self.assertEqual(set(facts), {"started", "stop_wait"})  # no endpoint yet
        self.assertEqual(json.loads(facts["stop_wait"]["detail"])["reason"], "hedge_won")
        hedge_facts = {r["fact"] for r in self.rows("attempt_facts")
                       if r["attempt"] == "r00-h"}
        self.assertEqual(hedge_facts, {"started", "endpoint"})
        # Nothing was ever settled with the circuit as a timeout.
        self.assertEqual(self.rows("probes"), [])
        row = self.health_rows()["r00-p"]
        self.assertEqual(row["kind"], "censored")
        self.assertIsNone(row["outcome"])
        # A certified effect on a cancelled attempt still owes compensation.
        self.assertEqual(self.rows("undo_obligations")[0]["effect"], "side-write")
        self.assertEqual(
            self.send("compensate", effect="side-write", at=99, success=True,
                      receipt="undo-1")["status"], "undo_confirmed")

    def test_hedge_duplicate_mints_no_second_health_unit(self):
        self.send("root", call="root", service="front", starts=0, deadline=100000, retained=5)
        self.send("split", fanout="f", parent="root", at=0, children=[
            dict(call="r00", service=SERVICE, minimum=50, cap=200, weight=1, retained=0)])
        self.policy()
        self._race_call("r00", t0=10)
        # One request -> one health unit regardless of the two replica attempts.
        self.assertEqual(len(self.rows("health_observations")), 1)
        verdict = self.send("permit", service=SERVICE, at=100)
        self.assertEqual(verdict["n"], 1)
        self.assertEqual(verdict["censored"], 1)

    def test_cancel_without_winner_is_rejected(self):
        self.send("root", call="root", service="front", starts=0, deadline=100000, retained=5)
        self.send("split", fanout="f", parent="root", at=0, children=[
            dict(call="r00", service=SERVICE, minimum=50, cap=200, weight=1, retained=0)])
        self.policy()
        self.send("start", call="r00", attempt="r00-p", kind="primary", at=10)
        self.assertEqual(
            self.send("cancel", attempt="r00-p", at=20, reason="hedge_won")["status"],
            "cancel_without_winner")

    # --------------------------------------------------------- late real endpoints
    def test_late_real_endpoint_supersedes_censor_and_changes_later_bounds(self):
        self.policy()
        self.history()
        before = self.send("permit", service=SERVICE, at=1000)
        self.assertEqual((before["failures"], before["censored"]), (0, 8))
        for i in range(3):
            answer = self.send(
                "health_complete", sample=f"r{i:02d}:endpoint", service=SERVICE,
                observed=1100 + i, ingested=1110 + i, outcome="error",
                attempt=f"r{i:02d}-p", call=f"r{i:02d}", supersedes=f"r{i:02d}-p")
            self.assertEqual(answer["status"], "complete_recorded")
            self.assertEqual(answer["supersedes"], f"r{i:02d}-p")
        after = self.send("permit", service=SERVICE, at=1200)
        self.assertEqual((after["n"], after["successes"], after["failures"],
                          after["censored"]), (10, 2, 3, 5))
        self.assertEqual(after["worst_upper"], 0.8)  # 3 known + 5 unknown of 10
        self.assertNotEqual(after["mixed_upper"], before["mixed_upper"])
        # Append-only: the original censored facts are retained, not overwritten.
        rows = self.health_rows()
        self.assertEqual(sum(1 for r in rows.values() if r["kind"] == "censored"), 8)
        self.assertEqual(sum(1 for r in rows.values() if r["kind"] == "complete"), 5)
        self.assertEqual(
            sum(1 for r in rows.values() if r["supersedes"] is not None), 3)

    def test_race_observed_endpoint_keeps_caller_cancelled_state_and_settles_probe(self):
        self.send("root", call="root", service="front", starts=0, deadline=100000, retained=5)
        self.send("split", fanout="f", parent="root", at=0, children=[
            dict(call="r00", service=SERVICE, minimum=50, cap=200, weight=1, retained=0)])
        self.policy(probe_ms=200)
        # Open the breaker with real failures so the attempt must hold a probe lease.
        self.send("sample", sample="e1", service=SERVICE, observed=1, ingested=1, outcome="error")
        self.send("sample", sample="e2", service=SERVICE, observed=2, ingested=2, outcome="error")
        self.assertEqual(self.send("permit", service=SERVICE, at=3)["status"], "circuit_open")
        self.send("start", call="r00", attempt="r00-p", kind="primary", at=9,
                  probe_token="probe-1")
        self.assertEqual(
            self.send("cancel", attempt="r00-p", at=20, reason="abandoned")["status"],
            "cancelled")
        # The lease is not guessed at cancel time.
        self.assertEqual(self.rows("probes")[0]["state"], "leased")
        observed = self.send("observe_endpoint", attempt="r00-p", finished=40,
                             arrived=50, outcome="error")
        self.assertEqual(observed["status"], "endpoint_recorded")
        self.assertEqual(observed["supersedes"], "r00-p")
        # The caller-visible history stays "cancelled"; only the fact row is added.
        attempt = next(r for r in self.rows("attempts") if r["attempt"] == "r00-p")
        self.assertEqual(attempt["state"], "cancelled")
        facts = {r["fact"]: r for r in self.rows("attempt_facts")
                 if r["attempt"] == "r00-p"}
        self.assertEqual(set(facts), {"started", "stop_wait", "endpoint"})
        self.assertEqual(json.loads(facts["stop_wait"]["detail"])["reason"], "abandoned")
        # The real endpoint (not a fabricated timeout) settles the probe lease.
        self.assertEqual(self.rows("probes")[0]["state"], "error")

    def test_supplementing_errors_does_not_rewrite_a_lease_taken_earlier(self):
        self.policy()
        self.history()
        lease = self.send("permit", service=SERVICE, at=1001, token="lease-before")
        self.assertEqual(lease["status"], "probe_leased")
        snapshot = dict(next(r for r in self.rows("probe_basis")
                             if r["token"] == "lease-before"))
        for i in range(3):
            self.send("health_complete", sample=f"r{i:02d}:endpoint", service=SERVICE,
                      observed=1100 + i, ingested=1110 + i, outcome="error",
                      attempt=f"r{i:02d}-p", call=f"r{i:02d}", supersedes=f"r{i:02d}-p")
        self.send("permit", service=SERVICE, at=1200)
        later = dict(next(r for r in self.rows("probe_basis")
                          if r["token"] == "lease-before"))
        self.assertEqual(later, snapshot)  # the borrowed credential is immutable history

    # --------------------------------------------------- independent probe experiment
    def _blocked_then_plan(self, size=10, max_failures=1, tokens=None):
        self.policy()
        self.history()
        self.assertEqual(self.send("permit", service=SERVICE, at=1000)["status"],
                         "health_unproven")
        tokens = tokens or [f"ind-{i}" for i in range(size)]
        plan = self.send("experiment_plan", experiment="exp-1", service=SERVICE, at=1210,
                         size=size, max_failures=max_failures, tokens=tokens)
        return plan, tokens

    def test_pre_registered_experiment_restores_traffic_with_new_observations(self):
        plan, tokens = self._blocked_then_plan()
        self.assertEqual(plan["status"], "experiment_planned")
        # Three separate artefacts: pre-allocation, execution, completion credential.
        units = self.rows("probe_experiment_units")
        self.assertEqual(len(units), 10)
        self.assertTrue(all(u["completed_at"] is None and u["outcome"] is None
                            for u in units))
        for k, token in enumerate(tokens):
            leased = self.send("permit", service=SERVICE, at=1300 + 2 * k, token=token)
            self.assertEqual(leased["status"], "experiment_probe_leased")
            self.send("probe_result", token=token, at=1301 + 2 * k, outcome="success")
        done = self.send("experiment_complete", experiment="exp-1", at=1400,
                         credential="cred-1")
        self.assertEqual(done["status"], "experiment_completed")
        self.assertTrue(done["qualified"])
        self.assertAlmostEqual(done["upper_p"], cp_upper(0, 10))  # 0.2589, not a fake 0
        experiment = next(r for r in self.rows("probe_experiments")
                          if r["experiment"] == "exp-1")
        self.assertEqual(experiment["credential"], "cred-1")
        verdict = self.send("permit", service=SERVICE, at=1410)
        self.assertEqual(verdict["status"], "permit")
        self.assertEqual(verdict["restored"], "exp-1")
        # The original eight records are untouched: independent evidence is additive.
        original = [r for r in self.rows("health_observations")
                    if r["kind"] == "censored"]
        self.assertEqual(len(original), 8)

    def test_original_records_cannot_be_relabelled_into_independent_probes(self):
        plan, tokens = self._blocked_then_plan()
        self.assertEqual(plan["status"], "experiment_planned")
        # A traffic/health identifier reused as a probe token is a fresh-token violation.
        with self.assertRaises(Invalid):
            self.send("permit", service=SERVICE, at=1250, token="r00-p")
        # Borrowing an already-minted probe token into a new plan is rejected.
        self.assertEqual(
            self.send("experiment_plan", experiment="exp-2", service=SERVICE, at=1260,
                      size=1, max_failures=0, tokens=[tokens[0]])["status"],
            "experiment_token_borrowed")
        # A completed experiment cannot be re-closed with a different credential.
        self.send("permit", service=SERVICE, at=1300, token=tokens[0])
        self.send("probe_result", token=tokens[0], at=1301, outcome="success")
        for k in range(1, 10):
            self.send("permit", service=SERVICE, at=1302 + 2 * k, token=tokens[k])
            self.send("probe_result", token=tokens[k], at=1303 + 2 * k, outcome="success")
        self.send("experiment_complete", experiment="exp-1", at=1400, credential="cred-1")
        self.assertEqual(
            self.send("experiment_complete", experiment="exp-1", at=1401,
                      credential="other")["status"], "experiment_already_completed")

    def test_failed_experiment_does_not_restore_traffic(self):
        plan, tokens = self._blocked_then_plan(size=10, max_failures=0)
        self.assertEqual(plan["status"], "experiment_planned")
        for k, token in enumerate(tokens):
            self.send("permit", service=SERVICE, at=1300 + 2 * k, token=token)
            self.send("probe_result", token=token, at=1301 + 2 * k,
                      outcome="error" if k == 0 else "success")
        done = self.send("experiment_complete", experiment="exp-1", at=1400,
                         credential="cred-bad")
        self.assertFalse(done["qualified"])
        self.assertEqual(self.send("permit", service=SERVICE, at=1410)["status"],
                         "health_unproven")

    def test_experiment_cannot_complete_before_units_settle(self):
        _, tokens = self._blocked_then_plan(size=3)
        self.send("permit", service=SERVICE, at=1300, token=tokens[0])
        self.send("probe_result", token=tokens[0], at=1301, outcome="success")
        answer = self.send("experiment_complete", experiment="exp-1", at=1302,
                           credential="cred-x")
        self.assertEqual(answer["status"], "experiment_unit_unsettled")

    # -------------------------------------------------------- caps, legacy, replay
    def test_synthetic_cap_is_twenty_units_per_revision(self):
        self.policy()
        for i in range(20):
            self.send("health_censor", sample=f"u{i}", service=SERVICE, observed=10 + i,
                      ingested=10 + i, attempt=f"u{i}", call=f"c{i}",
                      stop_reason="abandoned", stopped_at=10 + i)
        with self.assertRaises(Invalid):
            self.send("health_censor", sample="u20", service=SERVICE, observed=99,
                      ingested=99, attempt="u20", call="c20",
                      stop_reason="abandoned", stopped_at=99)

    def test_legacy_full_outcome_samples_remain_compatible(self):
        self.policy()
        # Old style direct samples with a real endpoint still count as complete.
        self.send("sample", sample="legacy-ok", service=SERVICE, observed=5,
                  ingested=5, outcome="success")
        self.send("sample", sample="legacy-bad", service=SERVICE, observed=6,
                  ingested=6, outcome="error")
        self.history()
        verdict = self.send("permit", service=SERVICE, at=1000)
        self.assertEqual(verdict["legacy_samples"], 2)
        self.assertEqual(verdict["successes"], 3)   # 2 historical + 1 legacy
        self.assertEqual(verdict["failures"], 1)
        self.assertEqual(verdict["censored"], 8)

    def test_replay_and_audit_preserve_censored_health_decisions(self):
        self.policy()
        self.history()
        self.send("permit", service=SERVICE, at=1001, token="lease-before")
        for i in range(3):
            self.send("health_complete", sample=f"r{i:02d}:endpoint", service=SERVICE,
                      observed=1100 + i, ingested=1110 + i, outcome="error",
                      attempt=f"r{i:02d}-p", call=f"r{i:02d}", supersedes=f"r{i:02d}-p")
        plan, tokens = self._experiment_after_history()
        for k, token in enumerate(tokens):
            self.send("permit", service=SERVICE, at=2300 + 2 * k, token=token)
            self.send("probe_result", token=token, at=2301 + 2 * k, outcome="success")
        self.send("experiment_complete", experiment="exp-9", at=2400,
                  credential="cred-9")
        self.send("permit", service=SERVICE, at=2410)
        audit = self.ledger.audit()
        self.assertTrue(audit["verified"])
        self.compare_fresh_replay()

    def _experiment_after_history(self):
        tokens = [f"fresh-{i}" for i in range(10)]
        plan = self.send("experiment_plan", experiment="exp-9", service=SERVICE, at=2210,
                         size=10, max_failures=1, tokens=tokens)
        return plan, tokens
