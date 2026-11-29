"""Session ownership contracts; no real OS backend or network required."""
import threading
import unittest
from unittest.mock import Mock, patch

from kindle_tablet.connector import KindleConnector
from kindle_tablet.calibration import DeviceCapabilities
from kindle_tablet.events import ControlCode
from kindle_tablet.main import TabletHandler
from kindle_tablet.session import TabletSession
from tests.behavior_support import (config_for, drain, handler_for, join_workers,
                                    names, pen, queued, run_reader)
from tests.kindle_stub import Digitizer
from tests.recording_backend import RecordingBackend


class SessionOwnershipTests(unittest.TestCase):
    def make_session(self, clear=True):
        cfg = config_for()
        c = Mock(spec=KindleConnector)
        c.config = cfg
        backend = RecordingBackend()
        order = []
        for name in ('connect', 'prepare_streaming', 'start_streaming',
                     'request_stop', 'stop'):
            getattr(c, name).side_effect = lambda name=name: order.append(name)
        c.prepare_streaming.side_effect = lambda: (order.append("prepare_streaming") or DeviceCapabilities.from_config(cfg.tablet))
        setup = Mock(side_effect=lambda _: order.append('setup'))
        restore = Mock(side_effect=lambda _: order.append('restore'))
        session = TabletSession(cfg, c, lambda: backend, TabletHandler,
                                setup, restore, clear)
        return session, c, backend, order, setup, restore

    def test_worker_reports_failure_controller_alone_closes(self):
        session, c, _, order, _, restore = self.make_session()
        self.assertTrue(session.start())
        worker = threading.Thread(target=c.on_failure, args=('wire lost',))
        worker.start()
        join_workers([worker])
        self.assertTrue(session._stop_requested.is_set())
        session.wait()
        self.assertEqual(order, ['connect', 'setup', 'prepare_streaming', 'start_streaming'])
        session.close()
        session.close()
        self.assertEqual(order[-3:], ['request_stop', 'restore', 'stop'])
        restore.assert_called_once_with(c)
        self.assertEqual(session.failures(), ['wire lost'])
        self.assertTrue(session.closed)
        self.assertIsNone(c.on_pen)
        self.assertIsNone(c.on_control)
        self.assertIsNone(c.on_failure)
        with self.assertRaisesRegex(RuntimeError, 'cannot be reused'):
            session.start()

    def test_cancel_before_start_acquires_nothing(self):
        session, c, _, order, _, _ = self.make_session()
        session.request_stop()
        self.assertFalse(session.start())
        session.close()
        self.assertEqual(order, [])
        self.assertTrue(session.closed)
        c.connect.assert_not_called()

    def test_cancel_during_setup_restores_without_starting_stream(self):
        session, c, _, order, setup, restore = self.make_session()
        setup.side_effect = lambda _: session.request_stop()
        self.assertFalse(session.start())
        session.close()
        c.start_streaming.assert_not_called()
        restore.assert_called_once_with(c)
        self.assertEqual(order, ['connect', 'request_stop', 'restore', 'stop'])

    def test_partial_setup_failure_still_restores(self):
        session, c, _, order, setup, _ = self.make_session()
        setup.side_effect = RuntimeError('partial setup')
        with self.assertRaisesRegex(RuntimeError, 'partial setup'):
            session.start()
        session.close()
        self.assertEqual(order, ['connect', 'request_stop', 'restore', 'stop'])
        self.assertTrue(session.closed)
        c.start_streaming.assert_not_called()

    def test_restore_failure_cannot_skip_stop(self):
        session, c, _, _, _, restore = self.make_session()
        restore.side_effect = OSError('remote unavailable')
        session.start()
        with self.assertRaisesRegex(OSError, 'remote unavailable'):
            session.close()
        c.stop.assert_called_once()
        self.assertTrue(session.closed)

    def test_unconfirmed_remote_restore_reported(self):
        session, _, _, _, _, restore = self.make_session()
        restore.side_effect = None
        restore.return_value = False
        session.start()
        session.close()
        self.assertTrue(session.closed)
        self.assertEqual(session.failures(), ['Kindle UI restoration could not be confirmed'])

    def test_join_failure_does_not_release_ownership_or_allow_reuse(self):
        session, c, _, _, _, restore = self.make_session()
        session.start()
        c.stop.side_effect = TimeoutError('worker still alive')
        with self.assertRaisesRegex(TimeoutError, 'worker still alive'):
            session.close()
        self.assertFalse(session.closed)
        self.assertTrue(callable(c.on_control))
        c.stop.side_effect = None
        session.close()
        self.assertTrue(session.closed)
        restore.assert_called_once_with(c)
        self.assertEqual(c.stop.call_count, 2)

    def test_worker_cannot_close_session(self):
        session, c, _, _, _, _ = self.make_session()
        session.start()
        errors = []
        def attempt():
            try:
                session.close()
            except RuntimeError as exc:
                errors.append(str(exc))
        t = threading.Thread(target=attempt)
        t.start()
        join_workers([t])
        self.assertEqual(len(errors), 1)
        c.stop.assert_not_called()
        session.close()

    def test_capabilities_precede_handler_and_callbacks_precede_workers(self):
        session, c, backend, _, _, _ = self.make_session(clear=False)
        def prepare():
            return DeviceCapabilities.from_config(session.config.tablet, {"x": (0, 1000), "y": (0, 2000)})
        c.prepare_streaming.side_effect = prepare
        def start():
            c.on_pen(pen(x=1000, y=2000))
        c.start_streaming.side_effect = start
        self.assertTrue(session.start())
        self.assertEqual(backend.calls[0].args[:2], (1230.0, 1080.0))
        self.assertEqual(session.config.tablet.kindle_max_x, 15725)
        session.close()


class TerminationTests(unittest.TestCase):
    def test_disconnect_is_terminal_and_releases_once(self):
        h, r = handler_for()
        c = KindleConnector(h.config, h.on_pen, h.on_control)
        c._dispatch_queue.put(('pen', pen(x=100, touching=True, pressure=500, button1=True)))
        c._dispatch_queue.put(('control', ControlCode.CTRL_DISCONNECT, 0))
        c._dispatch_queue.put(('pen', pen(x=200, touching=True, pressure=500)))
        drain(c)
        h.release_input()
        self.assertEqual(names(r), ['button_down', 'pen_down', 'button_up', 'pen_leave'])
        self.assertEqual(r.calls[1].args[:2], r.calls[-1].args[:2])

    def test_cancel_during_callback_releases_on_same_thread_no_late_input(self):
        h, r = handler_for()
        entered, allow = threading.Event(), threading.Event()
        callback_threads = []
        def on_pen(frame):
            callback_threads.append(threading.get_ident())
            h.on_pen(frame)
            entered.set()
            if not allow.wait(2):
                raise RuntimeError('test gate timed out')
        def on_control(code, value):
            callback_threads.append(threading.get_ident())
            h.on_control(code, value)
        c = KindleConnector(h.config, on_pen, on_control)
        c._running = True
        c._dispatch_queue.put(('pen', pen(x=100, touching=True, pressure=500)))
        c._dispatch_queue.put(('pen', pen(x=200, touching=True, pressure=800)))
        worker = threading.Thread(target=c._dispatch_worker)
        c._threads.append(worker)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            c.request_stop()
        finally:
            allow.set()
            c.stop()
        self.assertEqual(names(r), ['pen_down', 'pen_leave'])
        self.assertEqual(callback_threads, [worker.ident, worker.ident])

    def test_callback_failure_notifies_controller_and_attempts_release(self):
        h, r = handler_for()
        def bad_pen(frame):
            h.on_pen(frame)
            raise OSError('injected backend failure')
        c = KindleConnector(h.config, bad_pen, h.on_control)
        c.on_failure = Mock()
        c._running = True
        c._dispatch_queue.put(('pen', pen(touching=True, pressure=500)))
        with self.assertLogs('kindle_tablet.connector', level='ERROR'):
            c._dispatch_worker()
        self.assertEqual(names(r), ['pen_down', 'pen_leave'])
        c.on_failure.assert_called_once_with('dispatch failed: injected backend failure')
        c.stop()

    def test_failed_button_release_still_attempts_pen_release(self):
        h, r = handler_for()
        h.on_pen(pen(touching=True, pressure=500, button1=True))
        with patch.object(r, 'button_up', side_effect=OSError('button failure')):
            with self.assertRaisesRegex(OSError, 'button failure'):
                h.release_input()
        self.assertEqual(names(r), ['button_down', 'pen_down', 'pen_leave'])
        h.release_input()
        h.release_input()
        self.assertEqual(names(r)[-1], 'button_up')
        self.assertEqual(names(r).count('button_up'), 1)

    def test_reader_failure_notifies_outside_backlogged_data_queue(self):
        c = KindleConnector(config_for())
        notices = []
        c.on_failure = notices.append
        run_reader([Digitizer().report(in_range=True, x=27), OSError('wire lost')], c)
        self.assertEqual(notices, ['pen stream failed: wire lost'])
        items = queued(c)
        self.assertEqual(items[0][1].x, 27)
        self.assertEqual(items[-1], ('control', ControlCode.CTRL_DISCONNECT, 0))

    def test_wire_disconnect_prevents_later_reports(self):
        import struct
        d = Digitizer()
        marker = struct.pack('<IIHHi', 0, 0, 0xff, ControlCode.CTRL_DISCONNECT, 0)
        c = run_reader([d.report(in_range=True, x=1) + marker + d.report(x=2)])
        items = queued(c)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0][1].x, 1)
        self.assertEqual(items[-1], ('control', ControlCode.CTRL_DISCONNECT, 0))

    def test_successful_stop_replaces_all_transient_stream_objects(self):
        c = run_reader([Digitizer().report(in_range=True, x=27)])
        parser, mailbox, cancel, ready = c.parser, c._dispatch_queue, c._cancel, c._ready
        c.stop()
        self.assertIsNot(c.parser, parser)
        self.assertIsNot(c._dispatch_queue, mailbox)
        self.assertIsNot(c._cancel, cancel)
        self.assertIsNot(c._ready, ready)
        self.assertFalse(c.parser.pen.in_range)
        self.assertEqual(queued(c), [])
        self.assertTrue(c._cancel.is_set())

    def test_final_release_failure_reported_even_after_cancellation(self):
        h, r = handler_for()
        entered, allow = threading.Event(), threading.Event()
        def on_pen(frame):
            h.on_pen(frame)
            entered.set()
            if not allow.wait(2):
                raise RuntimeError('test gate timed out')
        c = KindleConnector(h.config, on_pen, h.on_control)
        c.on_failure = Mock()
        c._running = True
        c._dispatch_queue.put(('pen', pen(touching=True, pressure=500)))
        worker = threading.Thread(target=c._dispatch_worker)
        c._threads.append(worker)
        with patch.object(r, 'pen_leave', side_effect=OSError('release failed')):
            with self.assertLogs('kindle_tablet.connector', level='ERROR'):
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    c.request_stop()
                finally:
                    allow.set()
                    c.stop()
        c.on_failure.assert_called_once_with('input release failed: release failed')
