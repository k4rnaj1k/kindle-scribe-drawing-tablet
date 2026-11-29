"""CLI orchestration tests. All external commands and OS input are intercepted."""
import tempfile
import subprocess
import shlex
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kindle_tablet.connector import KindleConnector
from tests.behavior_support import ScriptedSSH, config_for
from kindle_tablet import main as cli


class CLIBehaviorTests(unittest.TestCase):
    def test_deployed_tablet_mode_and_restore(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[b'ok\n'])
        cli.setup_kindle_tablet_mode(c)
        # A completed command must carry a successful remote exit status.
        channel = Mock()
        channel.exit_status_ready.return_value = True
        channel.recv_exit_status.return_value = 0
        original = c._ssh.exec_command

        def exec_command(command, timeout=None):
            stdin, stdout, stderr = original(command, timeout)
            stdout.channel = channel
            return stdin, stdout, stderr

        c._ssh.exec_command = exec_command
        self.assertTrue(cli.restore_kindle(c))
        channel.close.assert_called_once()
        commands = c._ssh.commands
        self.assertEqual(len(commands), 3)
        self.assertIn('test -x', commands[0])
        self.assertIn('tablet-mode.sh start', commands[1])
        self.assertIn('tablet-mode.sh stop', commands[2])
        self.assertIn('start lab126_gui', commands[2])

    def test_restore_waits_for_completion_before_closing_channel(self):
        c = KindleConnector(config_for())
        c._ssh = Mock()
        channel = Mock()
        c._ssh.exec_command.return_value = (None, Mock(channel=channel), None)
        channel.exit_status_ready.side_effect = [False, False, True]
        channel.recv_exit_status.return_value = 0
        with patch.object(cli.time, 'sleep') as sleep:
            self.assertTrue(cli.restore_kindle(c))
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual([call[0] for call in channel.method_calls],
                         ['exit_status_ready', 'exit_status_ready', 'exit_status_ready',
                          'recv_exit_status', 'close'])
        self.assertEqual(c._ssh.exec_command.call_args.kwargs['timeout'], cli._RESTORE_TIMEOUT)
        c._ssh.close.assert_not_called()  # only the session owner closes SSH

    def test_restore_nonzero_or_missing_remote_exit_is_failure(self):
        for status in (1, 2, 3, -1):
            with self.subTest(status=status):
                c = KindleConnector(config_for())
                c._ssh = Mock()
                channel = Mock()
                c._ssh.exec_command.return_value = (None, Mock(channel=channel), None)
                channel.exit_status_ready.return_value = True
                channel.recv_exit_status.return_value = status
                with self.assertLogs('kindle_tablet', level='WARNING'):
                    self.assertFalse(cli.restore_kindle(c))
                channel.close.assert_called_once()

    def test_restore_timeout_closes_channel_without_blocking_on_exit_status(self):
        c = KindleConnector(config_for())
        c._ssh = Mock()
        channel = Mock()
        c._ssh.exec_command.return_value = (None, Mock(channel=channel), None)
        channel.exit_status_ready.return_value = False
        with patch.object(cli.time, 'monotonic', side_effect=[0, cli._RESTORE_TIMEOUT]), \
             self.assertLogs('kindle_tablet', level='WARNING'):
            self.assertFalse(cli.restore_kindle(c))
        channel.recv_exit_status.assert_not_called()
        channel.close.assert_called_once()

    def test_restore_shell_handles_missing_extension_and_failed_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            native = Path(tmp) / 'tablet-mode.sh'
            trace = Path(tmp) / 'trace'
            command = cli._RESTORE_COMMAND.replace(
                '/mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh', shlex.quote(str(native)))
            for installed, native_status, start_status, running, pillow_status, expected in (
                (False, 0, 0, False, 0, 0),
                (True, 0, 1, True, 0, 0),
                (True, 1, 0, False, 0, 1),
                (False, 0, 1, False, 0, 2),
                (False, 0, 0, False, 1, 3),
            ):
                with self.subTest(installed=installed, expected=expected):
                    trace.write_text('')
                    if installed:
                        native.write_text(f'#!/bin/sh\necho native >> {shlex.quote(str(trace))}\nexit {native_status}\n')
                        native.chmod(0o700)
                    elif native.exists():
                        native.unlink()
                    prefix = (f'start() {{ echo start >> {shlex.quote(str(trace))}; return {start_status}; }}; '
                              f'status() {{ echo "{ "start/running" if running else "stop/waiting" }"; }}; '
                              f'lipc-set-prop() {{ echo pillow >> {shlex.quote(str(trace))}; return {pillow_status}; }}; ')
                    # POSIX shells may reject hyphens in function names. Use a
                    # local stub name for the LIPC command in this test only.
                    result = subprocess.run(['sh', '-c', (prefix + command).replace('lipc-set-prop', 'lipc_stub')],
                                            capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(trace.read_text().splitlines(),
                                     (['native'] if installed else []) + ['start', 'pillow'])

    def test_manual_tablet_mode_fallback(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[b''])
        with patch('time.sleep'):
            cli.setup_kindle_tablet_mode(c)
        commands = '\n'.join(c._ssh.commands)
        self.assertIn('stop lab126_gui', commands)
        self.assertIn('disableEnablePillow disable', commands)
        self.assertIn('eips -c', commands)

    def test_cli_overrides_saved_and_list_devices(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.json'
            args = ['kindle-tablet', '--host', '127.0.0.1', '--port', '2229',
                    '--user', 'root', '--password', 'test-only', '--mode', 'ssh',
                    '--pressure-curve', '1.2', '--pen-device', '/dev/input/event8',
                    '--config', str(path), '--save-config', '--list-devices']
            with patch('sys.argv', args), patch.object(cli, 'KindleConnector') as factory, \
                 patch.object(cli, 'create_input_backend') as backend, patch('builtins.print'):
                factory.return_value.detect_devices.return_value = {'event8': 'Wacom'}
                cli.main()
                factory.return_value.connect.assert_called_once()
                factory.return_value.stop.assert_called_once()
                backend.assert_not_called()
            cfg = cli.load_config(path)
        self.assertEqual(cfg.kindle.host, '127.0.0.1')
        self.assertEqual(cfg.kindle.port, 2229)
        self.assertEqual(cfg.tablet.pressure_curve, 1.2)
        self.assertEqual(cfg.pen_device, '/dev/input/event8')

    def test_cli_connection_failure_exits_nonzero_without_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = ['kindle-tablet', '--host', '127.0.0.1', '--config',
                    str(Path(tmp) / 'missing.json')]
            with patch('sys.argv', args), patch.object(cli, 'KindleConnector') as factory, \
                 patch.object(cli, 'create_input_backend') as backend:
                factory.return_value.connect.side_effect = OSError('simulated failure')
                with self.assertRaises(SystemExit) as result:
                    cli.main()
                self.assertEqual(result.exception.code, 1)
                backend.assert_not_called()

    def test_bug_backend_initialization_failure_restores_tablet_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = ['kindle-tablet', '--host', '127.0.0.1', '--clear-screen',
                    '--config', str(Path(tmp) / 'missing.json')]
            with patch('sys.argv', args), patch.object(cli, 'KindleConnector') as factory, \
                 patch.object(cli, 'create_input_backend', side_effect=RuntimeError('no backend')), \
                 patch.object(cli, 'setup_kindle_tablet_mode') as setup, \
                 patch.object(cli, 'restore_kindle') as restore:
                with self.assertRaises(SystemExit):
                    cli.main()
                factory.return_value.stop.assert_called_once()
                # It is equally safe to initialize the backend before touching
                # the remote UI, or to restore it before closing SSH.
                self.assertTrue(not setup.called or restore.called)
