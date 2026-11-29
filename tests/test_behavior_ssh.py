"""Actual loopback SSH integration, real production code, no native injection."""
import struct
import unittest
from contextlib import contextmanager

from kindle_tablet.connector import KindleConnector
from tests.behavior_support import config_for, handler_for, join_workers, names, report_paced, wait_for_session
from tests.kindle_stub import Digitizer, KindleStub, KOREADER_COMMAND


@contextmanager
def session(koreader_angle=None):
    with KindleStub(koreader_angle=koreader_angle) as stub:
        cfg = config_for(stub.port)
        connector = KindleConnector(cfg)
        try:
            connector.connect()
            handler, receiver = handler_for(cfg, connector.prepare_streaming())
            connector.on_pen, connector.on_control = handler.on_pen, handler.on_control
            connector.start_streaming()
            wait_for_session(stub, connector)
            yield stub, receiver, connector
        finally:
            workers = tuple(connector._threads)
            stub.end_stream()
            connector.stop()
            join_workers(workers)
    if stub.errors:
        raise RuntimeError(f'emulator errors: {stub.errors}')


class SSHBehaviorTests(unittest.TestCase):
    def test_multiple_strokes_and_fragmented_writes(self):
        with session() as (stub, r, _):
            d = Digitizer()
            for _ in range(3):
                report_paced(stub, r, d.stroke(steps=2), (1, 11, 23))
            self.assertEqual(names(r), ['move', 'pen_down', 'move', 'move',
                                        'pen_up', 'pen_leave'] * 3)
            for call in r.calls:
                if call.name in ('move', 'pen_down'):
                    self.assertTrue(0 <= call.args[2] <= 1)

    def test_eraser_and_side_button(self):
        with session() as (stub, r, _):
            d = Digitizer()
            reports = [d.report(in_range=True, x=100, y=200),
                       d.report(button1=True), d.report(button1=False),
                       d.report(eraser=True), d.report(touching=True, pressure=2000),
                       d.report(touching=False, pressure=0),
                       d.report(eraser=False, in_range=False)]
            for report, count in zip(reports, [1, 3, 5, 6, 7, 8, 9]):
                stub.send(report)
                r.wait_for_count(count)
            self.assertEqual(names(r), ['move', 'button_down', 'move', 'button_up',
                                        'move', 'move', 'pen_down', 'pen_up', 'pen_leave'])
            self.assertTrue(r.calls[6].args[-1])

    def test_monitor_messages_over_real_ssh(self):
        with session() as (stub, r, c):
            stub.send_monitor('rotation', b'9')
            stub.send_monitor('rotation', b'0\n')
            # A shortcut after a rotation on a separate SSH channel is not a
            # source-order barrier. First wait for the handler's rotation
            # acknowledgement, then verify the actual mapped backend position.
            import time
            handler = c.on_pen.__self__
            deadline = time.monotonic() + 5
            while handler._calibration.rotation != 90:
                if time.monotonic() >= deadline:
                    raise RuntimeError('rotation was not processed')
                time.sleep(.001)
            stub.send(Digitizer().report(in_range=True, x=0, y=0))
            r.wait_for_count(1)
            self.assertEqual(r.calls[0].args[:2], handler.map_coords(0, 0))
            self.assertAlmostEqual(r.calls[0].args[1], 1080)
            self.assertEqual(c.config.tablet.kindle_max_x, 15725)
            stub.send_monitor('shortcut', b'1\n2\n')
            r.wait_for_count(3)
            self.assertEqual([call.args for call in r.calls[1:]], [(1,), (2,)])
            self.assertEqual(names(r), ['move', 'shortcut', 'shortcut'])

    def test_koreader_landscape_at_start_and_live_reverse_landscape(self):
        import time
        with session(koreader_angle=270) as (stub, r, c):
            self.assertIn(KOREADER_COMMAND, stub.commands)
            d = Digitizer()
            stub.send(d.report(in_range=True, x=0, y=0))
            r.wait_for_count(1)
            # Initial KOReader 270 maps to native 90; first frame must
            # already be landscape, bottom-left of the drawing area.
            self.assertAlmostEqual(r.calls[0].args[0], 240, delta=.1)
            self.assertAlmostEqual(r.calls[0].args[1], 1080)
            stub.send_monitor('rotation', b'9')
            stub.send_monitor('rotation', b'0\n90\n')
            deadline = time.monotonic() + 5
            while c.on_pen.__self__._calibration.rotation != 270:
                if time.monotonic() >= deadline:
                    raise RuntimeError('KOReader rotation was not processed')
                time.sleep(.001)
            stub.send(d.report(x=15725, y=20966))
            r.wait_for_count(2)
            self.assertAlmostEqual(r.calls[1].args[0], 240, delta=.1)
            self.assertAlmostEqual(r.calls[1].args[1], 1080)

    def test_burst_strokes_over_real_ssh_preserve_all_contact_samples(self):
        with session() as (stub, r, c):
            from tests.benchmark_pipeline import workload, expected_calls, call_signature
            reports, expected = workload(240)
            # An in-band shortcut is a terminal FIFO marker. Once received,
            # all prior pen events must already have reached the same backend.
            marker = struct.pack('<IIHHi', 0, 0, 0xff, 3, 5)
            stub.send(b''.join(reports) + marker)
            stub.end_stream()
            join_workers([t for t in c._threads if t.name == 'pen-reader'])
            r.wait_for_count(len(expected) + 1)
            self.assertEqual([call_signature(call.name, call.args) for call in r.calls],
                             expected_calls(expected) + [('shortcut', (5,))])

    def test_stop_idle_session_joins_all_workers_without_stream_eof(self):
        with session() as (stub, r, c):
            workers = tuple(c._threads)
            # No end_stream(): cancellation must interrupt idle I/O itself.
            c.stop()
            self.assertFalse(c._threads)
            self.assertTrue(all(not t.is_alive() for t in workers))
            self.assertFalse(any(event.is_set() for event in c._ready.values()))
            self.assertIsNone(c._ssh)
            self.assertEqual(names(r), [])

    def test_two_fresh_connections_do_not_share_pen_state(self):
        for _ in range(2):
            with session() as (stub, r, _):
                report_paced(stub, r, Digitizer().stroke(steps=1))
                self.assertEqual(names(r), ['move', 'pen_down', 'move', 'pen_up', 'pen_leave'])

    def test_bug_network_loss_during_contact_releases_input(self):
        with session() as (stub, r, c):
            d = Digitizer()
            try:
                report_paced(stub, r, [d.report(in_range=True, x=100),
                                      d.report(touching=True, pressure=500)])
            except AssertionError as exc:
                raise RuntimeError('test setup failed to establish contact') from exc
            stub.disconnect()
            readers = [t for t in c._threads if t.name == 'pen-reader']
            join_workers(readers)
            r.wait_for_count(3)
            self.assertTrue({'pen_up', 'pen_leave'}.intersection(names(r)))
        # Check after normal session cleanup too. No physical injection occurs.
        if 'pen_down' not in names(r):
            raise RuntimeError('test setup did not establish contact')
        self.assertTrue({'pen_up', 'pen_leave'}.intersection(names(r)))

    def test_real_session_owner_wakes_on_network_loss_and_releases(self):
        from kindle_tablet.main import TabletHandler
        from kindle_tablet.session import TabletSession
        from tests.recording_backend import RecordingBackend
        with KindleStub() as stub:
            cfg = config_for(stub.port)
            receiver = RecordingBackend()
            c = KindleConnector(cfg)
            owner = TabletSession(cfg, c, lambda: receiver, TabletHandler,
                                  lambda _: None, lambda _: None)
            try:
                self.assertTrue(owner.start())
                wait_for_session(stub, c)
                d = Digitizer()
                stub.send(d.report(in_range=True, x=100))
                receiver.wait_for_count(1)
                stub.send(d.report(touching=True, pressure=500, button1=True))
                receiver.wait_for_count(3)
                stub.disconnect()
                self.assertTrue(owner._stop_requested.wait(5))
                owner.wait()
            finally:
                owner.close()
            self.assertTrue(owner.closed)
            self.assertFalse(c._threads)
            self.assertTrue(owner.failures())
            self.assertEqual(names(receiver), ['move', 'button_down', 'pen_down',
                                                'button_up', 'pen_leave'])
        self.assertFalse(stub.errors, stub.errors)

    def test_real_session_overload_wakes_owner_and_releases(self):
        import threading
        from kindle_tablet.dispatch import DISPATCH_CAPACITY
        from kindle_tablet.main import TabletHandler
        from kindle_tablet.session import TabletSession
        from tests.recording_backend import RecordingBackend
        entered, allow = threading.Event(), threading.Event()

        class GatedBackend(RecordingBackend):
            def pen_down(self, *args):
                super().pen_down(*args)
                entered.set()
                if not allow.wait(10):
                    raise RuntimeError('test gate timed out')

        with KindleStub() as stub:
            cfg = config_for(stub.port)
            receiver = GatedBackend()
            c = KindleConnector(cfg)
            restored = []
            owner = TabletSession(cfg, c, lambda: receiver, TabletHandler,
                                  lambda _: True, lambda _: restored.append(True), True)
            try:
                self.assertTrue(owner.start())
                wait_for_session(stub, c)
                d = Digitizer()
                stub.send(d.report(in_range=True, x=1, touching=True, pressure=500, button1=True))
                self.assertTrue(entered.wait(5))
                with self.assertLogs('kindle_tablet.connector', level='ERROR'):
                    stub.send(b''.join(d.report(x=i+2) for i in range(DISPATCH_CAPACITY+1)))
                    self.assertTrue(owner._stop_requested.wait(5))
                self.assertEqual(c._dispatch_queue.qsize(), DISPATCH_CAPACITY)
                self.assertFalse(c._running)
            finally:
                allow.set()
                owner.close()
            failures = owner.failures()
            self.assertEqual(len(failures), 1)
            self.assertIn('overload', failures[0])
            self.assertEqual(restored, [True])
            self.assertTrue(owner.closed)
            self.assertFalse(c._threads)
            self.assertEqual(names(receiver), ['button_down', 'pen_down', 'button_up', 'pen_leave'])
        self.assertFalse(stub.errors, stub.errors)
