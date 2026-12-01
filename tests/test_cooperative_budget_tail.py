"""Cooperative budget-tail shortening: consent-led return of an unconsumed future tail.

Scene: one parent budget (100, 10 retained) has already granted A 60 and B 30, so at
time 10 nothing more can be split. C needs 40 before time 15. A can finish before 20 and
negotiates shortening its 60 tail to 20 while work is still in flight. The books only
move when every affected envelope explicitly accepts; predictions, caller timeouts and
bare deadline edits are never proof of return.
"""
from rpcbudget import open_ledger
from rpcbudget.plan import parent_balance, returned_tail
from support import Scenario


def child(call, minimum, cap, retained=0):
    return dict(call=call, service='svc', minimum=minimum, cap=cap,
                weight=1, retained=retained)


class CooperativeBudgetTail(Scenario):
    def household(self):
        """Parent 100 (retain 10), A granted 60 until 60, B granted 30 until 30."""
        self.assertEqual(
            self.send('root', call='parent', service='front', starts=0,
                      deadline=100, retained=10)['status'], 'root_open')
        split = self.send('split', fanout='first', parent='parent', at=0,
                          children=[child('a', 60, 60), child('b', 30, 30)])
        self.assertEqual(split['status'], 'fanout_allocated')
        grants = {item['call']: item for item in split['allocations']}
        self.assertEqual(grants['a']['deadline'], 60)
        self.assertEqual(grants['b']['deadline'], 30)
        # Generous closed-circuit policy so admission itself never blocks the scene.
        self.send('policy', service='svc', revision=1, effective=0, bucket=10,
                  lookback=1, minimum=10, failure_pct=99, cooldown=5, probe_ms=4)

    def balance(self, at):
        return parent_balance(self.ledger.db, 'parent', at)

    def tail_back(self):
        return returned_tail(self.ledger.db, 'parent')

    def term(self, attempt):
        row = self.ledger.db.execute(
            'SELECT deadline FROM attempt_terms WHERE attempt=?', (attempt,)).fetchone()
        return row['deadline'] if row else None

    def shortening(self, call):
        return self.ledger.db.execute(
            'SELECT * FROM shortenings WHERE call=?', (call,)).fetchone()

    def work(self, call, attempt, at):
        return self.send('start', call=call, attempt=attempt, kind='primary', at=at)

    def test_accepted_shortening_returns_only_future_tail_then_funds_c_before_window(self):
        self.household()
        self.assertEqual(self.work('a', 'a-run', 5)['status'], 'attempt_started')
        # At time 10 the parent is fully booked: C's 40 cannot be granted yet.
        self.assertEqual(self.balance(10), 0)
        refused = self.send('split', fanout='for-c', parent='parent', at=10,
                            children=[child('c', 40, 40)])
        self.assertEqual(refused['status'], 'minima_unfunded')
        self.assertEqual(refused['available_ms'], 0)

        # A negotiates 60 -> 20 while its attempt is still running.
        talk = self.send('negotiate', negotiation='trim-a', call='a', at=10, new_deadline=20)
        self.assertEqual(talk['status'], 'shortening_proposed')
        self.assertEqual(talk['required_parties'], [{'kind': 'envelope', 'party': 'a'}])
        self.assertEqual(talk['offered_attempts'], ['a-run'])
        # A proposal is not a return: the books do not move on negotiation alone.
        self.assertEqual(self.tail_back(), 0)
        self.assertIsNone(self.shortening('a'))

        # The running attempt accepts the rebind, then the envelope gives the real
        # consent that releases the tail.
        self.assertEqual(self.send('accept_shortening', negotiation='trim-a',
                                   party_kind='attempt', party='a-run', at=10)['status'],
                         'acceptance_recorded')
        accepted = self.send('accept_shortening', negotiation='trim-a',
                             party_kind='envelope', party='a', at=10)
        self.assertEqual(accepted['status'], 'shortening_accepted')
        self.assertEqual(accepted['reclaimed_ms'], 40)
        self.assertEqual(accepted['new_deadline'], 20)
        self.assertEqual(accepted['rebound_attempts'], ['a-run'])

        # Ledger evidence and receipt must tell the same story.
        self.assertEqual(self.tail_back(), accepted['reclaimed_ms'])
        self.assertEqual(self.balance(10), accepted['parent_balance_ms'])
        self.assertEqual(self.balance(10), 40)
        cut = self.shortening('a')
        self.assertEqual((cut['old_deadline'], cut['new_deadline'], cut['accepted_at']),
                         (60, 20, 10))
        self.assertEqual(self.term('a-run'), 20)
        # B never consented and keeps its whole tail on the parent's books.
        self.assertIsNone(self.shortening('b'))

        # The returned 40 reaches C before the time-15 window.
        grant_c = self.send('split', fanout='for-c', parent='parent', at=11,
                            children=[child('c', 40, 40)])
        self.assertEqual(grant_c['allocations'], [{'call': 'c', 'millis': 40,
                                                   'deadline': 51}])
        self.assertEqual(self.balance(11), 0)

        # The attempt that accepted the 20 term is late at 25 and cannot be a winner.
        late = self.send('finish', attempt='a-run', finished=24, arrived=25,
                         outcome='success', payload='done', effect='a-write')
        self.assertEqual(late['status'], 'late_success')
        self.assertEqual(late['accepted_deadline'], 20)
        self.assertEqual(late['effective_deadline'], 20)
        self.assertEqual(self.rows('winners'), [])
        # Its side effect still has to be cleaned up; it is never booked as C-budget work.
        self.assertEqual(self.rows('undo_obligations')[0]['effect'], 'a-write')
        undo = self.send('compensate', effect='a-write', at=26, success=True,
                         receipt='undo-a')
        self.assertEqual(undo['status'], 'undo_confirmed')
        self.compare_fresh_replay()

    def test_without_envelope_acceptance_nothing_is_lent_and_old_commitment_holds(self):
        self.household()
        self.assertEqual(self.work('a', 'a-run', 5)['status'], 'attempt_started')
        talk = self.send('negotiate', negotiation='trim-a', call='a', at=10, new_deadline=20)
        self.assertEqual(talk['status'], 'shortening_proposed')
        # Even the attempt accepting cannot substitute for the envelope's consent.
        self.send('accept_shortening', negotiation='trim-a',
                  party_kind='attempt', party='a-run', at=10)
        self.assertEqual(self.tail_back(), 0)
        self.assertEqual(self.balance(11), 0)
        self.assertEqual(self.send('split', fanout='for-c', parent='parent', at=11,
                                   children=[child('c', 40, 40)])['status'],
                         'minima_unfunded')

        # No acceptance proof, no loan: A still settles against the original 60 term.
        on_time = self.send('finish', attempt='a-run', finished=24, arrived=25,
                            outcome='success', payload='done')
        self.assertEqual(on_time['status'], 'winner_selected')
        self.assertEqual(on_time['accepted_deadline'], 60)
        self.assertEqual(on_time['effective_deadline'], 60)

        # Consent arriving after the proposed window cannot reclaim a consumed tail.
        late_accept = self.send('accept_shortening', negotiation='trim-a',
                                party_kind='envelope', party='a', at=26)
        self.assertEqual(late_accept['status'], 'tail_not_future')
        self.assertIsNone(self.shortening('a'))
        self.assertEqual(self.tail_back(), 0)
        self.assertEqual(self.balance(26), 0)
        negotiation = self.ledger.db.execute(
            "SELECT state FROM shortening_negotiations WHERE negotiation='trim-a'").fetchone()
        self.assertEqual(negotiation['state'], 'pending')
        self.compare_fresh_replay()

    def test_consumed_window_stays_booked_and_only_unconsumed_tail_returns(self):
        self.household()
        self.work('a', 'a-run', 5)
        # A deadline cannot be shortened into the past or onto the current clock.
        self.assertEqual(self.send('negotiate', negotiation='past', call='a', at=10,
                                   new_deadline=10)['status'], 'tail_not_future')
        self.assertEqual(self.send('negotiate', negotiation='older', call='a', at=10,
                                   new_deadline=60)['status'], 'tail_not_future')
        talk = self.send('negotiate', negotiation='trim-a', call='a', at=10, new_deadline=20)
        self.assertEqual(talk['status'], 'shortening_proposed')
        self.send('accept_shortening', negotiation='trim-a',
                  party_kind='envelope', party='a', at=10)
        # 60 -> 20 gives exactly the 40 future milliseconds back; the 10 already
        # consumed remain charged to A.
        self.assertEqual(self.tail_back(), 40)
        self.assertEqual(self.shortening('a')['old_deadline'] - self.shortening('a')['new_deadline'], 40)

        # Once the shortened envelope is fully settled, release has nothing left to reclaim.
        self.send('finish', attempt='a-run', finished=12, arrived=12,
                  outcome='error')
        release = self.send('release', call='a', at=22)
        self.assertEqual(release['status'], 'released')
        self.assertEqual(release['reclaimed_ms'], 0)
        # The 40 already booked by the shortening is not double-counted by release.
        self.assertEqual(self.tail_back(), 40)
        # B's untouched 30 tail still occupies the parent account.
        self.assertEqual(self.balance(22), 40)
        self.compare_fresh_replay()

    def test_descendant_commitment_must_accept_and_attempt_terms_coexist(self):
        self.household()
        # A fans out a single descendant D (30 granted, deadline 32).
        inner = self.send('split', fanout='inner', parent='a', at=2,
                          children=[child('d', 30, 30)])
        self.assertEqual(inner['allocations'][0]['deadline'], 32)
        self.assertEqual(self.work('a', 'a-run', 5)['status'], 'attempt_started')
        self.assertEqual(self.work('d', 'd-run', 6)['status'], 'attempt_started')

        talk = self.send('negotiate', negotiation='trim-a', call='a', at=10, new_deadline=20)
        # Both still-committed envelopes are mandatory; both in-flight attempts are offered.
        self.assertEqual(talk['required_parties'],
                         [{'kind': 'envelope', 'party': 'a'},
                          {'kind': 'envelope', 'party': 'd'}])
        self.assertEqual(talk['offered_attempts'], ['a-run', 'd-run'])

        # A alone is not enough: the return stays blocked while D is outstanding.
        first = self.send('accept_shortening', negotiation='trim-a',
                          party_kind='envelope', party='a', at=10)
        self.assertEqual(first['status'], 'acceptance_recorded')
        self.assertEqual(first['outstanding'], [{'kind': 'envelope', 'party': 'd'}])
        self.assertEqual(self.tail_back(), 0)
        self.assertEqual(self.send('split', fanout='for-c', parent='parent', at=10,
                                   children=[child('c', 40, 40)])['status'],
                         'minima_unfunded')

        # A's attempt accepts the new term; D's attempt stays silent and keeps its old one.
        self.send('accept_shortening', negotiation='trim-a',
                  party_kind='attempt', party='a-run', at=10)
        self.assertEqual(self.term('a-run'), 60)  # rebind happens only at finalization
        self.assertEqual(self.term('d-run'), 32)
        done = self.send('accept_shortening', negotiation='trim-a',
                         party_kind='envelope', party='d', at=10)
        self.assertEqual(done['status'], 'shortening_accepted')
        # A returns 40 to the root; D's own 12 milliseconds are internal to A.
        self.assertEqual(done['reclaimed_ms'], 52)
        self.assertEqual(done['parent_balance_ms'], 40)
        self.assertEqual(self.tail_back(), 40)
        self.assertEqual(self.term('a-run'), 20)
        self.assertEqual(self.term('d-run'), 32)  # un-accepted in-flight term preserved

        # C is funded inside its window.
        self.assertEqual(self.send('split', fanout='for-c', parent='parent', at=11,
                                   children=[child('c', 40, 40)])['status'],
                         'fanout_allocated')

        # D's old-term reply at 25 is fenced by the envelope's effective 20: the old
        # receipt cannot revive the returned tail, and its effect must be compensated.
        late = self.send('finish', attempt='d-run', finished=24, arrived=25,
                         outcome='success', payload='d-done', effect='d-write')
        self.assertEqual(late['status'], 'late_success')
        self.assertEqual(late['accepted_deadline'], 32)
        self.assertEqual(late['effective_deadline'], 20)
        self.assertEqual(self.rows('winners'), [])
        self.assertEqual(self.send('compensate', effect='d-write', at=26, success=True,
                                   receipt='undo-d')['status'], 'undo_confirmed')
        # A's own attempt, which accepted the 20 term, wins inside it.
        win = self.send('finish', attempt='a-run', finished=14, arrived=15,
                        outcome='success', payload='a-done')
        self.assertEqual(win['status'], 'winner_selected')
        self.assertEqual(win['accepted_deadline'], 20)
        self.compare_fresh_replay()

    def test_new_attempts_take_the_new_term_and_old_receipt_cannot_win(self):
        self.household()
        self.assertEqual(self.work('a', 'a-old', 5)['status'], 'attempt_started')
        talk = self.send('negotiate', negotiation='trim-a', call='a', at=10, new_deadline=20)
        # Only the envelope accepts; the in-flight attempt never consents.
        accepted = self.send('accept_shortening', negotiation='trim-a',
                             party_kind='envelope', party='a', at=10)
        self.assertEqual(accepted['status'], 'shortening_accepted')
        self.assertEqual(accepted['rebound_attempts'], [])
        self.assertEqual(self.term('a-old'), 60)  # original commitment preserved
        self.assertEqual(self.tail_back(), 40)
        self.assertEqual(self.send('split', fanout='for-c', parent='parent', at=11,
                                   children=[child('c', 40, 40)])['status'],
                         'fanout_allocated')

        # A new (hedge) attempt is admitted under the shortened term only.
        hedge = self.send('start', call='a', attempt='a-hedge', kind='hedge', at=12,
                          hedge_after=1)
        self.assertEqual(hedge['status'], 'attempt_started')
        self.assertEqual(hedge['deadline'], 20)
        self.assertEqual(self.term('a-hedge'), 20)
        # Starting beyond the effective deadline is fenced even though the old term said 60.
        self.assertEqual(self.send('start', call='b', attempt='b-late', kind='primary',
                                   at=31)['status'], 'deadline_fenced')

        win = self.send('finish', attempt='a-hedge', finished=17, arrived=18,
                        outcome='success', payload='fast')
        self.assertEqual(win['status'], 'winner_selected')
        # The silent old attempt keeps its 60 term on record but cannot use the
        # returned tail: its success is a loser carrying a cleanup obligation.
        stale = self.send('finish', attempt='a-old', finished=24, arrived=25,
                          outcome='success', payload='slow', effect='old-write')
        self.assertEqual(stale['status'], 'loser')
        self.assertEqual(stale['accepted_deadline'], 60)
        self.assertEqual(stale['effective_deadline'], 20)
        self.assertEqual(len(self.rows('winners')), 1)
        self.assertEqual(self.rows('winners')[0]['attempt'], 'a-hedge')
        self.assertEqual(self.rows('undo_obligations')[0]['effect'], 'old-write')
        self.assertEqual(self.send('compensate', effect='old-write', at=26, success=True,
                                   receipt='undo-old')['status'], 'undo_confirmed')
        self.compare_fresh_replay()
