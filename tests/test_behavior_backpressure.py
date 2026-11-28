"""Capacity, overload and recovery contracts with deterministic producer gates."""
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from kindle_tablet.connector import KindleConnector
from kindle_tablet.dispatch import DISPATCH_CAPACITY, DispatchQueue
from kindle_tablet.events import ControlCode
from tests.behavior_support import (DEVICE, ScriptedChannel, ScriptedSSH, config_for,
                                    handler_for, join_workers, names, pen, queued)
from tests.benchmark_pipeline import workload, expected_calls, call_signature, run_scripted
from tests.kindle_stub import Digitizer
from tests.test_behavior_connector import ScriptedSocket


class BackpressureTests(unittest.TestCase):
    def connector(self, capacity=DISPATCH_CAPACITY):
        c = KindleConnector(config_for())
        c._dispatch_queue = DispatchQueue(capacity)
        c._running = True
        c.on_failure = Mock()
        return c

    def test_queue_capacity_fifo_and_age_diagnostics(self):
        with self.assertRaises(ValueError):
            DispatchQueue(0)
        q = DispatchQueue(2)
        with patch('kindle_tablet.dispatch.time.monotonic_ns', side_effect=[
                1_000_000, 2_000_000, 4_000_000, 5_000_000, 6_000_000]):
            q.put_nowait('first')
            q.put_nowait('second')
            with self.assertRaises(queue.Full):
                q.put_nowait('rejected')
            self.assertEqual(q.backlog(), (2, 2, 3.0, 0.0))
            self.assertEqual(q.get_nowait(), 'first')
            self.assertEqual(q.get_nowait(), 'second')
        self.assertEqual(q.backlog(), (0, 2, 0.0, 4.0))

    def test_default_capacity_rejects_next_frame_and_resets_on_stop(self):
        c = KindleConnector(config_for())
        c._running = True
        c.on_failure = Mock()
        frames = [('pen', pen(x=i, touching=True)) for i in range(DISPATCH_CAPACITY)]
        self.assertTrue(c._publish_frames(frames))
        with self.assertLogs('kindle_tablet.connector', level='ERROR'):
            self.assertFalse(c._publish_event(('pen', pen(x=9999))))
        self.assertFalse(c._running)
        self.assertEqual(c._dispatch_queue.qsize(), DISPATCH_CAPACITY)
        self.assertFalse(c._publish_event(('control', ControlCode.CTRL_SHORTCUT, 5)))
        c._stream_ended('EOF')
        c.on_failure.assert_called_once()
        self.assertIn('capacity=1024', c.on_failure.call_args.args[0])
        self.assertEqual(queued(c), frames)
        old = c._dispatch_queue
        c.stop()
        self.assertIsNot(c._dispatch_queue, old)
        self.assertEqual(c._dispatch_queue.maxsize, DISPATCH_CAPACITY)
        self.assertEqual(c._dispatch_queue.backlog(), (0, 0, 0.0, 0.0))
        c._running = True
        self.assertTrue(c._publish_event(('pen', pen(x=1))))
        c.stop()

    def test_full_queue_terminal_notification_never_blocks(self):
        c = self.connector(1)
        self.assertTrue(c._publish_event(('pen', pen())))
        with self.assertLogs('kindle_tablet.connector', level='ERROR'):
            c._stream_ended('EOF')
        c.on_failure.assert_called_once()
        self.assertIn('overload', c.on_failure.call_args.args[0])
        self.assertFalse(c._running)
        self.assertEqual(c._dispatch_queue.qsize(), 1)

    def test_ssh_tcp_and_monitor_producers_all_respect_capacity(self):
        for source in ('ssh', 'tcp', 'rotation-initial', 'rotation-stream', 'shortcut'):
            with self.subTest(source=source):
                c = self.connector(1)
                initial = ('pen', pen(x=17))
                c._publish_event(initial)
                d = Digitizer()
                wire = d.report(in_range=True, x=23) + d.report(x=24)
                child = ScriptedChannel([wire if source == 'ssh' else b'90\n'])
                c._ssh = ScriptedSSH(child, responses=[b'90' if source == 'rotation-initial' else b''])
                with self.assertLogs('kindle_tablet.connector', level='ERROR'):
                    if source == 'ssh':
                        c._ssh_read_loop(DEVICE, 'pen')
                    elif source == 'tcp':
                        child = ScriptedSocket([wire])
                        with patch('kindle_tablet.connector.socket.socket', return_value=child):
                            c._tcp_read_loop()
                    elif source.startswith('rotation'):
                        c._rotation_monitor_loop()
                    else:
                        c._shortcut_monitor_loop()
                if source != 'rotation-initial':
                    self.assertTrue(child.closed)
                else:
                    self.assertEqual(child.commands, [])
                c.on_failure.assert_called_once()
                self.assertIn('overload', c.on_failure.call_args.args[0])
                self.assertEqual(queued(c), [initial])
                self.assertFalse(c._running)
                c.stop()

    def test_simultaneous_full_observations_report_once(self):
        c = self.connector(1)
        c._publish_event(('pen', pen()))
        barrier = threading.Barrier(2)
        results = []
        original = c._dispatch_queue.put_nowait
        def collide(item):
            barrier.wait(2)
            original(item)
        with patch.object(c._dispatch_queue, 'put_nowait', side_effect=collide), \
                self.assertLogs('kindle_tablet.connector', level='ERROR'):
            workers = [threading.Thread(target=lambda: results.append(
                c._publish_event(('pen', pen(x=1))))) for _ in range(2)]
            for worker in workers:
                worker.start()
            join_workers(workers)
        self.assertEqual(results, [False, False])
        c.on_failure.assert_called_once()
        self.assertEqual(c._dispatch_queue.qsize(), 1)

    def test_user_stop_wins_before_full_notification(self):
        c = self.connector(1)
        c._publish_event(('pen', pen()))
        def full(item):
            c.request_stop()
            raise queue.Full
        with patch.object(c._dispatch_queue, 'put_nowait', side_effect=full):
            self.assertFalse(c._publish_event(('pen', pen(x=2))))
        c.on_failure.assert_not_called()
        c.stop()

    def test_overload_during_contact_releases_on_dispatcher_without_late_callbacks(self):
        h, r = handler_for()
        entered, allow = threading.Event(), threading.Event()
        callback_threads = []
        def on_pen(frame):
            callback_threads.append(threading.get_ident())
            h.on_pen(frame)
            entered.set()
            if not allow.wait(5):
                raise RuntimeError('test gate timed out')
        def on_control(code, value):
            callback_threads.append(threading.get_ident())
            h.on_control(code, value)
        c = self.connector(4)
        c.on_pen, c.on_control = on_pen, on_control
        c._publish_event(('pen', pen(x=1, touching=True, pressure=500, button1=True)))
        worker = threading.Thread(target=c._dispatch_worker)
        c._threads.append(worker)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            for i in range(4):
                self.assertTrue(c._publish_event(('pen', pen(x=i+2, touching=True))))
            with self.assertLogs('kindle_tablet.connector', level='ERROR'):
                self.assertFalse(c._publish_event(('pen', pen(x=99, touching=True))))
            c.request_stop()  # repeated cancellation while full is harmless
            self.assertEqual(c._dispatch_queue.qsize(), 4)
            c.on_failure.assert_called_once()
        finally:
            allow.set()
            c.stop()
        self.assertEqual(names(r), ['button_down', 'pen_down', 'button_up', 'pen_leave'])
        self.assertEqual(callback_threads, [worker.ident, worker.ident])
        self.assertFalse(worker.is_alive())
        self.assertEqual(c._dispatch_queue.qsize(), 0)

    def test_stop_while_full_without_overflow_releases(self):
        c = self.connector(1)
        c._publish_event(('pen', pen()))
        c.stop()
        self.assertEqual(c._dispatch_queue.qsize(), 0)
        c.on_failure.assert_not_called()

    def test_repeated_temporary_backlogs_preserve_all_4800_samples(self):
        reports, expected = workload(4800)
        h, r = handler_for()
        c = self.connector()
        c.on_pen, c.on_control = h.on_pen, h.on_control
        worker = threading.Thread(target=c._dispatch_worker)
        c._threads.append(worker)
        worker.start()
        try:
            # 40 independent backlog waves, each with complete strokes. Gate
            # on actual output completion, not OS timing or sleep durations.
            for offset in range(0, len(reports), 120):
                self.assertTrue(c._publish_frames(c.parser.feed(b''.join(reports[offset:offset+120]))))
                r.wait_for_count(offset+120)
            self.assertEqual([call_signature(call.name, call.args) for call in r.calls], expected_calls(expected))
            self.assertLessEqual(c._dispatch_queue.peak, 120)
            c.on_failure.assert_not_called()
        finally:
            c.stop()
        self.assertEqual(len(r.calls), len(expected))

    def test_scripted_benchmark_preload_respects_production_capacity(self):
        with self.assertRaisesRegex(ValueError, 'bounded queue'):
            run_scripted(DISPATCH_CAPACITY, 'burst')
