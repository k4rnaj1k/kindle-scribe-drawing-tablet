"""Screen-mode integration and remote file protocol, without Kindle hardware."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from kindle_tablet import main as cli
from kindle_tablet import koreader_screen as screen
from kindle_tablet.connector import KindleConnector
from kindle_tablet.session import TabletSession
from tests.behavior_support import ScriptedSSH, config_for


class ScreenPatchTests(unittest.TestCase):
    def test_installer_uses_shared_transport_and_separate_patch(self):
        with patch.object(screen, '_change_patch') as change:
            for install in (True, False):
                screen.change_screen_patch(config_for().kindle, install)
                _, flag, install_command, remove_command, name = change.call_args.args
                self.assertEqual(flag, install)
                self.assertEqual(name, 'Screen')
                self.assertIn(screen.LUA_SOURCE, install_command)
                self.assertIn(screen.PATCH_PATH, remove_command)
                self.assertNotIn('2-tablet-rotation.lua', remove_command)

    def test_install_is_idempotent_and_remove_leaves_rotation_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ko = root / 'koreader'
            ko.mkdir()
            rotation = ko / 'patches' / '2-tablet-rotation.lua'
            def run(command):
                command = (command.replace(screen.PATCH_PATH, str(ko / 'patches/2-tablet-screen.lua'))
                           .replace('/mnt/us/koreader', str(ko))
                           .replace(screen.REQUEST_PATH, str(root / 'request'))
                           .replace(screen.ACK_PATH, str(root / 'ack'))
                           .replace(screen.READY_PATH, str(root / 'ready')))
                return subprocess.run(['sh', '-c', command], capture_output=True, timeout=5)
            self.assertEqual(run(screen._INSTALL).returncode, 0)
            installed = ko / 'patches/2-tablet-screen.lua'
            self.assertEqual(installed.read_text(), screen.LUA_SOURCE
                             .replace(screen.PATCH_PATH, str(installed))
                             .replace(screen.REQUEST_PATH, str(root / 'request'))
                             .replace(screen.ACK_PATH, str(root / 'ack'))
                           .replace(screen.READY_PATH, str(root / 'ready')))
            self.assertEqual(run(screen._INSTALL).returncode, 0)
            installed.write_text('different')
            self.assertNotEqual(run(screen._INSTALL).returncode, 0)
            self.assertEqual(installed.read_text(), 'different')
            rotation.write_text('rotation')
            (root / 'request').touch()
            (root / 'ready').touch()
            self.assertEqual(run(screen._REMOVE).returncode, 0)
            self.assertFalse(installed.exists())
            self.assertFalse((root / 'request').exists())
            self.assertFalse((root / 'ready').exists())
            self.assertEqual(rotation.read_text(), 'rotation')

    def test_overlay_setup_and_restore_never_touch_framework(self):
        c = KindleConnector(config_for(), native_rotation=True)
        c._ssh = ScriptedSSH(responses=[b'koreader-screen\n'])
        with patch.object(cli, 'ScreenLease') as factory:
            self.assertTrue(cli.setup_kindle_tablet_mode(c))
            self.assertFalse(c._native_rotation)
            factory.return_value.start.assert_called_once_with(c._ssh)
            self.assertTrue(cli.restore_kindle(c))
            factory.return_value.stop.assert_called_once_with(c._ssh)
        self.assertEqual(c._ssh.commands, [cli._TABLET_MODE_PROBE])

    def test_overlay_activation_failure_still_uses_overlay_cleanup(self):
        c = KindleConnector(config_for(), native_rotation=True)
        c._ssh = ScriptedSSH(responses=[b'koreader-screen\n'])
        with patch.object(cli, 'ScreenLease') as factory:
            factory.return_value.start.side_effect = RuntimeError('No acknowledgement')
            with self.assertLogs('kindle_tablet', level='WARNING'):
                self.assertFalse(cli.setup_kindle_tablet_mode(c))
            self.assertTrue(cli.restore_kindle(c))
            factory.return_value.stop.assert_called_once_with(c._ssh)
        self.assertEqual(len(c._ssh.commands), 1)

    def test_native_precedence_over_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, lua = root / 'native', root / 'screen.lua'
            probe = cli._TABLET_MODE_PROBE.replace('/mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh', str(launcher)).replace(screen.PATCH_PATH, str(lua))
            lua.touch()
            prefix = 'pidof() { return 1; }; '
            self.assertEqual(subprocess.check_output(['sh', '-c', prefix + probe]), b'koreader-screen\n')
            launcher.touch(); launcher.chmod(0o700)
            self.assertEqual(subprocess.check_output(['sh', '-c', prefix + probe]), b'ok\n')

    def test_lease_protocol_start_renew_stop_and_wrong_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            request, ack = root / 'request', root / 'ack'
            token = 'a' * 32
            generation = 'c' * 32
            ready, uptime = root / 'ready', root / 'uptime'
            uptime.write_text('1000.00 0.00\n')
            def run(action, owner=token, simulate=False):
                cmd = screen._command(owner, action).replace(screen.REQUEST_PATH, str(request)).replace(screen.ACK_PATH, str(ack)).replace(screen.READY_PATH, str(ready)).replace('/proc/uptime', str(uptime))
                # Simulate the UI loop once at the remote shell's sleep boundary.
                prefix = ''
                if simulate:
                    prefix += f'sleep() {{ if [ -f {request} ]; then cut -d " " -f1 {request} > {ack}; else rm -f {ack}; fi; }}; '
                return subprocess.run(['sh', '-c', prefix + cmd], capture_output=True, timeout=6)
            self.assertNotEqual(run('start').returncode, 0)
            self.assertFalse(request.exists())
            ready.write_text('bad\n')
            self.assertNotEqual(run('start').returncode, 0)
            self.assertFalse(request.exists())
            ready.write_text(generation + '\n')
            self.assertEqual(run('start', simulate=True).returncode, 0)
            self.assertEqual(request.read_text(), f'{token} {generation} 1030\n')
            self.assertEqual(ack.read_text().strip(), token)
            self.assertNotEqual(run('start', owner='b'*32).returncode, 0)
            self.assertNotEqual(run('renew', owner='b'*32).returncode, 0)
            self.assertEqual(run('stop', owner='b'*32).returncode, 0)
            self.assertTrue(request.exists())
            self.assertEqual(run('renew').returncode, 0)
            ready.write_text('d' * 32 + '\n')
            self.assertNotEqual(run('renew').returncode, 0)
            ready.write_text(generation + '\n')
            request.write_text(f'{token} {generation} 999\n')
            self.assertNotEqual(run('renew').returncode, 0)
            self.assertEqual(run('stop', simulate=True).returncode, 0)
            self.assertFalse(request.exists()); self.assertFalse(ack.exists())

    def test_lease_requires_remote_success_and_closes_channel(self):
        ssh = MagicMock()
        scope = ssh.get_transport.return_value.open_session.return_value
        channel = scope.__enter__.return_value
        channel.recv_ready.return_value = False
        channel.exit_status_ready.return_value = True
        channel.recv_exit_status.return_value = 0
        lease = screen.ScreenLease()
        lease.start(ssh)
        lease.renew(ssh)
        lease.stop(ssh)
        self.assertEqual(scope.__exit__.call_count, 3)
        channel.recv_exit_status.return_value = 1
        with self.assertRaisesRegex(RuntimeError, 'renew failed'):
            lease.renew(ssh)
        self.assertEqual(scope.__exit__.call_count, 4)

    def test_owner_heartbeat_failure_requests_stop(self):
        c = Mock()
        beat = Mock(side_effect=OSError('lost'))
        session = TabletSession(config_for(), c, Mock(), Mock(), Mock(), Mock(),
                                heartbeat=beat, heartbeat_interval=0)
        session.start()
        session.wait()
        beat.assert_called_once_with()
        self.assertEqual(session.failures(), ['Tablet screen heartbeat failed: lost'])
        session.close()
        c.stop.assert_called_once_with()

    def test_heartbeat_not_called_after_stop(self):
        c = Mock()
        beat = Mock()
        session = TabletSession(config_for(), c, Mock(), Mock(), Mock(), Mock(),
                                heartbeat=beat, heartbeat_interval=0)
        session.start(); session.request_stop(); session.wait(); session.close()
        beat.assert_not_called()
