"""Configuration and calibration boundaries; no GUI, OS backend or network."""
import json
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from kindle_tablet.calibration import Calibration, DeviceCapabilities
from kindle_tablet.config import Config, load_config, save_config
from kindle_tablet.connector import KindleConnector
from kindle_tablet.events import ControlCode
from tests.behavior_support import config_for, handler_for, pen, ScriptedSSH
from tests.kindle_stub import DEVICE


class PersistenceTests(unittest.TestCase):
    def test_all_declared_settings_roundtrip(self):
        cfg = Config()
        cfg.kindle.host = 'example.invalid'
        cfg.kindle.port = 2229
        cfg.kindle.username = 'tester'
        cfg.kindle.password = 'test-only'
        cfg.kindle.key_path = '/test/key'
        cfg.kindle.stream_port = 8239
        cfg.tablet.kindle_max_x = 101
        cfg.tablet.kindle_max_y = 202
        cfg.tablet.kindle_max_pressure = 303
        cfg.tablet.kindle_max_tilt = 45
        cfg.tablet.screen_region = (.1, .2, .3, .4)
        cfg.tablet.pressure_curve = 1.2
        cfg.tablet.pressure_floor = .25
        cfg.tablet.enable_tilt = False
        cfg.mode = 'tcp'
        cfg.pen_device = '/dev/input/event9'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            save_config(cfg, path)
            self.assertEqual(load_config(path), cfg)
            data = json.loads(path.read_text())
            self.assertEqual(set(data), set(vars(cfg)))
            self.assertEqual(set(data['tablet']), set(vars(cfg.tablet)))
            self.assertEqual(set(data['kindle']), set(vars(cfg.kindle)))

    def test_old_config_defaults_and_region_tuple(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text('{"tablet":{"screen_region":[0,0,1,1]}}')
            self.assertEqual(load_config(path), Config())

    def test_failed_write_preserves_original_and_removes_temporary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            cfg = Config()
            save_config(cfg, path)
            before = path.read_bytes()
            cfg.tablet.pressure_floor = .45
            with patch('kindle_tablet.config.os.replace', side_effect=OSError('injected failure')):
                with self.assertRaises(OSError):
                    save_config(cfg, path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_invalid_calibration_rejected_at_load_save_and_handler(self):
        invalid = [('kindle_max_x', 0), ('kindle_max_y', -1),
                   ('kindle_max_pressure', False), ('kindle_max_tilt', 1.5),
                   ('pressure_curve', 0), ('pressure_curve', float('nan')),
                   ('pressure_curve', 'soft'), ('pressure_floor', -0.1),
                   ('pressure_floor', 1.1), ('pressure_floor', float('inf')),
                   ('enable_tilt', 1), ('screen_region', [0, 0, 1]),
                   ('screen_region', [0, 0, 0, 1]), ('screen_region', [0, 0, 1, 2]),
                   ('screen_region', [-.1, 0, 1, 1]), ('screen_region', [0, 0, float('nan'), 1])]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            for name, value in invalid:
                with self.subTest(name=name, value=value):
                    cfg = Config()
                    setattr(cfg.tablet, name, value)
                    path.write_text(json.dumps({'tablet': {name: value}}))
                    before = path.read_bytes()
                    with self.assertRaises(ValueError):
                        load_config(path)
                    with self.assertRaises(ValueError):
                        save_config(cfg, path)
                    self.assertEqual(path.read_bytes(), before)
                    with self.assertRaises(ValueError):
                        handler_for(cfg)


class CalibrationTests(unittest.TestCase):
    def test_nonzero_axis_origins_clamp_and_preserve_proportions(self):
        cfg = Config()
        caps = DeviceCapabilities.from_config(cfg.tablet, {'x': (10, 1010), 'y': (20, 2020)})
        h, _ = handler_for(cfg, caps)
        self.assertEqual(h.map_coords(10, 20), (690, 0))
        self.assertEqual(h.map_coords(1010, 2020), (1230, 1080))
        self.assertEqual(h.map_coords(-100, 3000), (690, 1080))
        self.assertEqual(h.map_coords(510, 1020), (960, 540))
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        self.assertEqual(h.map_coords(10, 20), (0, 1020))
        self.assertEqual(h.map_coords(1010, 2020), (1920, 60))
        self.assertEqual(h.map_coords(510, 1020), (960, 540))

    def test_pressure_with_nonzero_min_and_curve_floor_bounds(self):
        cfg = Config()
        cfg.tablet.pressure_curve = 2
        cfg.tablet.pressure_floor = .2
        caps = DeviceCapabilities.from_config(cfg.tablet, {'pressure': (100, 500)})
        h, _ = handler_for(cfg, caps)
        self.assertEqual([h.map_pressure(n) for n in (-5, 100, 300, 500, 1000)],
                         [0, 0, .25, 1, 1])
        self.assertEqual(h.map_pressure(100, True), .2)
        self.assertEqual(h.map_pressure(300, True), .25)
        self.assertEqual(h.map_pressure(1000, True), 1)

    def test_asymmetric_tilt_ranges_and_rotation(self):
        cfg = Config()
        caps = DeviceCapabilities.from_config(cfg.tablet, {'tilt_x': (-40, 80), 'tilt_y': (-60, 30)})
        h, r = handler_for(cfg, caps)
        for raw, expected in [((-100, 100), (-1, 1)), ((40, -30), (.5, -.5)), ((0, 0), (0, 0))]:
            h.on_pen(pen(tilt_x=raw[0], tilt_y=raw[1]))
            self.assertEqual(r.calls[-1].args[3:5], expected)
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        h.on_pen(pen(tilt_x=40, tilt_y=-30, touching=True))
        self.assertEqual(r.calls[-1].args[3:5], (-.5, -.5))
        h.on_control(ControlCode.CTRL_ROTATION, 0)
        h.on_pen(pen(tilt_x=40, tilt_y=-30, touching=True))
        self.assertEqual(r.calls[-1].args[3:5], (.5, -.5))

    def test_invalid_reported_ranges_fall_back_independently(self):
        cfg = Config()
        caps = DeviceCapabilities.from_config(cfg.tablet, {
            'x': (9, 9), 'y': (20, 100), 'pressure': (-10, 100),
            'tilt_x': (0, 90), 'tilt_y': (-50, 60)})
        self.assertEqual(caps.x, (0, 15725))
        self.assertEqual(caps.y, (20, 100))
        self.assertEqual(caps.pressure, (0, 4095))
        self.assertEqual(caps.tilt_x, (-90, 90))
        self.assertEqual(caps.tilt_y, (-50, 60))
        with self.assertRaises(FrozenInstanceError):
            caps.x = (0, 100)

    def test_rotation_does_not_change_persisted_configuration(self):
        cfg = Config()
        original = Config()
        h, _ = handler_for(cfg)
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        rotated = h.map_coords(0, 0)
        with self.assertLogs('kindle_tablet', level='WARNING'):
            h.on_control(ControlCode.CTRL_ROTATION, 45)
        self.assertEqual(h.map_coords(0, 0), rotated)
        self.assertEqual(cfg, original)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            save_config(cfg, path)
            self.assertEqual(load_config(path), original)

    def test_invalid_display_geometry_and_rotation_rejected(self):
        cfg = Config()
        caps = DeviceCapabilities.from_config(cfg.tablet)
        for width, height, rotation in [(0, 100, 0), (100, float('inf'), 0), (100, 100, 45)]:
            with self.subTest(width=width, height=height, rotation=rotation):
                with self.assertRaises(ValueError):
                    Calibration.build(cfg.tablet, caps, width, height, rotation)

    def test_discovery_not_persisted_and_rediscovered_on_reconnect(self):
        cfg = config_for()
        c = KindleConnector(cfg)
        c._ssh = ScriptedSSH(responses=[b'event2:Wacom Pen\n', b'00:10:8000\n'])
        first = c.prepare_streaming()
        self.assertEqual(c.pen_device, DEVICE)
        self.assertEqual(first.x, (10, 8000))
        self.assertEqual(cfg.pen_device, '')
        self.assertEqual(cfg.tablet.kindle_max_x, 15725)
        c.stop()
        self.assertIsNone(c.capabilities)
        self.assertEqual(c.pen_device, '')
        c._ssh = ScriptedSSH(responses=[b'event7:Wacom Pen\n', b'00:0:5000\n'])
        second = c.prepare_streaming()
        self.assertEqual(c.pen_device, '/dev/input/event7')
        self.assertEqual(second.x, (0, 5000))
        self.assertEqual(cfg.pen_device, '')
        c.stop()
