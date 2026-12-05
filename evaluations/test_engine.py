import json
from copy import deepcopy
import socket
import unittest
from unittest.mock import patch
from engine import ROOT, LIMITS, grade, run, suite


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.cases = json.loads((ROOT/'evaluations/fixtures.json').read_text(encoding='utf-8'))['cases']

    def test_offline_and_reproducible(self):
        with patch.object(socket, 'socket', side_effect=AssertionError('Network forbidden')):
            a, b = suite(), suite()
        for result in (a,b):
            for pair in result['pairs']:
                for attempt in pair['runs']:
                    attempt.pop('engine_wall_ms')
        self.assertEqual(a,b)
        self.assertEqual(len(a['pairs']),27)

    def test_grader_rejects_counterfeits(self):
        case = self.cases[0]
        valid = run(case,'single',11)['plan']
        mutations = [lambda p:p.update(total=0), lambda p:p.update(days=[]),
                     lambda p:p['days'][0].update(date='2026-12-11'),
                     lambda p:p['days'][0]['activities'][0].update(start=13,end=12),
                     lambda p:p['days'][0]['activities'][0].update(cost=0),
                     lambda p:p['days'][0]['activities'].append(deepcopy(p['days'][0]['activities'][0]))]
        for mutate in mutations:
            plan=deepcopy(valid);mutate(plan)
            self.assertFalse(grade(case,plan,10)['valid_plan'])
        self.assertFalse(grade(case,valid,51)['valid_plan'])
        self.assertFalse(grade({**case,'budget':1},valid,10)['valid_plan'])
        self.assertFalse(grade({**case,'closure_at':0},valid,10)['valid_plan'])
        self.assertFalse(grade(case,{'status':'infeasible'},10)['correct_infeasible'])

    def test_same_faults_budgets_and_truth(self):
        result=suite()
        for pair in result['pairs']:
            left,right=pair['runs']
            for attempt in (left,right):
                self.assertLessEqual(attempt['metrics']['tool_calls'],LIMITS['calls'])
                self.assertTrue(attempt['metrics']['deadline_ok'])
                self.assertEqual(attempt['events'][-1]['type'],'final')
                self.assertEqual(attempt['metrics']['simulated_seconds'],max(e['end'] for e in attempt['events']))
                self.assertEqual(attempt['events'][-1]['state']['plan'],attempt['plan'])
                self.assertEqual([e['end'] for e in attempt['events']],sorted(e['end'] for e in attempt['events']))
            failures=lambda r:[(e['node'],e['data']['attempt']) for e in r['events'] if e['type']=='timeout']
            self.assertEqual(failures(left),failures(right))
        # Both architectures are allowed to win; speed is calculated from event timestamps.
        self.assertGreater(result['summary']['single']['speed_wins_on_valid_pairs'],0)
        self.assertGreater(result['summary']['multi']['speed_wins_on_valid_pairs'],0)

    def test_closure_repaired_and_required_timeout_stops(self):
        for strategy in ('single','multi'):
            closure=run(next(c for c in self.cases if c['id']=='closure'),strategy,11)
            self.assertTrue(any(e['type']=='repair' for e in closure['events']))
            self.assertEqual(closure['plan']['days'][0]['activities'][0]['place'],'park')
            failed=run(next(c for c in self.cases if c['id']=='timeout-always'),strategy,11)
            self.assertFalse(failed['metrics']['recovered'])
            self.assertEqual(failed['plan']['status'],'failed')

    def test_latency_above_tool_limit_times_out(self):
        for strategy in ('single','multi'):
            result=run({**self.cases[0],'latency':10},strategy,11)
            self.assertFalse(result['metrics']['valid_plan'])
            for event in result['events']:
                if event['type']=='timeout':
                    self.assertLessEqual(event['end']-event['start'],LIMITS['tool_timeout'])


if __name__=='__main__':
    unittest.main()
