"""Maintenance uses a separate, authenticated SSH scope without native input."""
import io
import unittest
from unittest.mock import patch

from kindle_tablet.config import KindleConfig
from kindle_tablet import koreader_patch as rotation


class RotationPatchTests(unittest.TestCase):
    def setUp(self):
        self.cfg = KindleConfig(host='127.0.0.1', port=2222, password='test-only')
        factory = patch.object(rotation.paramiko, 'SSHClient')
        self.addCleanup(factory.stop)
        self.client = factory.start().return_value
        policy = patch.object(rotation.paramiko, 'RejectPolicy')
        self.addCleanup(policy.stop)
        self.policy = policy.start().return_value
        self.transport = self.client.get_transport.return_value
        self.channel = self.transport.open_session.return_value.__enter__.return_value
        self.channel.makefile.return_value = io.BytesIO(b'Rotation patch installed.\n')
        self.channel.recv_exit_status.return_value = 0

    def test_install_uses_config_and_verified_host_key(self):
        self.assertEqual(rotation.change_rotation_patch(self.cfg, True), 'Rotation patch installed.')
        self.client.load_system_host_keys.assert_called_once_with()
        self.client.set_missing_host_key_policy.assert_called_once_with(self.policy)
        self.client.connect.assert_called_once_with(hostname='127.0.0.1', port=2222,
            username='root', password='test-only', timeout=10,
            banner_timeout=10, auth_timeout=10, channel_timeout=10)
        self.channel.set_combine_stderr.assert_called_once_with(True)
        self.channel.exec_command.assert_called_once_with(rotation._INSTALL)
        self.assertIn(rotation.LUA_SOURCE, rotation._INSTALL)
        self.client.close.assert_called_once_with()
        self.transport.open_session.return_value.__exit__.assert_called_once()

    def test_remove_uses_explicit_key_and_remote_remove(self):
        self.cfg.key_path = '/test-only/key'
        self.cfg.port = 1234
        self.cfg.username = 'custom'
        self.channel.makefile.return_value = io.BytesIO(b'Removed.\n')
        self.assertEqual(rotation.change_rotation_patch(self.cfg, False), 'Removed.')
        kwargs = self.client.connect.call_args.kwargs
        self.assertEqual(kwargs['key_filename'], '/test-only/key')
        self.assertNotIn('password', kwargs)
        self.assertEqual(kwargs['port'], 1234)
        self.assertEqual(kwargs['username'], 'custom')
        self.channel.exec_command.assert_called_once_with(rotation._REMOVE)
        self.assertNotIn(rotation.LUA_SOURCE, rotation._REMOVE)
        self.client.close.assert_called_once_with()

    def test_conflicting_patch_reports_remote_error_and_closes(self):
        self.channel.makefile.return_value = io.BytesIO(b'A different patch already exists.\n')
        self.channel.recv_exit_status.return_value = 1
        with self.assertRaisesRegex(RuntimeError, 'different patch'):
            rotation.change_rotation_patch(self.cfg, True)
        self.client.close.assert_called_once_with()
        self.transport.open_session.return_value.__exit__.assert_called_once()

    def test_auth_failure_does_not_execute_remote_commands(self):
        self.client.connect.side_effect = RuntimeError('Authentication failed')
        with self.assertRaisesRegex(RuntimeError, 'Authentication failed'):
            rotation.change_rotation_patch(self.cfg, True)
        self.client.get_transport.assert_not_called()
        self.client.close.assert_called_once_with()

    def test_command_failure_releases_resources(self):
        self.channel.exec_command.side_effect = OSError('Connection lost')
        with self.assertRaisesRegex(OSError, 'Connection lost'):
            rotation.change_rotation_patch(self.cfg, False)
        self.transport.open_session.return_value.__exit__.assert_called_once()
        self.client.close.assert_called_once_with()

    def test_invalid_settings_do_not_connect(self):
        self.cfg.port = 0
        with self.assertRaises(ValueError):
            rotation.change_rotation_patch(self.cfg, True)
        self.client.connect.assert_not_called()

    def test_no_exit_status_is_failure(self):
        self.channel.makefile.return_value = io.BytesIO(b'')
        self.channel.recv_exit_status.return_value = -1
        with self.assertRaisesRegex(RuntimeError, 'exit -1'):
            rotation.change_rotation_patch(self.cfg, False)
        self.client.close.assert_called_once_with()

    def test_missing_transport_is_failure(self):
        self.client.get_transport.return_value = None
        with self.assertRaisesRegex(RuntimeError, 'transport'):
            rotation.change_rotation_patch(self.cfg, True)
        self.client.close.assert_called_once_with()

    def test_empty_success_message_gets_default(self):
        self.channel.makefile.return_value = io.BytesIO(b'')
        self.assertEqual(rotation.change_rotation_patch(self.cfg, False), 'Rotation patch removed.')
