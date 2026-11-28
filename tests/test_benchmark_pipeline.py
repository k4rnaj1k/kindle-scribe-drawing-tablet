"""Verify the benchmark's measuring instruments, not legacy defect counts."""
import unittest

from tests.benchmark_pipeline import (call_signature, expected_calls, fidelity,
                                      percentiles, run_scripted, workload)
from tests.behavior_support import handler_for, pen


class BenchmarkInstrumentTests(unittest.TestCase):
    def test_workload_has_unique_complete_samples(self):
        reports, expected = workload(25)
        self.assertEqual(len(reports), 36)
        self.assertEqual(len(set(expected)), 36)
        calls = expected_calls(expected)
        self.assertEqual([c[0] for c in calls[:12]],
                         ['move', 'pen_down'] + ['move']*8 + ['pen_up', 'pen_leave'])

    def test_fidelity_distinguishes_loss_duplicates_and_order(self):
        result = fidelity([1, 2, 3, 4], [3, 1, 1, 5])
        self.assertEqual(result, dict(expected=4, observed=4, matching=2, missing=2,
                                      extra=2, backward_steps=1, exact_order=False))
        self.assertTrue(fidelity([1, 2], [1, 2])['exact_order'])
        self.assertFalse(fidelity([1, 2], [2, 1])['exact_order'])

    def test_percentiles_and_missing_latency(self):
        self.assertIsNone(percentiles([]))
        self.assertEqual(percentiles([4, 2, 1, 3]),
                         dict(p50=2, p95=4, p99=4, max=4))

    def test_output_oracle_for_correctly_delivered_workload(self):
        from tests.benchmark_pipeline import FIELDS
        _, expected = workload(240)
        h, r = handler_for()
        for item in expected:
            h.on_pen(pen(**dict(zip(FIELDS, item))))
        actual = [call_signature(c.name, c.args) for c in r.calls]
        self.assertEqual(actual, expected_calls(expected))

    def test_scripted_reader_fidelity_and_metrics(self):
        result = run_scripted(24, 'report')
        # No legacy bug outcome is frozen here. Future fixes should improve
        # the observed results without breaking the benchmark itself.
        self.assertTrue(result['reader']['exact_order'])
        self.assertEqual(result['frames']['expected'], 24)
        self.assertEqual(result['backend']['expected'], 24)
        self.assertEqual(result['transitions']['pen_down']['expected'], 2)
        self.assertGreater(result['peak_queue_depth'], 0)
        self.assertGreaterEqual(result['wall_seconds'], 0)
        self.assertEqual(result['frames']['matching'] + result['frames']['missing'], 24)
        self.assertEqual(result['frames']['matching'] + result['frames']['extra'],
                         result['frames']['observed'])

    def test_reader_fidelity_independent_of_chunking(self):
        for mode in ('report', 'fragmented', 'burst'):
            with self.subTest(mode=mode):
                reader = run_scripted(240, mode)['reader']
                self.assertTrue(reader['exact_order'])
                self.assertEqual(reader['matching'], 240)
                self.assertEqual(reader['missing'], 0)
                self.assertEqual(reader['extra'], 0)

    def test_full_pipeline_fidelity_for_deterministic_backlogs(self):
        for mode, delay in [('report', 0), ('fragmented', 0), ('burst', 0), ('report', .001)]:
            with self.subTest(mode=mode, delay=delay):
                result = run_scripted(240, mode, delay)
                for stage in ('reader', 'frames', 'backend'):
                    self.assertEqual(result[stage]['matching'], 240)
                    self.assertTrue(result[stage]['exact_order'])
                    self.assertEqual(result[stage]['extra'], 0)
                    self.assertEqual(result[stage]['missing'], 0)
                for transition in ('pen_down', 'pen_up', 'pen_leave'):
                    self.assertEqual(result['transitions'][transition],
                                     {'expected': 20, 'observed': 20})


if __name__ == '__main__':
    unittest.main()
