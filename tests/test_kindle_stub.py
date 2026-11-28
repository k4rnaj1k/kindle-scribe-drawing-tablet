"""Tests for the independent simulator and the unmodified desktop pipeline."""
import gc
import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.kindle_stub import (CAPS, DEVICE, HOST, PASSWORD, USER, Digitizer,
                               KindleStub, fragments, route_command)
from tests.recording_backend import RecordingBackend


def decode(data):
    return list(struct.iter_unpack('<IIHHi', data))


class SimulatorTests(unittest.TestCase):
    def test_wire_format_and_timestamps(self):
        digitizer = Digitizer(period_us=1_000_001)
        self.assertEqual(decode(digitizer.report(in_range=True, x=12)), [
            (0, 0, 1, 0x140, 1), (0, 0, 3, 0, 12), (0, 0, 0, 0, 0)])
        self.assertEqual(decode(digitizer.report(touching=True, pressure=500)), [
            (1, 1, 3, 0x18, 500), (1, 1, 1, 0x14a, 1), (1, 1, 0, 0, 0)])

    def test_tool_change_and_buttons(self):
        d = Digitizer()
        d.report(in_range=True, button1=True)
        self.assertEqual([r[2:] for r in decode(d.report(eraser=True, button1=False, button2=True))],
                         [(1, 0x140, 0), (1, 0x141, 1), (1, 0x14b, 0),
                          (1, 0x14c, 1), (0, 0, 0)])

    def test_stroke_releases_contact_and_proximity(self):
        d = Digitizer()
        reports = list(d.stroke(steps=3))
        self.assertEqual(len(reports), 7)
        self.assertTrue(all(decode(report)[-1][2:] == (0, 0, 0) for report in reports))
        self.assertFalse(d.state.touching)
        self.assertFalse(d.state.in_range)
        self.assertEqual(d.state.pressure, 0)

    def test_invalid_state_does_not_mutate_generator(self):
        d = Digitizer()
        for changes in ({'pressure': 9000}, {'touching': True}, {'pressure': 1}):
            with self.assertRaises(ValueError):
                d.report(**changes)
        self.assertEqual(d.timestamp_us, 0)
        self.assertFalse(d.state.touching)

    def test_fragmentation_preserves_bytes(self):
        data = b''.join(Digitizer().stroke())
        chunks = list(fragments(data, (1, 7, 19)))
        self.assertEqual(b''.join(chunks), data)
        self.assertEqual(list(map(len, chunks[:3])), [1, 7, 19])
        with self.assertRaises(ValueError):
            list(fragments(data, (0,)))

    def test_command_routing_never_executes_shell(self):
        self.assertEqual(route_command('cat ' + DEVICE), (True, b'', 0))
        self.assertEqual(route_command('cat ' + DEVICE + '; echo oops')[2], 127)
        self.assertEqual(route_command('rm -rf /')[2], 127)
        caps = route_command('for axis in 00 01 18 1a 1b; do '
                             'absfile="/sys/class/input/event2/device/abs_${axis}"; done')
        self.assertEqual(caps, (False, b'00:0:15725\n01:0:20966\n18:0:4095\n'
                                      b'1a:-90:90\n1b:-90:90\n', 0))

    def test_recording_receiver(self):
        receiver = RecordingBackend()
        receiver.pen_down(2, 3, .5, -.1, .2, False)
        receiver.pen_up(2, 3)
        calls = receiver.wait_for_count(2)
        self.assertEqual([c.name for c in calls], ['pen_down', 'pen_up'])
        self.assertEqual(calls[0].args, (2, 3, .5, -.1, .2, False))
        self.assertLessEqual(calls[0].time_ns, calls[1].time_ns)


@unittest.skipUnless(importlib.util.find_spec('paramiko'), 'install Paramiko to run SSH tests')
class PipelineTests(unittest.TestCase):
    def test_real_cli_discovers_devices(self):
        with KindleStub() as stub, tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([
                sys.executable, '-m', 'kindle_tablet.main', '--host', HOST,
                '--port', str(stub.port), '--user', USER, '--password', PASSWORD,
                '--config', str(Path(tmp) / 'absent.json'), '--mode', 'ssh', '--list-devices',
            ], capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(DEVICE, result.stdout)
            self.assertIn('Wacom Digitizer', result.stdout)
        self.assertFalse(stub.errors, stub.errors)

    def test_paced_stroke_through_production_handler(self):
        from kindle_tablet.config import Config
        from kindle_tablet.connector import KindleConnector
        # main.py disables GC at import time. Restore the test process setting.
        gc_enabled = gc.isenabled()
        try:
            from kindle_tablet.main import TabletHandler
        finally:
            if gc_enabled:
                gc.enable()
        with KindleStub() as stub:
            config = Config()
            config.kindle.host = HOST
            config.kindle.port = stub.port
            config.kindle.username = USER
            config.kindle.password = PASSWORD
            config.mode = 'ssh'
            receiver = RecordingBackend()
            connector = KindleConnector(config)
            try:
                connector.connect()
                self.assertEqual(connector.auto_detect_pen_device(), DEVICE)
                self.assertEqual(connector.read_device_caps(DEVICE)['pressure'], CAPS['18'])
                handler = TabletHandler(config, receiver, connector.prepare_streaming())
                connector.on_pen, connector.on_control = handler.on_pen, handler.on_control
                connector.start_streaming()
                from tests.behavior_support import wait_for_session
                wait_for_session(stub, connector)
                reports = list(Digitizer().stroke(steps=3))
                # Wait for each report to reach the receiver. This establishes
                # a smoke baseline, deliberately not a batching regression test.
                for i, report in enumerate(reports, 1):
                    stub.send(report, chunk_sizes=(1, 7, 19))
                    receiver.wait_for_count(i)
                calls = receiver.calls
                self.assertEqual([c.name for c in calls], [
                    'move', 'pen_down', 'move', 'move', 'move', 'pen_up', 'pen_leave'])
                self.assertAlmostEqual(calls[1].args[2], (400 / 4095) ** .7)
                self.assertAlmostEqual(calls[2].args[3], -12 / 90)
                self.assertAlmostEqual(calls[2].args[4], 17 / 90)
                self.assertFalse(stub.errors, stub.errors)
            finally:
                stub.end_stream()
                workers = tuple(connector._threads)
                connector.stop()
                from tests.behavior_support import join_workers
                join_workers(workers)
        self.assertFalse(stub.errors, stub.errors)


if __name__ == '__main__':
    unittest.main()
