"""Deterministic failure injection, without a physical Kindle or OS injection."""
import io
import json
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kindle_tablet import main as cli
from kindle_tablet.connector import KindleConnector
from tests.behavior_support import (ScriptedChannel, ScriptedSSH, config_for,
                                    join_workers, queued, run_reader)
from tests.kindle_stub import Digitizer, KindleStub, DEVICE, ROTATION_COMMAND
from tests.recording_backend import RecordingBackend
from tests.run_behavior import BaselineResult, BaselineRunner


class MonitorLifecycleTests(unittest.TestCase):
    def verify_open_failure(self, method):
        c = KindleConnector(config_for())
        c._running = True
        c._ssh = ScriptedSSH()
        c._ssh.open_session = Mock(side_effect=ConnectionResetError('injected open failure'))
        escaped = None
        try:
            getattr(c, method)()
        except ConnectionResetError as exc:
            escaped = exc
        finally:
            c.stop()
        self.assertIsNone(escaped, 'channel initialization error escaped worker')

    @unittest.expectedFailure
    def test_bug_rotation_monitor_open_failure_is_contained(self):
        self.verify_open_failure('_rotation_monitor_loop')

    @unittest.expectedFailure
    def test_bug_shortcut_monitor_open_failure_is_contained(self):
        self.verify_open_failure('_shortcut_monitor_loop')

    @unittest.expectedFailure
    def test_bug_pen_reader_open_failure_is_contained(self):
        c = KindleConnector(config_for())
        c._running = True
        c._ssh = ScriptedSSH()
        c._ssh.open_session = Mock(side_effect=ConnectionResetError('injected open failure'))
        escaped = None
        try:
            c._ssh_read_loop(DEVICE, 'pen')
        except ConnectionResetError as exc:
            escaped = exc
        finally:
            c.stop()
        self.assertIsNone(escaped, 'pen channel initialization error escaped worker')

    @unittest.expectedFailure
    def test_bug_monitor_exec_failure_closes_open_channel(self):
        channel = ScriptedChannel()
        channel.exec_command = Mock(side_effect=ConnectionResetError('injected exec failure'))
        c = KindleConnector(config_for())
        c._running = True
        c._ssh = ScriptedSSH(channel)
        escaped = None
        try:
            c._shortcut_monitor_loop()
        except ConnectionResetError as exc:
            escaped = exc
        # Check before stop() closes the fake SSH transport and masks a leak.
        closed = channel.closed
        c.stop()
        self.assertTrue(closed and escaped is None,
                        f'channel closed={closed}, escaped={escaped!r}')

    @unittest.expectedFailure
    def test_bug_stop_while_monitor_opening_does_not_publish_stale_channel(self):
        c = KindleConnector(config_for())
        channel = ScriptedChannel()
        opening = threading.Event()
        allow_open = threading.Event()
        ssh = ScriptedSSH(channel)
        c._ssh = ssh
        c._running = True
        errors = []

        def open_session():
            opening.set()
            if not allow_open.wait(2):
                raise RuntimeError('test failed to release open gate')
            return channel

        original_exec = ssh.exec_command
        def exec_command(command):
            if 'pkill' in command:
                # stop() has set _running=False and checked monitor channels.
                allow_open.set()
            return original_exec(command)

        def monitor():
            try:
                c._shortcut_monitor_loop()
            except Exception as exc:
                errors.append(exc)

        ssh.open_session = open_session
        ssh.exec_command = exec_command
        worker = threading.Thread(target=monitor, name='test-gated-monitor', daemon=True)
        c._threads.append(worker)
        worker.start()
        try:
            if not opening.wait(2):
                raise RuntimeError('monitor did not reach open gate')
            c.stop()
            stale_channel = c._shortcut_channel
        finally:
            allow_open.set()
            join_workers([worker])
            c.stop()
        if errors:
            raise RuntimeError(f'worker raised unexpectedly: {errors}')
        # The shutdown must leave no active channel or reference to one.
        self.assertIsNone(stale_channel)
        self.assertTrue(channel.closed)

    @unittest.expectedFailure
    def test_bug_reused_connector_does_not_keep_partial_wire_record(self):
        old = Digitizer().report(in_range=True, x=321)
        c = run_reader([old[:7]])
        c.stop()
        fresh = Digitizer().report(in_range=True, x=1234)
        # Reuse the connector after stop; fake the SSH connection but exercise
        # the actual start_streaming initialization (without starting threads).
        c._ssh = ScriptedSSH(responses=[b'event2:Wacom Pen\n', b''])
        with patch('kindle_tablet.connector.threading.Thread'):
            c.start_streaming()
        c = run_reader([fresh], c)
        result = [(item[1].x, item[1].in_range) for item in queued(c) if item[0] == 'pen']
        c.stop()
        self.assertEqual(result, [(1234, True)])

    def test_monitor_read_errors_close_channels(self):
        for method in ('_rotation_monitor_loop', '_shortcut_monitor_loop'):
            with self.subTest(method=method):
                channel = ScriptedChannel([OSError('injected recv failure')])
                c = KindleConnector(config_for())
                c._ssh = ScriptedSSH(channel)
                c._running = True
                getattr(c, method)()
                self.assertTrue(channel.closed)
                c.stop()


class EmulatorCleanupTests(unittest.TestCase):
    def test_peer_close_error_does_not_escape(self):
        stub = KindleStub()
        channel = Mock()
        channel.closed = True
        channel.close.side_effect = EOFError('peer already closed')
        stub._execute(channel, 'cat ' + DEVICE)
        self.assertFalse(stub._ready.is_set())
        self.assertIsNone(stub._outbox)
        self.assertFalse(stub.errors)

    def test_monitor_close_error_clears_subscription(self):
        stub = KindleStub()
        channel = Mock()
        channel.closed = True
        channel.close.side_effect = EOFError('peer already closed')
        stub._execute(channel, ROTATION_COMMAND)
        self.assertFalse(stub._monitor_ready['rotation'].is_set())
        self.assertFalse(stub._monitors)
        self.assertFalse(stub.errors)


class RunnerTests(unittest.TestCase):
    def test_thread_crash_is_not_hidden_by_expected_failure(self):
        class Scenario(unittest.TestCase):
            @unittest.expectedFailure
            def runTest(self):
                def crash():
                    raise RuntimeError('synthetic background crash')
                t = threading.Thread(target=crash, name='synthetic-crash')
                t.start()
                join_workers([t])
                self.fail('intentional expected assertion')
        stream = io.StringIO()
        original = threading.excepthook
        result = BaselineRunner(stream=stream, resultclass=BaselineResult).run(Scenario())
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(len(result.expectedFailures), 1)
        self.assertEqual(len(result.thread_errors), 1)
        self.assertIn('synthetic background crash', stream.getvalue())
        self.assertIn('BACKGROUND THREAD ERROR', stream.getvalue())
        self.assertIs(threading.excepthook, original)

    def test_clean_thread_is_not_a_failure(self):
        class Scenario(unittest.TestCase):
            def runTest(self):
                t = threading.Thread(target=lambda: None)
                t.start()
                join_workers([t])
        result = BaselineRunner(stream=io.StringIO(), resultclass=BaselineResult).run(Scenario())
        self.assertTrue(result.wasSuccessful())


class CLIAdditionalTests(unittest.TestCase):
    def run_cli(self, fail_start=False, clear=True):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.json'
            args = ['kindle-tablet', '--host', '127.0.0.1', '--config', str(path),
                    '--key', '/test-only/key', '--save-config']
            if clear:
                args.append('--clear-screen')
            hooks = {}
            order = []
            with patch('sys.argv', args), patch.object(cli, 'KindleConnector') as factory, \
                 patch.object(cli, 'create_input_backend', return_value=RecordingBackend()), \
                 patch.object(cli, 'setup_kindle_tablet_mode', side_effect=lambda _: order.append('setup')), \
                 patch.object(cli, 'restore_kindle', side_effect=lambda _: order.append('restore')), \
                 patch.object(cli.signal, 'signal', side_effect=lambda sig, fn: hooks.update({sig: fn})), \
                 patch('builtins.print'):
                c = factory.return_value
                def start():
                    order.append('start')
                    if fail_start:
                        raise OSError('injected startup failure')
                    hooks[cli.signal.SIGINT](cli.signal.SIGINT, None)
                c.start_streaming.side_effect = start
                c.stop.side_effect = lambda: order.append('stop')
                cli.main()
                c.connect.assert_called_once()
                c.stop.assert_called_once()
                self.assertTrue(callable(c.on_pen))
                self.assertTrue(callable(c.on_control))
            self.assertEqual(cli.load_config(path).kindle.key_path, '/test-only/key')
        return order

    def test_signal_shutdown_restores_before_stop(self):
        self.assertEqual(self.run_cli(), ['setup', 'start', 'restore', 'stop'])

    def test_stream_start_error_still_restores(self):
        self.assertEqual(self.run_cli(fail_start=True), ['setup', 'start', 'restore', 'stop'])

    def test_no_clear_screen_does_not_modify_ui(self):
        self.assertEqual(self.run_cli(clear=False), ['start', 'stop'])

    def test_malformed_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'invalid.json'
            path.write_text('{invalid')
            with self.assertRaises(json.JSONDecodeError):
                cli.load_config(path)

    def test_remote_restore_failure_is_contained(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[OSError('injected remote error')])
        with self.assertLogs('kindle_tablet', level='WARNING'):
            cli.restore_kindle(c)
        with self.assertLogs('kindle_tablet', level='WARNING'):
            c._ssh.responses.append(OSError('injected remote error'))
            cli.setup_kindle_tablet_mode(c)

    def test_unsupported_host_backend_rejected(self):
        with patch.object(cli.sys, 'platform', 'test-unsupported'):
            with self.assertRaisesRegex(RuntimeError, 'Unsupported platform'):
                cli.create_input_backend()


class ConnectorAdditionalTests(unittest.TestCase):
    def test_connection_authentication_options(self):
        # The real connection constructor is never permitted to contact a host.
        for kind in ('password', 'explicit-key', 'default-key', 'no-key'):
            with self.subTest(kind=kind):
                cfg = config_for()
                cfg.kindle.password = 'test-only' if kind == 'password' else ''
                cfg.kindle.key_path = '/test-only/private-key' if kind == 'explicit-key' else ''
                c = KindleConnector(cfg)
                with patch('kindle_tablet.connector.paramiko.SSHClient', create=True) as factory, \
                     patch('kindle_tablet.connector.paramiko.AutoAddPolicy', create=True), \
                     patch('kindle_tablet.connector.Path.home', return_value=Path('/test-only/home')), \
                     patch('kindle_tablet.connector.Path.exists', return_value=kind == 'default-key'):
                    c.connect()
                    kwargs = factory.return_value.connect.call_args.kwargs
                    self.assertEqual(kwargs['hostname'], '127.0.0.1')
                    self.assertEqual(kwargs['port'], cfg.kindle.port)
                    self.assertEqual(kwargs['username'], cfg.kindle.username)
                    if kind == 'password':
                        self.assertEqual(kwargs['password'], 'test-only')
                        self.assertNotIn('key_filename', kwargs)
                    elif kind in ('explicit-key', 'default-key'):
                        self.assertEqual(kwargs['key_filename'], '/test-only/private-key' if kind == 'explicit-key' else '/test-only/home/.ssh/id_rsa')
                        self.assertNotIn('password', kwargs)
                    else:
                        self.assertNotIn('password', kwargs)
                        self.assertNotIn('key_filename', kwargs)
                    factory.return_value.get_transport.return_value.sock.setsockopt.assert_called_once()
                    c.stop()
                    factory.return_value.close.assert_called_once()

    def test_nagle_setup_failure_does_not_abort_connection(self):
        c = KindleConnector(config_for())
        with patch('kindle_tablet.connector.paramiko.SSHClient', create=True) as factory, \
             patch('kindle_tablet.connector.paramiko.AutoAddPolicy', create=True):
            factory.return_value.get_transport.return_value.sock.setsockopt.side_effect = OSError('unsupported')
            with self.assertLogs('kindle_tablet.connector', level='WARNING') as logs:
                c.connect()
            self.assertTrue(any('TCP_NODELAY' in line for line in logs.output))
            c.stop()

    def test_tcp_start_and_stop_commands(self):
        c = KindleConnector(config_for())
        c.config.mode = 'tcp'
        c.config.pen_device = DEVICE
        ssh = ScriptedSSH()
        c._ssh = ssh
        with patch('kindle_tablet.connector.threading.Thread') as thread, \
             patch('kindle_tablet.connector.time.sleep'):
            c.start_streaming()
            self.assertEqual(thread.call_count, 4)
            self.assertTrue(c._running)
            self.assertIn('tablet-daemon', ' '.join(ssh.commands))
            self.assertIn(DEVICE, ' '.join(ssh.commands))
            c.stop()
        self.assertTrue(any("pkill -f 'tablet-daemon'" in cmd for cmd in ssh.commands))
        self.assertTrue(ssh.closed)
        self.assertFalse(c._threads)

    def test_monitor_initial_rotation_survives_tail_duplicates(self):
        values = []
        c = KindleConnector(config_for(), on_control=lambda code, value: values.append(value))
        c._ssh = ScriptedSSH(ScriptedChannel([b'90\n0\n']), [b'90\n'])
        c._running = True
        c._rotation_monitor_loop()
        from tests.behavior_support import drain
        drain(c)
        self.assertEqual(values, [90, 0])
        c.stop()

    def test_stop_continues_after_remote_cleanup_errors(self):
        c = KindleConnector(config_for())
        c.config.mode = 'tcp'
        ssh = ScriptedSSH(responses=[OSError('tail cleanup'), OSError('daemon cleanup')])
        ssh.close = Mock(side_effect=OSError('transport already gone'))
        channel = ScriptedChannel()
        channel.close = Mock(side_effect=OSError('channel already gone'))
        c._ssh = ssh
        c._rotation_channel = channel
        c._running = True
        c.stop()
        self.assertIsNone(c._ssh)
        self.assertIsNone(c._rotation_channel)
        self.assertFalse(c._running)
        self.assertEqual(len(ssh.commands), 2)

    def test_tcp_reader_error_releases_socket(self):
        from tests.test_behavior_connector import ScriptedSocket
        c = KindleConnector(config_for())
        sock = ScriptedSocket([Digitizer().report(in_range=True, x=100), OSError('wire lost')])
        c._running = True
        with patch('kindle_tablet.connector.socket.socket', return_value=sock):
            c._tcp_read_loop()
        self.assertTrue(sock.closed)
        self.assertEqual([i[1].x for i in queued(c) if i[0] == 'pen'], [100])

    def test_reader_diagnostics_do_not_change_delivery(self):
        import itertools
        from tests.test_behavior_connector import ScriptedSocket
        d = Digitizer()
        reports = [d.report(in_range=True, x=1), d.report(x=2), d.report(x=3)]
        # Synthetic clock exercises diagnostics without spending seconds asleep.
        for mode in ('ssh', 'tcp'):
            with self.subTest(mode=mode):
                clock = itertools.count(1, 1.1)
                with self.assertLogs('kindle_tablet.connector', level='DEBUG') as logs, \
                     patch('kindle_tablet.connector.time.monotonic', side_effect=lambda: next(clock)):
                    if mode == 'ssh':
                        c = run_reader(reports)
                    else:
                        c = KindleConnector(config_for())
                        c._running = True
                        with patch('kindle_tablet.connector.socket.socket', return_value=ScriptedSocket(reports)):
                            c._tcp_read_loop()
                self.assertEqual([i[1].x for i in queued(c) if i[0] == 'pen'], [1, 2, 3])
                self.assertTrue(any('max_gap=' in line for line in logs.output))

    def test_dispatch_diagnostics_preserve_output(self):
        import itertools
        from tests.behavior_support import drain, pen
        seen = []
        c = KindleConnector(config_for(), lambda p: seen.append(p.x),
                            lambda code, value: seen.append(value))
        # One isolated report verifies diagnostics without depending on the
        # separately tested contact coalescing behavior.
        c._dispatch_queue.put(('pen', pen(x=42)))
        clock = itertools.count(1, 1.1)
        with self.assertLogs('kindle_tablet.connector', level='DEBUG') as logs, \
             patch('kindle_tablet.connector.time.monotonic', side_effect=lambda: next(clock)):
            drain(c)
        self.assertEqual(seen, [42])
        self.assertTrue(any('dispatch:' in line for line in logs.output))
