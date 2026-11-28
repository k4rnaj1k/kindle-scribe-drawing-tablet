"""Behavior of the actual parser, mapping, configuration and CLI handler."""
import random
import struct
import tempfile
import unittest
from dataclasses import FrozenInstanceError, fields
from pathlib import Path

from kindle_tablet.events import EventParser, ControlCode, PenFrame
from tests.behavior_support import config_for, handler_for, names, pen
from tests.kindle_stub import Digitizer, fragments
from kindle_tablet.main import load_config, save_config


def state(parser):
    p = parser.pen
    return (p.x, p.y, p.pressure, p.tilt_x, p.tilt_y, p.distance,
            p.in_range, p.touching, p.button1, p.button2, p.eraser)


class ParserBehaviorTests(unittest.TestCase):
    def test_fields_and_tool_transitions(self):
        d, parser = Digitizer(), EventParser()
        reports = [
            ({'in_range': True, 'x': 12, 'y': 34, 'distance': 9},
             (12, 34, 0, 0, 0, 9, True, False, False, False, False)),
            ({'touching': True, 'pressure': 321, 'distance': 0,
              'tilt_x': -18, 'tilt_y': 22, 'button1': True, 'button2': True},
             (12, 34, 321, -18, 22, 0, True, True, True, True, False)),
            ({'touching': False, 'pressure': 0, 'button1': False,
              'button2': False, 'eraser': True},
             (12, 34, 0, -18, 22, 0, True, False, False, False, True)),
            ({'eraser': False, 'in_range': False},
             (12, 34, 0, -18, 22, 0, False, False, False, False, False)),
        ]
        for changes, expected in reports:
            with self.subTest(changes=changes):
                self.assertEqual(len(parser.feed(d.report(**changes))), 1)
                self.assertEqual(state(parser), expected)

    def test_no_publication_before_syn_report(self):
        parser = EventParser()
        data = Digitizer().report(in_range=True, x=12)
        self.assertEqual(parser.feed(data[:-16]), [])
        self.assertEqual(parser.feed(data[-16:-1]), [])
        self.assertEqual(len(parser.feed(data[-1:])), 1)
        self.assertEqual(parser.feed(b''), [])

    def test_empty_sync_and_unknown_codes_do_not_emit(self):
        parser = EventParser()
        raw = b''.join(struct.pack('<IIHHi', 0, 0, kind, code, value)
                       for kind, code, value in [(3, 0xffff, 5), (1, 0xffff, 1),
                                                  (2, 0, 5), (0, 0, 0)])
        self.assertEqual(parser.feed(raw), [])
        self.assertEqual(state(parser), state(EventParser()))

    def test_control_record(self):
        parser = EventParser()
        data = struct.pack('<IIHHi', 0, 0, 0xff, 3, 5)
        self.assertEqual(parser.feed(data[:13]), [])
        self.assertEqual(parser.feed(data[13:]), [('control', 3, 5)])

    def test_64_bit_wire_layout(self):
        parser = EventParser(arch_bits=64)
        raw = b''.join(struct.pack('<QQHHi', 2**33, 999, kind, code, value)
                       for kind, code, value in [(1, 0x140, 1), (3, 0, 42), (0, 0, 0)])
        self.assertEqual(parser.event_size, 24)
        self.assertEqual(parser.feed(raw[:25]), [])
        self.assertEqual(len(parser.feed(raw[25:])), 1)
        self.assertEqual(parser.pen.x, 42)
        self.assertTrue(parser.pen.in_range)

    def test_every_single_split_preserves_notification_count_and_final_state(self):
        raw = b''.join(Digitizer().stroke(steps=3))
        expected = EventParser()
        frames = expected.feed(raw)
        count = len(frames)
        self.assertEqual(count, 7)
        for split in range(len(raw) + 1):
            with self.subTest(split=split):
                parser = EventParser()
                actual = parser.feed(raw[:split]) + parser.feed(raw[split:])
                self.assertEqual(len(actual), count)
                self.assertEqual(actual, frames)
                self.assertEqual(state(parser), state(expected))

    def test_seeded_random_chunking_preserves_framing(self):
        raw = b''.join(Digitizer().stroke(steps=20))
        reference = EventParser()
        frames = reference.feed(raw)
        count = len(frames)
        rng = random.Random(271828)
        for trial in range(100):
            with self.subTest(trial=trial):
                parser = EventParser()
                actual = []
                for chunk in fragments(raw, [rng.randint(1, 101) for _ in range(12)]):
                    actual.extend(parser.feed(chunk))
                self.assertEqual(len(actual), count)
                self.assertEqual(actual, frames)
                self.assertEqual(state(parser), state(reference))

    def test_batched_snapshots_capture_all_fields_and_are_immutable(self):
        d, parser = Digitizer(), EventParser()
        raw, expected = [], []
        for changes in [dict(in_range=True, x=12, y=34, distance=9),
                        dict(touching=True, pressure=321, distance=0,
                             tilt_x=-18, tilt_y=22, button1=True, button2=True),
                        dict(touching=False, pressure=0, eraser=True,
                             button1=False, button2=False),
                        dict(eraser=False, in_range=False)]:
            raw.append(d.report(**changes))
            expected.append(PenFrame(**{f.name: getattr(d.state, f.name)
                                        for f in fields(PenFrame)}))
        emitted = parser.feed(b''.join(raw))
        self.assertEqual(emitted, [('pen', frame) for frame in expected])
        with self.assertRaises(FrozenInstanceError):
            emitted[0][1].x = 99
        parser.feed(d.report(in_range=True, x=88))
        self.assertEqual(emitted, [('pen', frame) for frame in expected])
        self.assertIsNot(emitted[0][1], emitted[1][1])

    def test_64_bit_batched_reports_and_interleaved_control(self):
        parser = EventParser(arch_bits=64)
        wire = b''.join(struct.pack('<QQHHi', 2**33, 999, kind, code, value)
                        for kind, code, value in [(1, 0x140, 1), (3, 0, 42), (0, 0, 0),
                                                   (0xff, 1, 90), (3, 0, 77), (0, 0, 0)])
        self.assertEqual(parser.feed(wire), [('pen', PenFrame(x=42, in_range=True)),
                                             ('control', 1, 90),
                                             ('pen', PenFrame(x=77, in_range=True))])

    def test_truncated_record_is_buffered_until_complete(self):
        parser = EventParser()
        raw = Digitizer().report(in_range=True, x=900)
        self.assertEqual(parser.feed(raw[:15]), [])
        self.assertEqual(state(parser), state(EventParser()))
        self.assertEqual(len(parser.feed(raw[15:])), 1)
        self.assertEqual(parser.pen.x, 900)


class HandlerBehaviorTests(unittest.TestCase):
    def test_center_and_equal_axis_scale(self):
        h, _ = handler_for()
        w, ht = h.config.tablet.kindle_max_x, h.config.tablet.kindle_max_y
        x, y = h.map_coords(w / 2, ht / 2)
        self.assertAlmostEqual(x, 960)
        self.assertAlmostEqual(y, 540)
        ox, oy = h.map_coords(0, 0)
        self.assertAlmostEqual(h.map_coords(100, 0)[0] - ox,
                               h.map_coords(0, 100)[1] - oy)
        self.assertAlmostEqual(oy, 0)

    def test_wide_digitizer_fits_screen_width(self):
        cfg = config_for()
        cfg.tablet.kindle_max_x, cfg.tablet.kindle_max_y = 4000, 1000
        h, _ = handler_for(cfg)
        self.assertEqual(h.map_coords(0, 0), (0, 300))
        self.assertEqual(h.map_coords(4000, 1000), (1920, 780))

    def test_screen_subregion(self):
        cfg = config_for()
        cfg.tablet.screen_region = (.25, .25, .5, .5)
        h, _ = handler_for(cfg)
        w, ht = cfg.tablet.kindle_max_x, cfg.tablet.kindle_max_y
        x, y = h.map_coords(w / 2, ht / 2)
        self.assertAlmostEqual(x, 960)
        self.assertAlmostEqual(y, 540)
        self.assertAlmostEqual(h.map_coords(0, 0)[1], 270)
        self.assertAlmostEqual(h.map_coords(w, ht)[1], 810)

    def test_rotation_and_return_to_portrait(self):
        h, _ = handler_for()
        w, ht = h.config.tablet.kindle_max_x, h.config.tablet.kindle_max_y
        original = h.map_coords(0, 0)
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        a, b = h.map_coords(0, 0), h.map_coords(w, ht)
        self.assertLess(a[0], b[0])
        self.assertGreater(a[1], b[1])
        self.assertAlmostEqual((a[0] + b[0]) / 2, 960)
        self.assertAlmostEqual((a[1] + b[1]) / 2, 540)
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        self.assertEqual(h.map_coords(0, 0), a)
        h.on_control(ControlCode.CTRL_ROTATION, 0)
        self.assertEqual(h.map_coords(0, 0), original)

    def test_pressure_curve_floor_and_negative_values(self):
        h, _ = handler_for()
        self.assertEqual(h.map_pressure(-1), 0)
        self.assertEqual(h.map_pressure(0), 0)
        self.assertEqual(h.map_pressure(0, True), .05)
        self.assertAlmostEqual(h.map_pressure(2048), (2048 / 4095)**.7)
        self.assertEqual(h.map_pressure(4095), 1)
        self.assertEqual(h.map_tilt(-90), -1)
        self.assertEqual(h.map_tilt(90), 1)

    def test_hover_stroke_and_eraser(self):
        h, r = handler_for()
        for p in [pen(x=100), pen(x=100, touching=True, pressure=500),
                  pen(x=200, touching=True, pressure=900), pen(x=200),
                  pen(x=200, eraser=True), pen(x=200, eraser=True, touching=True,
                                               pressure=1000), pen(x=200, eraser=True),
                  pen(in_range=False, x=200)]:
            h.on_pen(p)
        self.assertEqual(names(r), ['move', 'pen_down', 'move', 'pen_up', 'move',
                                    'pen_down', 'pen_up', 'pen_leave'])
        self.assertFalse(r.calls[1].args[-1])
        self.assertTrue(r.calls[5].args[-1])
        self.assertGreater(r.calls[2].args[2], r.calls[1].args[2])

    def test_button_is_edge_triggered_and_released_on_leave(self):
        h, r = handler_for()
        for p in [pen(button1=True), pen(x=50, button1=True), pen(),
                  pen(button1=True), pen(in_range=False)]:
            h.on_pen(p)
        self.assertEqual([n for n in names(r) if n.startswith('button')],
                         ['button_down', 'button_up', 'button_down', 'button_up'])
        self.assertEqual(names(r)[-1], 'pen_leave')

    def test_disabled_tilt(self):
        cfg = config_for()
        cfg.tablet.enable_tilt = False
        h, r = handler_for(cfg)
        h.on_pen(pen(tilt_x=-45, tilt_y=90))
        self.assertEqual(r.calls[0].args[3:5], (0, 0))

    def test_all_six_shortcuts_and_repeat(self):
        h, r = handler_for()
        for shortcut in [1, 2, 3, 4, 5, 6, 1]:
            h.on_control(ControlCode.CTRL_SHORTCUT, shortcut)
        self.assertEqual([c.args for c in r.calls], [(i,) for i in [1,2,3,4,5,6,1]])
        self.assertEqual(names(r), ['shortcut'] * 7)

    @unittest.expectedFailure
    def test_bug_pressure_is_bounded_above(self):
        h, _ = handler_for()
        self.assertLessEqual(h.map_pressure(8190), 1)

    @unittest.expectedFailure
    def test_bug_tilt_is_bounded(self):
        h, _ = handler_for()
        self.assertTrue(all(-1 <= h.map_tilt(x) <= 1 for x in [-180, 180]))

    @unittest.expectedFailure
    def test_bug_rotation_rotates_tilt_with_position(self):
        h, r = handler_for()
        h.on_control(ControlCode.CTRL_ROTATION, 90)
        h.on_pen(pen(tilt_x=-45, tilt_y=18))
        self.assertEqual(r.calls[-1].args[3:5], (.2, .5))

    @unittest.expectedFailure
    def test_bug_disconnect_releases_active_input(self):
        h, r = handler_for()
        h.on_pen(pen(touching=True, pressure=800, button1=True))
        h.on_control(ControlCode.CTRL_DISCONNECT, 0)
        self.assertIn('button_up', names(r))
        self.assertTrue({'pen_up', 'pen_leave'}.intersection(names(r)))


class ConfigBehaviorTests(unittest.TestCase):
    def test_missing_config_returns_independent_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'missing.json'
            a, b = load_config(path), load_config(path)
            a.kindle.host = '127.0.0.1'
            self.assertNotEqual(a.kindle.host, b.kindle.host)
            self.assertFalse(path.exists())

    def test_roundtrip_supported_settings(self):
        cfg = config_for()
        cfg.tablet.pressure_curve = 1.4
        cfg.tablet.enable_tilt = False
        cfg.tablet.screen_region = (.1, .2, .3, .4)
        cfg.pen_device = '/dev/input/event9'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'nested' / 'config.json'
            save_config(cfg, path)
            loaded = load_config(path)
        self.assertEqual(loaded.kindle, cfg.kindle)
        self.assertEqual(tuple(loaded.tablet.screen_region), cfg.tablet.screen_region)
        self.assertEqual(loaded.tablet.pressure_curve, 1.4)
        self.assertFalse(loaded.tablet.enable_tilt)
        self.assertEqual(loaded.pen_device, cfg.pen_device)

    @unittest.expectedFailure
    def test_bug_pressure_floor_survives_config_roundtrip(self):
        cfg = config_for()
        cfg.tablet.pressure_floor = .23
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            save_config(cfg, path)
            loaded = load_config(path)
        self.assertEqual(loaded.tablet.pressure_floor, .23)
