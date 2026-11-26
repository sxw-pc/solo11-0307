import json

from rpcbudget import open_ledger
from support import Scenario


def command(key, op, **data):
    return json.dumps({'id':key,'op':op,'data':data}).encode()


def child(key):
    return dict(call=key,service='svc',minimum=10,cap=25,weight=1,retained=0)


class Commitments(Scenario):
    def test_same_reply_trace_commits_different_effects_under_two_caller_contracts(self):
        ready = [command('root','root',call='r',service='front',starts=0,deadline=60,retained=5),
                 command('branches','split',fanout='fan',parent='r',at=0,children=[child('core'),child('detail')]),
                 command('policy','policy',service='svc',revision=1,effective=0,bucket=10,lookback=1,
                         minimum=2,failure_pct=50,cooldown=5,probe_ms=3)]
        observations = [command('core-start','start',call='core',attempt='core',kind='primary',at=2),
                        command('detail-start','start',call='detail',attempt='detail',kind='primary',at=2),
                        command('core-reply','finish',attempt='core',finished=5,arrived=6,outcome='success',
                                payload='summary'),
                        command('first-seal','seal',root='r',at=10),
                        command('detail-reply','finish',attempt='detail',finished=11,arrived=12,outcome='success',
                                payload='itemized',effect='detail-write'),
                        command('second-seal','seal',root='r',at=13)]
        def play(path, required_detail):
            with open_ledger(path) as ledger:
                for raw in ready:
                    ledger.apply(raw)
                required = ['core','detail'] if required_detail else ['core']
                ledger.apply(command('contract','declare',root='r',at=1,mandatory=required,optional=[],quorum=0))
                return [ledger.apply(raw) for raw in observations]
        early = play(self.path,False)
        complete = play(self.root/'full.sqlite',True)
        self.assertEqual([item['status'] for item in early[-3:]],
                         ['settlement_pending','fenced_success','settlement_pending'])
        self.assertEqual([item['status'] for item in complete[-3:]],
                         ['awaiting_outcome','winner_selected','outcome_committed'])
        self.assertEqual(early[-1]['effects'],['detail-write'])
        self.send('compensate',effect='detail-write',at=14,success=True,receipt='undo-detail')
        settled = self.send('seal',root='r',at=15)
        self.assertEqual(set(settled['evidence']['accepted']),{'core'})
        self.assertEqual(set(complete[-1]['evidence']['accepted']),{'core','detail'})

    def test_race_normal_and_commit_normal_fixtures(self):
        self.fixture('race-basis')
        self.assertEqual(self.fixture('race-normal','race')[-1]['status'],'winner_selected')
        with open_ledger(self.root/'commit.sqlite') as ledger:
            from rpcbudget.store import records
            from support import ROOT
            for name in ('commit-basis','commit-normal'):
                result = [ledger.apply(raw) for _,raw in records(ROOT/'fixtures'/f'{name}.jsonl')]
            self.assertEqual(result[-1]['status'],'outcome_committed')
