from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
import sqlite3
from threading import Barrier

from rpcbudget import open_ledger
from rpcbudget.domain import Invalid
from rpcbudget.plan import split_capacity
from support import Scenario


def child(call, minimum=5, cap=20, service='svc', retained=0, weight=1):
    return dict(call=call,service=service,minimum=minimum,cap=cap,retained=retained,weight=weight)


class RPC(Scenario):
    def root_call(self, deadline=100):
        return self.send('root',call='checkout',service='front',starts=0,deadline=deadline,retained=5)

    def allocate(self, *children, at=0, parent='checkout', name='fan'):
        return self.send('split',fanout=name,parent=parent,at=at,children=list(children))

    def policy(self, revision=1, effective=0, service='svc'):
        return self.send('policy',service=service,revision=revision,effective=effective,bucket=10,
                         lookback=2,minimum=2,failure_pct=50,cooldown=5,probe_ms=4)

    def samples(self):
        for sample,observed in [('bad',1),('worse',2)]:
            self.send('sample',sample=sample,service='svc',observed=observed,ingested=observed,outcome='error')

    def work(self, call, at, attempt=None, kind='primary', **kw):
        return self.send('start',call=call,attempt=attempt or call,kind=kind,at=at,**kw)

    def success(self, attempt, at, effect=None, finished=None):
        return self.send('finish',attempt=attempt,finished=at if finished is None else finished,
                         arrived=at,outcome='success',payload='quote',effect=effect)

    def declare(self, mandatory, optional=(), quorum=0):
        return self.send('declare',root='checkout',at=2,mandatory=list(mandatory),optional=list(optional),quorum=quorum)

    def seal(self, at):
        return self.send('seal',root='checkout',at=at)

    def undo(self, effect, at, success):
        return self.send('compensate',effect=effect,at=at,success=success,receipt=f'ticket-{at}')

    def test_weighted_integer_caps_are_deterministic_and_conservative(self):
        for width,cap_a,cap_b in product(range(3,27),range(2,9),range(2,9)):
            children = [child('a',2,cap_a,weight=3),child('b',2,cap_b)]
            grants = split_capacity(width,children)
            self.assertEqual(grants,split_capacity(width,list(reversed(children))))
            if width < 4:
                self.assertIsNone(grants)
                continue
            self.assertEqual(sum(grants.values()),min(width,cap_a+cap_b))
            self.assertLessEqual(grants['a'],cap_a)
            self.assertLessEqual(grants['b'],cap_b)
            self.assertGreaterEqual(min(grants.values()),2)

    def test_saturation_is_redistributed_before_rounding_uncapped_children(self):
        rights = [child('saturated',1,2,weight=1000),child('main',1,200,weight=10),
                  child('small',1,200,weight=1)]
        self.assertEqual(split_capacity(103,rights),{'saturated':2,'main':91,'small':10})

    def test_nested_deadlines_and_release_reclaim_only_unused_time(self):
        normal = self.fixture('plan-normal','plan')
        self.assertEqual(normal[1]['allocations'],[
            {'call':'analytics','millis':30,'deadline':35},{'call':'billing','millis':55,'deadline':60}])
        self.assertEqual(normal[2]['allocations'],[
            {'call':'receipt','millis':19,'deadline':29},{'call':'tax','millis':26,'deadline':36}])
        self.assertEqual(normal[-1]['reclaimed_ms'],18)
        later = self.allocate(child('retry',5,20),at=12,parent='billing',name='reuse')
        self.assertEqual(later['allocations'][0]['millis'],20)
        self.assertEqual(later['unallocated_ms'],3)
        self.assertEqual(next(r for r in self.rows('fanouts') if r['fanout']=='reuse')['available_ms'],23)
        self.assertEqual(self.send('release',call='billing',at=16)['status'],'work_still_live')

    def test_wall_slack_limits_regrant_even_with_accounting_balance(self):
        self.root_call(40)
        self.allocate(child('fast',cap=10),at=1)
        self.send('release',call='fast',at=2)
        final = self.allocate(child('last',2,20),at=33,name='wall')
        self.assertEqual(final['allocations'],[{'call':'last','millis':2,'deadline':35}])
        self.assertEqual(self.allocate(child('too-late',1,5),at=35,name='late')['status'],'minima_unfunded')

    def test_infeasible_fanout_leaves_no_partial_children(self):
        self.assertEqual(self.fixture('plan-failure','plan')[-1]['status'],'minima_unfunded')
        self.assertEqual([r['call'] for r in self.rows('envelopes')],['checkout'])
        self.assertEqual(self.rows('fanouts'),[])
        self.assertEqual(self.allocate(child('viable'),at=7)['status'],'fanout_allocated')

    def test_split_cannot_backdate_after_reclamation(self):
        self.root_call()
        self.allocate(child('first'))
        self.send('release',call='first',at=9)
        self.assertEqual(self.allocate(child('next'),at=8,name='next')['status'],'stale_split')
        self.assertEqual(self.allocate(child('next'),at=9,name='next')['status'],'fanout_allocated')

    def test_circuit_normal_fixture(self):
        self.assertEqual(self.fixture('circuit-normal','circuit')[-1]['status'],'permit')
        self.assertEqual(self.rows('circuit_states')[0]['state'],'closed')

    def test_circuit_open_probe_expiry_and_replacement(self):
        outcomes = self.fixture('circuit-failure','circuit')
        self.assertEqual([x['status'] for x in outcomes[-3:]],['circuit_open','probe_leased','probe_fenced'])
        self.assertEqual(self.send('permit',service='tax_svc',at=19,token='next')['status'],'probe_leased')
        self.assertEqual(self.send('permit',service='tax_svc',at=20,token='busy')['status'],'probe_busy')
        self.assertEqual(self.send('probe_result',token='next',at=21,outcome='error')['status'],'circuit_reopened')
        self.assertEqual(self.send('permit',service='tax_svc',at=25)['status'],'circuit_open')
        self.assertEqual(self.send('permit',service='tax_svc',at=26)['status'],'probe_required')

    def test_late_circuit_samples_do_not_change_old_receipt(self):
        self.policy()
        self.samples()
        self.assertEqual(self.send('permit',service='svc',at=20)['samples'],0)
        late = self.send('sample',sample='late',service='svc',observed=2,ingested=20,outcome='error')
        self.assertEqual(late['status'],'sample_expired')
        self.assertEqual(self.send('permit',service='svc',at=21)['status'],'permit')
        self.assertEqual(self.send('permit',service='svc',at=19)['status'],'circuit_stale')

    def test_version_replaces_evidence_and_fences_prior_probe(self):
        self.policy()
        self.policy(2,10)
        self.samples()
        self.assertEqual(self.send('permit',service='svc',at=3)['status'],'circuit_open')
        self.assertEqual(self.send('permit',service='svc',at=8,token='old')['status'],'probe_leased')
        self.assertEqual(self.send('probe_result',token='old',at=10,outcome='success')['status'],'probe_fenced')
        self.assertEqual(self.send('permit',service='svc',at=10)['revision'],2)
        self.assertEqual(self.send('permit',service='svc',at=10)['samples'],0)
        self.assertEqual(self.policy(3,10)['status'],'policy_order_conflict')

    def test_hedge_due_and_late_reply_after_deadline(self):
        self.root_call()
        self.allocate(child('a',cap=11))
        self.policy()
        self.work('a',1)
        self.assertEqual(self.work('a',3,'hedge','hedge',hedge_after=3)['status'],'hedge_not_due')
        self.assertEqual(self.work('a',4,'hedge','hedge',hedge_after=3)['status'],'attempt_started')
        self.assertEqual(self.success('a',11,'late-write',finished=10)['status'],'late_success')
        self.assertEqual(self.success('hedge',12)['status'],'late_success')
        self.assertEqual(self.rows('winners'),[])
        self.assertEqual(self.rows('undo_obligations')[0]['state'],'pending')

    def test_path_nested_budget_and_circuit_probe_change_winner(self):
        self.root_call()
        self.allocate(child('middle',10,28,retained=4),at=1)
        self.allocate(child('leaf',8,20),at=2,parent='middle',name='inner')
        self.policy()
        self.samples()
        self.assertEqual(self.work('leaf',3,'blocked')['circuit']['status'],'circuit_open')
        self.reopen()
        self.assertEqual(self.work('leaf',8,probe_token='try')['deadline'],22)
        self.assertEqual(self.success('leaf',10)['probe_result'],'circuit_closed')
        self.assertEqual(self.rows('winners')[0]['attempt'],'leaf')
        self.assertEqual(self.send('permit',service='svc',at=11)['status'],'permit')
        self.compare_fresh_replay()

    def test_path_hedge_effect_compensation_blocks_commit_until_retry(self):
        self.root_call()
        self.allocate(child('a'))
        self.policy()
        self.declare(['a'])
        self.work('a',3)
        self.work('a',6,'hedge','hedge',hedge_after=3)
        self.assertEqual(self.success('hedge',7,'keep')['status'],'winner_selected')
        self.assertEqual(self.success('a',8,'undo',finished=5)['status'],'loser')
        self.assertEqual(self.seal(9)['effects'],['undo'])
        self.assertEqual(self.undo('undo',10,False)['status'],'undo_retryable')
        self.reopen()
        self.assertEqual(self.seal(11)['status'],'settlement_pending')
        self.assertEqual(self.undo('undo',12,True)['status'],'undo_confirmed')
        self.assertEqual(self.seal(13)['evidence']['accepted']['a']['attempt'],'hedge')
        self.assertEqual(self.seal(14)['status'],'already_committed')
        self.compare_fresh_replay()

    def test_path_rejected_commit_undoes_nested_winner_and_fences_new_work(self):
        self.root_call(35)
        self.allocate(child('middle',15,25,retained=3),child('missing',5,5))
        self.allocate(child('leaf',5,12),parent='middle',name='inner')
        self.policy()
        self.declare(['missing','leaf'])
        self.work('leaf',3)
        self.success('leaf',4,'leaf-write')
        self.assertEqual(self.seal(34)['status'],'awaiting_outcome')
        self.assertEqual(self.seal(35)['effects'],['leaf-write'])
        self.reopen()
        self.assertEqual(self.allocate(child('surprise'),at=36,parent='middle',name='after')['status'],'parent_decided')
        self.undo('leaf-write',36,True)
        self.assertEqual(self.seal(37)['status'],'deadline_rejected')
        self.assertEqual(self.rows('commitments')[0]['verdict'],'deadline_rejected')
        self.compare_fresh_replay()

    def test_frozen_success_does_not_promote_pending_optional_effect(self):
        self.root_call()
        self.allocate(child('required'),child('optional'))
        self.policy()
        self.declare(['required'],['optional'])
        self.work('required',3)
        self.work('optional',3)
        self.success('required',4)
        self.assertEqual(self.seal(5)['attempts'],['optional'])
        self.assertEqual(self.success('optional',6,'unused')['status'],'fenced_success')
        self.assertEqual(self.seal(7)['effects'],['unused'])
        self.undo('unused',8,True)
        self.assertEqual(list(self.seal(9)['evidence']['accepted']),['required'])

    def test_demo_replay_preserves_original_output_and_state(self):
        outcomes = self.fixture('demo')
        self.assertEqual(outcomes[-1]['status'],'outcome_committed')
        self.assertEqual(self.compare_fresh_replay(),outcomes)
        self.assertTrue(self.ledger.audit()['verified'])

    def test_journal_write_failure_rolls_back_winner_and_attempt(self):
        self.root_call()
        self.allocate(child('a'))
        self.policy()
        self.work('a',1)
        self.interrupt('journal')
        with self.assertRaises(sqlite3.IntegrityError):
            self.success('a',2,'effect')
        self.assertEqual(self.rows('winners'),[])
        self.assertEqual(self.rows('attempts')[0]['state'],'running')
        self.reopen()
        self.assertEqual(self.success('a',2,'effect')['status'],'winner_selected')
        self.compare_fresh_replay()

    def test_concurrent_finish_claims_exactly_one_winner(self):
        self.root_call()
        self.allocate(child('a'))
        self.policy()
        self.work('a',1)
        self.work('a',2,'hedge','hedge',hedge_after=1)
        barrier = Barrier(2)
        def race(attempt):
            with open_ledger(self.path) as ledger:
                barrier.wait(timeout=10)
                raw = json.dumps({'id':attempt,'op':'finish','data':dict(attempt=attempt,finished=3,
                    arrived=3,outcome='success',payload=attempt,effect=f'write-{attempt}')}).encode()
                return ledger.apply(raw)['status']
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(race,['a','hedge']))
        self.assertCountEqual(statuses,['winner_selected','loser'])
        self.assertEqual(len(self.rows('winners')),1)
        self.assertEqual(len(self.rows('undo_obligations')),1)
        self.compare_fresh_replay()

    def test_exact_bytes_and_business_denials_replay(self):
        data = b'{ "id": "decision", "op": "permit", "data": {"service":"offline", "at":4}}'
        first = self.ledger.apply(data)
        self.assertEqual(first['status'],'circuit_unconfigured')
        self.assertEqual(self.ledger.apply(data),first)
        with self.assertRaises(Invalid):
            self.ledger.apply(data.replace(b'  ',b' ').replace(b'{ ',b'{'))
        self.assertEqual(self.compare_fresh_replay(),[first])
        self.ledger.db.execute("UPDATE journal SET raw=?", (data+b' ',))
        self.assertEqual(self.ledger.audit()['reason'],'raw_digest')

    def test_race_and_commit_fixtures_have_independent_entry_inputs(self):
        self.fixture('plan-normal','plan')
        # Receipt was released by that fixture, so the same attempted work is fenced.
        self.assertEqual(self.fixture('race-normal','race')[0]['status'],'deadline_fenced')
        self.assertEqual(self.fixture('commit-failure','commit')[-1]['status'],'deadline_rejected')

    def test_commit_contract_rejects_unrelated_call(self):
        self.root_call()
        self.allocate(child('a'))
        self.assertEqual(self.declare(['stranger'])['status'],'contract_outside_lineage')
        self.assertEqual(self.declare(['a'])['status'],'contract_declared')

    def test_expired_probe_success_cannot_choose_a_winner(self):
        self.root_call()
        self.allocate(child('a',cap=25))
        self.policy()
        self.samples()
        self.work('a',3,'blocked')
        self.work('a',8,probe_token='trial')
        result = self.success('a',12,'external-write')
        self.assertEqual(result['status'],'fenced_success')
        self.assertEqual(result['probe_result'],'probe_fenced')
        self.assertEqual(self.rows('winners'),[])
