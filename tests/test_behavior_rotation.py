"""Orientation source selection, stream framing and four-way calibration."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kindle_tablet.calibration import Calibration, DeviceCapabilities
from kindle_tablet.connector import (KindleConnector, ROTATION_PROBE,
                                     NATIVE_ROTATION_READ, NATIVE_ROTATION_MONITOR,
                                     KOREADER_ROTATION_MONITOR)
from kindle_tablet.events import ControlCode
from kindle_tablet.main import _TABLET_MODE_PROBE, setup_kindle_tablet_mode
from tests.behavior_support import (config_for, handler_for, pen, queued,
                                    ScriptedChannel, ScriptedSSH)


class RotationTests(unittest.TestCase):
    def test_four_orientations_fit_screen_and_rotate_corners_and_tilt(self):
        cfg = config_for()
        caps = DeviceCapabilities.from_config(cfg.tablet, {
            'x': (10, 310), 'y': (20, 420)})
        # Portrait 810 x 1080; landscape 1440 x 1080 on a 1920 x 1080 screen.
        corners = [(10, 20), (310, 20), (310, 420), (10, 420)]
        expected = {
            0: [(555, 0), (1365, 0), (1365, 1080), (555, 1080)],
            90: [(240, 1080), (240, 0), (1680, 0), (1680, 1080)],
            180: [(1365, 1080), (555, 1080), (555, 0), (1365, 0)],
            270: [(1680, 0), (1680, 1080), (240, 1080), (240, 0)],
        }
        tilts = {0: (.5, -.25), 90: (-.25, -.5),
                 180: (-.5, .25), 270: (.25, .5)}
        h, backend = handler_for(cfg, caps)
        for angle in expected:
            with self.subTest(angle=angle):
                h.on_control(ControlCode.CTRL_ROTATION, angle)
                for raw, mapped in zip(corners, expected[angle]):
                    for got, want in zip(h.map_coords(*raw), mapped):
                        self.assertAlmostEqual(got, want)
                self.assertEqual(h.map_coords(160, 220), (960, 540))
                h.on_pen(pen(tilt_x=45, tilt_y=-22.5))
                self.assertEqual(backend.calls[-1].args[3:5], tilts[angle])
                self.assertAlmostEqual(h._calibration.height * h._calibration.scale, 1080)

    def test_landscape_fits_narrow_region_without_stretching(self):
        cfg = config_for()
        cfg.tablet.screen_region = (.25, .1, .5, .8)
        caps = DeviceCapabilities.from_config(cfg.tablet, {'x': (0, 300), 'y': (0, 400)})
        for angle in (90, 270):
            cal = Calibration.build(cfg.tablet, caps, 1920, 1080, angle)
            self.assertEqual(cal.scale, 2.4)
            self.assertEqual((cal.width, cal.height), (400, 300))
            self.assertAlmostEqual(cal.offset_x, 480)
            self.assertAlmostEqual(cal.offset_y, 180)
            self.assertAlmostEqual(cal.map_coords(150, 200)[0], 960)
            self.assertAlmostEqual(cal.map_coords(150, 200)[1], 540)

    def test_koreader_initial_and_fragmented_updates_reverse_direction(self):
        c = KindleConnector(config_for())
        channel = ScriptedChannel([b'270\n9', b'0\n90\n180\n', b'bad\n45\n\n0\n'])
        c._ssh = ScriptedSSH(channel, [b'koreader:270\n'])
        c._running = True
        c._rotation_monitor_loop()
        self.assertEqual(c._ssh.commands, [ROTATION_PROBE])
        self.assertEqual(channel.commands, [KOREADER_ROTATION_MONITOR])
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_ROTATION, a)
                                     for a in (90, 270, 180, 0)])
        self.assertTrue(channel.closed)

    def test_native_updates_keep_direction_and_support_all_angles(self):
        c = KindleConnector(config_for())
        channel = ScriptedChannel([b'90\n180\n270\n0\n'])
        c._ssh = ScriptedSSH(channel, [b'90\n'])
        c._running = True
        c._rotation_monitor_loop()
        self.assertEqual(channel.commands, [NATIVE_ROTATION_MONITOR])
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_ROTATION, a)
                                     for a in (90, 180, 270, 0)])

    def test_explicit_native_mode_and_tcp_bypass_koreader_probe(self):
        for mode, native in [('ssh', True), ('tcp', False)]:
            cfg = config_for()
            cfg.mode = mode
            c = KindleConnector(cfg, native_rotation=native)
            c._ssh = ScriptedSSH(responses=[b'90\n'])
            c._running = True
            self.assertEqual(c._initial_rotation(), (False, 90))
            self.assertEqual(c._ssh.commands, [NATIVE_ROTATION_READ])

    def test_initial_angle_enqueued_before_pen_worker_starts(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[b'koreader:270\n'])
        c._running = True
        with patch('kindle_tablet.connector.threading.Thread') as thread:
            started = []
            def start():
                started.append(tuple(c._dispatch_queue.queue))
            thread.return_value.start.side_effect = start
            c._start_ssh_streaming()
        self.assertEqual(len(started), 3)
        self.assertTrue(all(items == (('control', ControlCode.CTRL_ROTATION, 90),)
                            for items in started))

    def test_probe_and_snapshot_loop_against_real_shell_files(self):
        # Exercise shell semantics on disposable files, not Kindle storage.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch_file = root / 'patch.lua'
            ko = root / 'ko'
            native = root / 'native'
            native.write_text('0\n90\n')
            def local(command):
                for old, new in [('/mnt/us/koreader/patches/2-tablet-rotation.lua', patch_file),
                                 ('/tmp/koreader-rotation', ko), ('/tmp/tablet-rotation', native)]:
                    command = command.replace(old, str(new))
                return command
            def probe(native_active=False):
                prefix = 'pidof() { return ' + ('0' if native_active else '1') + '; }; '
                return subprocess.check_output(['sh', '-c', prefix + local(ROTATION_PROBE)])
            self.assertEqual(probe(), b'90\n')
            patch_file.touch()
            self.assertEqual(probe(), b'90\n')
            ko.write_text('270\n')
            self.assertEqual(probe(), b'koreader:270\n')
            self.assertEqual(probe(True), b'90\n')
            # Replace the state (not append), then remove the patch to stop.
            command = local(KOREADER_ROTATION_MONITOR)
            # Substitute sleep to simulate state changes deterministically.
            prefix = (f'n=0; sleep() {{ n=$((n+1)); case "$n" in '
                      f'1) printf "0\\n" > {ko} ;; '
                      f'2) rm {ko} ;; 3) rm {patch_file} ;; esac; }}; ')
            self.assertEqual(subprocess.check_output(['sh', '-c', prefix + command], timeout=5),
                             b'270\n0\n\n')

    def test_clear_screen_seed_uses_native_monitor_and_preserves_direction(self):
        c = KindleConnector(config_for(), native_rotation=True)
        channel = ScriptedChannel([b'90\n0\n'])
        # The setup probe has already seeded the native file. Its initial read
        # returns the translated angle; subsequent native events are unchanged.
        c._ssh = ScriptedSSH(channel, [b'rotation:90\n'])
        with patch('time.sleep'):
            self.assertTrue(setup_kindle_tablet_mode(c))
        self.assertEqual(c._ssh.commands[0], _TABLET_MODE_PROBE)
        self.assertIn('stop lab126_gui', c._ssh.commands[1])
        c._ssh.responses.append(b'90\n')
        c._running = True
        c._rotation_monitor_loop()
        self.assertEqual(c._ssh.commands[-1], NATIVE_ROTATION_READ)
        self.assertEqual(channel.commands, [NATIVE_ROTATION_MONITOR])
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_ROTATION, a)
                                     for a in (90, 0)])

    def test_clear_screen_probe_seeds_only_manual_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, patch_file, ko, native = (root / name for name in
                                                ('launcher', 'patch.lua', 'ko', 'native'))
            command = _TABLET_MODE_PROBE
            for old, new in [('/mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh', launcher),
                             ('/mnt/us/koreader/patches/2-tablet-rotation.lua', patch_file),
                             ('/tmp/koreader-rotation', ko), ('/tmp/tablet-rotation', native)]:
                command = command.replace(old, str(new))

            def probe(native_active=False):
                prefix = 'pidof() { return ' + ('0' if native_active else '1') + '; }; '
                return subprocess.check_output(['sh', '-c', prefix + command], timeout=5)

            native.write_text('180\n')
            self.assertEqual(probe(), b'')
            self.assertEqual(native.read_text(), '180\n')
            patch_file.touch()
            self.assertEqual(probe(), b'')
            self.assertEqual(native.read_text(), '180\n')
            for raw, expected in [(0, 0), (90, 270), (180, 180), (270, 90)]:
                with self.subTest(raw=raw):
                    ko.write_text(f'{raw}\n')
                    self.assertEqual(probe(), f'rotation:{expected}\n'.encode())
                    self.assertEqual(native.read_text(), f'{expected}\n')
            for invalid in ('', '45\n', 'bad\n', '0\n90\n'):
                ko.write_text(invalid)
                self.assertEqual(probe(), b'')
                self.assertEqual(native.read_text(), '90\n')
            ko.write_text('0\n')
            self.assertEqual(probe(native_active=True), b'')
            self.assertEqual(native.read_text(), '90\n')
            launcher.touch()
            launcher.chmod(0o755)
            self.assertEqual(probe(), b'ok\n')
            self.assertEqual(native.read_text(), '90\n')
            launcher.unlink()
            patch_file.unlink()
            self.assertEqual(probe(), b'')
            self.assertEqual(native.read_text(), '90\n')
