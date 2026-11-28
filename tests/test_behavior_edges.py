"""Failure-path contracts using scripted I/O, not native input or real devices."""
import contextlib
import gc
import io
import runpy
import struct
import sys
import tempfile
import threading
import types
import unittest
import warnings
from pathlib import Path
from unittest.mock import Mock, patch

from kindle_tablet.connector import KindleConnector
from kindle_tablet.events import ControlCode, EventParser
from tests.behavior_support import (DEVICE, ScriptedChannel, ScriptedSSH,
                                    config_for, drain, handler_for, names, pen, queued)
from kindle_tablet import main as cli
from tests.kindle_stub import Digitizer
from tests.recording_backend import RecordingBackend
from tests.test_behavior_connector import ScriptedSocket
from tests import test_behavior_session as session_tests


class ParserEdges(unittest.TestCase):
    def test_non_report_sync_does_not_publish_or_clear_dirty_state(self):
        parser = EventParser()
        wire = lambda kind, code, value: struct.pack('<IIHHi', 0, 0, kind, code, value)
        self.assertEqual(parser.feed(wire(3, 0, 123) + wire(0, 1, 0)), [])
        frames = parser.feed(wire(0, 0, 0))
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][1].x, 123)
        self.assertEqual(parser.feed(wire(0, 0, 0)), [])


class SessionEdges(unittest.TestCase):
    def make_session(self):
        # Reuse the existing fixture, not its test methods.
        return session_tests.SessionOwnershipTests().make_session()

    def test_cancel_during_connect_skips_setup_and_backend(self):
        s, c, _, _, setup, restore = self.make_session()
        c.connect.side_effect = s.request_stop
        s._backend_factory = Mock()
        self.assertFalse(s.start())
        s.close()
        setup.assert_not_called()
        restore.assert_not_called()
        s._backend_factory.assert_not_called()
        c.stop.assert_called_once()
        self.assertTrue(s.closed)

    def test_setup_false_is_startup_failure_and_still_restores(self):
        s, c, _, _, setup, restore = self.make_session()
        setup.side_effect = None
        setup.return_value = False
        s._backend_factory = Mock()
        with self.assertRaisesRegex(RuntimeError, 'Could not request Kindle tablet mode'):
            s.start()
        s.close()
        restore.assert_called_once_with(c)
        s._backend_factory.assert_not_called()
        c.stop.assert_called_once()
        self.assertTrue(s.closed)

    def test_cancel_during_handler_preparation_never_launches_workers(self):
        s, c, _, _, _, restore = self.make_session()
        factory = s._handler_factory
        def create(*args):
            s.request_stop()
            return factory(*args)
        s._handler_factory = create
        self.assertFalse(s.start())
        s.close()
        c.start_streaming.assert_not_called()
        restore.assert_called_once_with(c)
        self.assertIsNone(c.on_pen)
        self.assertIsNone(c.on_control)
        self.assertIsNone(c.on_failure)


class ConnectorEdges(unittest.TestCase):
    def test_already_cancelled_worker_does_not_open_channel(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH()
        c._ssh.open_session = Mock(side_effect=AssertionError('unexpected open'))
        with c._worker_channel('cat ' + DEVICE, 'pen') as channel:
            self.assertIsNone(channel)
        c._ssh.open_session.assert_not_called()
        self.assertFalse(c._ready['pen'].is_set())

    def test_cancel_during_channel_open_prevents_pen_and_rotation_commands(self):
        for name in ('pen', 'rotation', 'shortcut'):
            with self.subTest(name=name):
                c = KindleConnector(config_for())
                c._running = True
                child = ScriptedChannel()
                c._ssh = ScriptedSSH(child)
                c.on_failure = Mock()
                def open_session(timeout=None):
                    c.request_stop()
                    return child
                c._ssh.open_session = open_session
                if name == 'pen':
                    c._ssh_read_loop(DEVICE, 'pen')
                else:
                    getattr(c, '_' + name + '_monitor_loop')()
                self.assertTrue(child.closed)
                self.assertEqual(child.commands, [])
                self.assertEqual(child.reads, 0)
                self.assertFalse(c._ready[name].is_set())
                self.assertEqual(queued(c), [])
                c.on_failure.assert_not_called()

    def test_cancel_at_readiness_does_not_begin_io(self):
        for name in ('pen', 'rotation', 'shortcut', 'tcp'):
            with self.subTest(name=name):
                c = KindleConnector(config_for())
                c._running = True
                c.on_failure = Mock()
                child = ScriptedSocket() if name == 'tcp' else ScriptedChannel()
                c._ssh = ScriptedSSH(child)
                signal = c._ready['pen' if name == 'tcp' else name]
                original = signal.set
                def ready():
                    original()
                    c.request_stop()
                with patch.object(signal, 'set', side_effect=ready):
                    if name == 'pen':
                        c._ssh_read_loop(DEVICE, 'pen')
                    elif name == 'tcp':
                        with patch('kindle_tablet.connector.socket.socket', return_value=child):
                            c._tcp_read_loop()
                    else:
                        getattr(c, '_' + name + '_monitor_loop')()
                self.assertEqual(child.reads, 0)
                self.assertTrue(child.closed)
                self.assertFalse(signal.is_set())
                self.assertEqual(queued(c), [])
                c.on_failure.assert_not_called()

    def test_io_error_after_cancellation_is_not_reported_as_failure(self):
        for name in ('pen', 'rotation', 'shortcut', 'tcp', 'tcp-connect'):
            with self.subTest(name=name):
                c = KindleConnector(config_for())
                c._running = True
                c.on_failure = Mock()
                child = ScriptedSocket() if name.startswith('tcp') else ScriptedChannel()
                c._ssh = ScriptedSSH(child)
                def fail(*args):
                    c.request_stop()
                    raise OSError('transport closed by cancellation')
                if name == 'tcp-connect':
                    child.connect = fail
                else:
                    child.recv = fail
                if name.startswith('tcp'):
                    with patch('kindle_tablet.connector.socket.socket', return_value=child):
                        c._tcp_read_loop()
                elif name == 'pen':
                    c._ssh_read_loop(DEVICE, 'pen')
                else:
                    getattr(c, '_' + name + '_monitor_loop')()
                self.assertTrue(child.closed)
                self.assertEqual(queued(c), [])
                c.on_failure.assert_not_called()

    def test_idle_dispatch_reports_previous_work_once(self):
        import queue
        c = KindleConnector(config_for(), Mock())
        c._running = True
        frame = pen(x=11)
        calls = 0
        def get(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ('pen', frame)
            if calls == 3:
                c.request_stop()
            raise queue.Empty
        # Start, pen callback start/end, post-callback check, two idle checks.
        clock = iter([10.0, 10.1, 10.101, 10.102, 11.2, 12.3])
        with patch.object(c._dispatch_queue, 'get', side_effect=get), \
             patch('kindle_tablet.connector.time.monotonic', side_effect=lambda: next(clock)), \
             self.assertLogs('kindle_tablet.connector', level='DEBUG') as logs:
            self.assertFalse(c._dispatch_loop())
        c.on_pen.assert_called_once_with(frame)
        summaries = [line for line in logs.output if 'dispatch:' in line]
        self.assertEqual(len(summaries), 1)
        self.assertIn('1 events', summaries[0])
        self.assertFalse(c._running)

    def test_missing_transport_socket_does_not_prevent_cleanup(self):
        c = KindleConnector(config_for())
        with patch('kindle_tablet.connector.paramiko.SSHClient') as factory, \
             patch('kindle_tablet.connector.paramiko.AutoAddPolicy'):
            ssh = factory.return_value
            ssh.get_transport.return_value = None
            c.connect()
            self.assertIs(c._ssh, ssh)
            c.stop()
            ssh.close.assert_called_once()
        self.assertIsNone(c._ssh)

    def test_prepare_requires_connection_and_rejects_active_stream(self):
        c = KindleConnector(config_for())
        with self.assertRaisesRegex(RuntimeError, 'Not connected'):
            c.prepare_streaming()
        c._ssh = ScriptedSSH()
        c._running = True
        with self.assertRaisesRegex(RuntimeError, 'Stop the previous stream'):
            c.prepare_streaming()
        self.assertIsNone(c.capabilities)
        self.assertEqual(c._ssh.commands, [])
        c.stop()

    def test_explicit_parser_used_without_mutating_default_parser(self):
        c = KindleConnector(config_for())
        parser = EventParser(arch_bits=64)
        payload = struct.pack('<QQHHi', 0, 0, 3, 0, 321) + struct.pack('<QQHHi', 0, 0, 0, 0, 0)
        channel = ScriptedChannel([payload])
        c._ssh = ScriptedSSH(channel)
        c._running = True
        c._ssh_read_loop(DEVICE, 'pen', parser)
        self.assertEqual(queued(c), [('pen', pen(x=321, in_range=False)),
                                    ('control', ControlCode.CTRL_DISCONNECT, 0)])
        self.assertEqual(c.parser.pen.x, 0)
        self.assertTrue(channel.closed)

    def test_cancel_during_read_drops_late_bytes_and_no_false_failure(self):
        for mode in ('ssh', 'tcp'):
            with self.subTest(mode=mode):
                c = KindleConnector(config_for())
                c._running = True
                c.on_failure = Mock()
                sock = ScriptedSocket() if mode == 'tcp' else ScriptedChannel()
                def recv(size):
                    c.request_stop()
                    return Digitizer().report(in_range=True, x=50)
                sock.recv = recv
                if mode == 'ssh':
                    c._ssh = ScriptedSSH(sock)
                    c._ssh_read_loop(DEVICE, 'pen')
                else:
                    with patch('kindle_tablet.connector.socket.socket', return_value=sock):
                        c._tcp_read_loop()
                self.assertTrue(sock.closed)
                self.assertEqual(queued(c), [])
                c.on_failure.assert_not_called()

    def test_cancel_during_publish_rejects_remainder(self):
        c = KindleConnector(config_for())
        c._running = True
        first, second = ('pen', pen(x=1)), ('pen', pen(x=2))
        def publish(item):
            original(item)
            c.request_stop()
        original = c._dispatch_queue.put_nowait
        with patch.object(c._dispatch_queue, 'put_nowait', side_effect=publish):
            self.assertFalse(c._publish_frames([first, second]))
        self.assertEqual(queued(c), [first])

    def test_tcp_in_band_disconnect_discards_following_reports(self):
        c = KindleConnector(config_for())
        d = Digitizer()
        wire = d.report(in_range=True, x=10) + struct.pack('<IIHHi', 0, 0, 255, 2, 0) + d.report(x=20)
        sock = ScriptedSocket([wire])
        c._running = True
        c.on_failure = Mock()
        with patch('kindle_tablet.connector.socket.socket', return_value=sock):
            c._tcp_read_loop()
        self.assertEqual(queued(c), [('pen', pen(x=10)), ('control', ControlCode.CTRL_DISCONNECT, 0)])
        self.assertTrue(sock.closed)
        c.on_failure.assert_called_once()

    def test_cancelled_tcp_reader_never_acquires_socket(self):
        c = KindleConnector(config_for())
        c.on_failure = Mock()
        with patch('kindle_tablet.connector.socket.socket') as factory:
            c._tcp_read_loop()
        factory.assert_not_called()
        c.on_failure.assert_not_called()
        self.assertEqual(queued(c), [])

    def test_socket_constructor_failure_notifies_once_without_retry(self):
        c = KindleConnector(config_for())
        c._running = True
        c.on_failure = Mock()
        with patch('kindle_tablet.connector.socket.socket', side_effect=OSError('no descriptors')) as factory:
            c._tcp_read_loop()
        factory.assert_called_once()
        c.on_failure.assert_called_once()
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_DISCONNECT, 0)])
        self.assertFalse(c._ready['pen'].is_set())

    def test_worker_cannot_join_itself_or_close_parent(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH()
        c._running = True
        # Execute on the actual current thread, listed as a worker.
        c._threads.append(threading.current_thread())
        try:
            with self.assertRaisesRegex(RuntimeError, 'cannot stop its own connector'):
                c.stop()
            self.assertTrue(c._running)
            self.assertFalse(c._ssh.closed)
            self.assertEqual(c._ssh.commands, [])
        finally:
            c._threads.clear()
            c.stop()

    def test_bad_or_missing_initial_rotation_does_not_disable_monitor(self):
        for initial in (b'not an angle\n', OSError('initial read failed')):
            with self.subTest(initial=initial):
                c = KindleConnector(config_for())
                channel = ScriptedChannel([b'90\n90\n0\n'])
                c._ssh = ScriptedSSH(channel, [initial])
                c._running = True
                c._rotation_monitor_loop()
                self.assertEqual(queued(c), [('control', ControlCode.CTRL_ROTATION, 90),
                                             ('control', ControlCode.CTRL_ROTATION, 0)])
                self.assertTrue(channel.closed)

    def test_cancelled_dispatch_dequeue_never_invokes_callbacks(self):
        c = KindleConnector(config_for(), Mock(), Mock())
        for item in [('pen', pen(x=1)), ('control', ControlCode.CTRL_SHORTCUT, 5)]:
            with self.subTest(item=item):
                c._running = True
                def get(*args, **kwargs):
                    c.request_stop()
                    return item
                with patch.object(c._dispatch_queue, 'get', side_effect=get):
                    self.assertFalse(c._dispatch_loop())
                c.on_pen.assert_not_called()
                c.on_control.assert_not_called()

    def test_dispatch_without_callbacks_accepts_terminal_marker(self):
        c = KindleConnector(config_for())
        c._dispatch_queue.put(('pen', pen(x=10)))
        c._dispatch_queue.put(('control', ControlCode.CTRL_DISCONNECT, 0))
        drain(c)
        self.assertEqual(queued(c), [])
        self.assertFalse(c._running)


class HandlerEdges(unittest.TestCase):
    def test_rotation_invalid_value_leaves_mapping_unchanged(self):
        h, r = handler_for()
        before = h.map_coords(100, 200)
        with self.assertLogs('kindle_tablet', level='WARNING'):
            h.on_control(ControlCode.CTRL_ROTATION, 270)
        self.assertEqual(h.map_coords(100, 200), before)
        h.on_control(999, 1)
        self.assertEqual(names(r), [])

    def test_backend_without_optional_shortcut_or_leave_methods(self):
        r = RecordingBackend()
        backend = types.SimpleNamespace(screen_width=r.screen_width, screen_height=r.screen_height,
                                        move=r.move, pen_down=r.pen_down, pen_up=r.pen_up,
                                        button_down=r.button_down, button_up=r.button_up)
        h = cli.TabletHandler(config_for(), backend)
        h.on_pen(pen(touching=True, pressure=500))
        h.on_pen(pen(in_range=False))
        h.on_pen(pen(touching=True, pressure=500))
        h.release_input()
        h.release_input()
        h.on_pen(pen())
        h.release_input()  # hover-only release must not inject pen_up
        with self.assertLogs('kindle_tablet', level='WARNING'):
            h.on_control(ControlCode.CTRL_SHORTCUT, 5)
        self.assertEqual(names(r), ['pen_down', 'pen_up', 'pen_down', 'pen_up', 'move'])


class CLIEdges(unittest.TestCase):
    def test_platform_selection_without_importing_native_modules(self):
        for platform, module, cls in [('darwin', 'input_macos', 'MacOSInput'),
                                      ('win32', 'input_windows', 'WindowsInput')]:
            with self.subTest(platform=platform):
                backend = Mock()
                fake = types.ModuleType('kindle_tablet.' + module)
                factory = Mock(return_value=backend)
                setattr(fake, cls, factory)
                with patch.dict(sys.modules, {fake.__name__: fake}), patch.object(sys, 'platform', platform):
                    self.assertIs(cli.create_input_backend(), backend)
                factory.assert_called_once_with()

    def test_remote_mode_without_connection_reports_false(self):
        c = KindleConnector(config_for())
        self.assertFalse(cli.setup_kindle_tablet_mode(c))
        self.assertFalse(cli.restore_kindle(c))

    def test_invalid_cli_curve_rejected_before_connection(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('sys.argv', ['kindle-tablet', '--config', str(Path(tmp)/'missing.json'), '--pressure-curve', '0']), \
             patch.object(cli, 'KindleConnector') as factory, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                cli.main()
        self.assertEqual(exc.exception.code, 2)
        factory.assert_not_called()

    def test_device_listing_failure_still_closes_connector(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('sys.argv', ['kindle-tablet', '--config', str(Path(tmp)/'missing.json'), '--list-devices']), \
             patch.object(cli, 'KindleConnector') as factory:
            c = factory.return_value
            c.detect_devices.side_effect = OSError('discovery failed')
            with self.assertLogs('kindle_tablet', level='ERROR'):
                with self.assertRaises(SystemExit) as exc:
                    cli.main()
            c.stop.assert_called_once()
            self.assertEqual(exc.exception.code, 1)

    def test_cli_waits_after_start_and_reports_cleanup_and_worker_failures(self):
        for cleanup_fails, worker_fails, persist in ((False, False, False), (False, False, True), (True, False, True), (False, True, True)):
            with self.subTest(cleanup_fails=cleanup_fails, worker_fails=worker_fails, persist=persist), \
                 tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'settings.json'
                session = Mock()
                session.start.return_value = True
                session.closed = not cleanup_fails
                session.failures.return_value = ['wire lost'] if worker_fails else []
                if cleanup_fails:
                    session.close.side_effect = TimeoutError('worker still alive')
                args = ['kindle-tablet', '--config', str(path), '-v'] + (['--save-config'] if persist else [])
                with patch('sys.argv', args), \
                     patch.object(cli, 'create_session', return_value=session), \
                     patch.object(cli.signal, 'signal'), patch.object(cli, 'save_config', wraps=cli.save_config) as save, \
                     contextlib.redirect_stdout(io.StringIO()) as out:
                    if cleanup_fails or worker_fails:
                        with self.assertLogs('kindle_tablet', level='ERROR'):
                            with self.assertRaises(SystemExit) as exc:
                                cli.main()
                        self.assertEqual(exc.exception.code, 1)
                    else:
                        cli.main()
                    session.wait.assert_called_once()
                    session.close.assert_called_once()
                    session.failures.assert_called_once()
                    self.assertEqual(save.call_count, 2 if persist else 0)
                    self.assertEqual(path.exists(), persist)
                    self.assertIn('cleanup incomplete' if cleanup_fails else 'Tablet stopped', out.getvalue())

    def test_module_entry_point_help_exits_without_io(self):
        was_enabled = gc.isenabled()
        try:
            with patch('sys.argv', ['kindle-tablet', '--help']), contextlib.redirect_stdout(io.StringIO()) as out, \
                 warnings.catch_warnings():
                warnings.filterwarnings('ignore', message=r".*found in sys.modules.*", category=RuntimeWarning)
                with self.assertRaises(SystemExit) as exc:
                    runpy.run_module('kindle_tablet.main', run_name='__main__')
            self.assertEqual(exc.exception.code, 0)
            self.assertIn('--list-devices', out.getvalue())
        finally:
            if was_enabled:
                gc.enable()
