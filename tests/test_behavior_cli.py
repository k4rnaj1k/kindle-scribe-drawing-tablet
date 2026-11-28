"""CLI orchestration tests. All external commands and OS input are intercepted."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kindle_tablet.connector import KindleConnector
from tests.behavior_support import ScriptedSSH, config_for
from kindle_tablet import main as cli


class CLIBehaviorTests(unittest.TestCase):
    def test_deployed_tablet_mode_and_restore(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[b'ok\n'])
        cli.setup_kindle_tablet_mode(c)
        cli.restore_kindle(c)
        commands = c._ssh.commands
        self.assertEqual(len(commands), 3)
        self.assertIn('test -x', commands[0])
        self.assertIn('tablet-mode.sh start', commands[1])
        self.assertIn('tablet-mode.sh stop', commands[2])
        self.assertIn('start lab126_gui', commands[2])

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

    @unittest.expectedFailure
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
