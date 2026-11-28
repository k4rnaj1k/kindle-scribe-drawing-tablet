"""Deterministic regressions at the remote I/O boundary of the real connector.

Unlike localhost SSH, scripted recv() results make batching and ordering bugs
reproducible without timing assumptions. No socket connects to a real device.
"""
import struct
import unittest
from unittest.mock import patch

from kindle_tablet.connector import KindleConnector
from kindle_tablet.events import ControlCode
from tests.behavior_support import (ScriptedChannel, ScriptedSSH, config_for,
                                    drain, handler_for, names, pen, queued, run_reader)
from tests.kindle_stub import DEVICE, Digitizer, fragments


def signatures(items):
    return [(i[1].x, i[1].touching, i[1].in_range, i[1].pressure)
            for i in items if i[0] == 'pen']


class ReaderBehaviorTests(unittest.TestCase):
    def test_discovery_selects_pen_and_reports_missing(self):
        c = KindleConnector(config_for())
        c._ssh = ScriptedSSH(responses=[b'invalid\nevent0:gpio-keys\nevent7:Wacom Pen\n',
                                        b'event0:gpio-keys\nevent1:touchscreen\n'])
        self.assertEqual(c.auto_detect_pen_device(), '/dev/input/event7')
        with self.assertRaises(RuntimeError):
            c.auto_detect_pen_device()

    def test_requires_connection(self):
        c = KindleConnector(config_for())
        for fn in [c.detect_devices, lambda: c.read_device_caps(DEVICE), c.start_streaming]:
            with self.subTest(fn=fn):
                with self.assertRaises(RuntimeError):
                    fn()

    def test_capability_discovery_keeps_preferences_and_preserves_ranges(self):
        c = KindleConnector(config_for())
        expected = vars(c.config.tablet).copy()
        c._ssh = ScriptedSSH(responses=[b'00:10:8000\n01:20:12000\n18:0:2047\n1a:-45:45\n'])
        caps = c.discover_capabilities(DEVICE)
        self.assertEqual((caps.x, caps.y, caps.pressure, caps.tilt_x, caps.tilt_y),
                         ((10, 8000), (20, 12000), (0, 2047), (-45, 45), (-90, 90)))
        self.assertEqual(vars(c.config.tablet), expected)

    def test_capability_failure_keeps_defaults(self):
        from kindle_tablet.calibration import DeviceCapabilities
        c = KindleConnector(config_for())
        expected = vars(c.config.tablet).copy()
        c._ssh = ScriptedSSH(responses=[OSError('simulated device error')])
        self.assertEqual(c.discover_capabilities(DEVICE), DeviceCapabilities.from_config(c.config.tablet))
        self.assertEqual(vars(c.config.tablet), expected)

    def test_report_per_read_preserves_snapshots(self):
        d = Digitizer()
        reports = [d.report(in_range=True, x=10), d.report(touching=True, pressure=400),
                   d.report(x=20, pressure=900), d.report(touching=False, pressure=0),
                   d.report(in_range=False)]
        c = run_reader(reports)
        self.assertEqual(signatures(queued(c)), [(10, False, True, 0), (10, True, True, 400),
                          (20, True, True, 900), (20, False, True, 0), (20, False, False, 0)])

    def test_fragmented_report_and_partial_eof(self):
        d = Digitizer()
        report = d.report(in_range=True, x=100)
        trailing = d.report(x=200)
        c = run_reader([*fragments(report, (1, 7, 13)), trailing[:7]])
        self.assertEqual(signatures(queued(c)), [(100, False, True, 0)])

    def test_reader_io_error_closes_channel(self):
        c = run_reader([Digitizer().report(in_range=True, x=12), OSError('wire lost')])
        self.assertEqual(signatures(queued(c)), [(12, False, True, 0)])

    def test_control_records_are_forwarded(self):
        control = struct.pack('<IIHHi', 0, 0, 0xff, 3, 5)
        c = run_reader([control[:9], control[9:]])
        self.assertEqual(queued(c), [('control', 3, 5), ('control', ControlCode.CTRL_DISCONNECT, 0)])

    def test_bug_batched_reads_preserve_each_pen_state(self):
        d = Digitizer()
        reports = [d.report(in_range=True, x=10), d.report(touching=True, pressure=400),
                   d.report(x=20, pressure=900), d.report(touching=False, pressure=0),
                   d.report(in_range=False)]
        payload = b''.join(reports)
        self.assertLessEqual(len(payload), 1024)
        actual = signatures(queued(run_reader([payload])))
        self.assertEqual(actual, [(10, False, True, 0), (10, True, True, 400),
                                  (20, True, True, 900), (20, False, True, 0),
                                  (20, False, False, 0)])

    def test_bug_reader_disconnect_notifies_consumer(self):
        c = run_reader([Digitizer().report(in_range=True, x=10)])
        self.assertIn(('control', ControlCode.CTRL_DISCONNECT, 0), queued(c))

    def test_interleaved_control_preserves_wire_order(self):
        d = Digitizer()
        payload = (d.report(in_range=True, x=10) + struct.pack('<IIHHi', 0, 0, 0xff, 1, 90)
                   + d.report(x=20))
        items = queued(run_reader([payload]))
        self.assertEqual([i[0] for i in items], ['pen', 'control', 'pen', 'control'])
        self.assertEqual(items[-1], ('control', ControlCode.CTRL_DISCONNECT, 0))
        self.assertEqual(items[1], ('control', 1, 90))
        self.assertEqual(signatures(items), [(10, False, True, 0), (20, False, True, 0)])


class DispatchBehaviorTests(unittest.TestCase):
    def dispatch(self, items):
        result = []
        c = KindleConnector(config_for(), lambda p: result.append(('pen', p)),
                            lambda code, value: result.append(('control', code, value)))
        for item in items:
            c._dispatch_queue.put(item)
        drain(c)
        return result

    def test_single_pen_and_single_control(self):
        p = pen(x=100)
        self.assertEqual(self.dispatch([('pen', p)]), [('pen', p)])
        self.assertEqual(self.dispatch([('control', 3, 5)]), [('control', 3, 5)])

    def test_hover_coalescing_keeps_latest_position(self):
        frames = [pen(x=x) for x in range(1, 20)]
        result = self.dispatch([('pen', p) for p in frames])
        actual = [p.x for _, p in result]
        self.assertEqual(actual[0], 1)  # proximity entry
        self.assertEqual(actual[-1], 19)
        self.assertEqual(actual, sorted(set(actual)))
        self.assertLess(len(actual), len(frames))

    def test_two_distinct_transitions_keep_order(self):
        items = [('pen', pen()), ('pen', pen(touching=True, pressure=400))]
        self.assertEqual(self.dispatch(items), items)

    def test_bug_backlog_preserves_contact_transitions_in_fifo_order(self):
        items = [('pen', pen(x=i, touching=touch, pressure=500 if touch else 0))
                 for i, touch in enumerate([False, True, False, True, False], 1)]
        self.assertEqual(self.dispatch(items), items)

    def test_bug_control_cannot_move_behind_later_pen_events(self):
        items = [('pen', pen(x=10)), ('control', 1, 90),
                 ('pen', pen(x=20, touching=True, pressure=100))]
        self.assertEqual(self.dispatch(items), items)

    def test_bug_second_button_edges_survive_coalescing(self):
        items = [('pen', pen(button2=True)), ('pen', pen(button2=False))]
        self.assertEqual(self.dispatch(items), items)

    def test_bug_contact_geometry_survives_backlog(self):
        # Contract: preserve contact samples by default, rather than silently
        # simplifying a path. A future explicit lossy mode can be separate.
        items = [('pen', pen(x=i, y=i*i, touching=True, pressure=500+i))
                 for i in range(1, 9)]
        self.assertEqual(self.dispatch(items), items)

    def test_bug_burst_stroke_reaches_recording_backend(self):
        handler, receiver = handler_for()
        c = KindleConnector(handler.config, handler.on_pen, handler.on_control)
        run_reader([b''.join(Digitizer().stroke(steps=2))], c)
        drain(c)
        self.assertEqual(names(receiver), ['move', 'pen_down', 'move', 'move',
                                           'pen_up', 'pen_leave'])

    def test_first_hover_after_release_and_proximity_entry_preserved(self):
        items = [('pen', pen(x=1, touching=True, pressure=400)),
                 ('pen', pen(x=2)), ('pen', pen(x=3)), ('pen', pen(x=4)),
                 ('pen', pen(x=5, in_range=False)),
                 ('pen', pen(x=6)), ('pen', pen(x=7)), ('pen', pen(x=8))]
        result = self.dispatch(items)
        self.assertEqual([p.x for _, p in result], [1, 2, 4, 5, 6, 8])
        h, r = handler_for()
        for _, frame in result:
            h.on_pen(frame)
        self.assertEqual(names(r), ['pen_down', 'pen_up', 'move', 'pen_leave', 'move', 'move'])

    def test_hover_coalescing_never_crosses_control_barrier(self):
        items = [('pen', pen(x=i)) for i in (1, 2, 3)]
        items += [('control', 1, 90)] + [('pen', pen(x=i)) for i in (4, 5, 6)]
        self.assertEqual(self.dispatch(items), [items[i] for i in (0, 2, 3, 4, 6)])

    def test_hover_does_not_coalesce_directional_or_button_changes(self):
        # Each pair differs in a physical field other than position or has a
        # held button; such frames are deliberately not interchangeable.
        frames = [pen(x=1), pen(x=2, tilt_x=1), pen(x=3, tilt_y=1),
                  pen(x=4, distance=2), pen(x=5, eraser=True),
                  pen(x=6, button1=True), pen(x=7, button1=True),
                  pen(x=8, button2=True), pen(x=9, button2=True),
                  pen(x=10, pressure=20), pen(x=11, in_range=False),
                  pen(x=12, in_range=False)]
        items = [('pen', p) for p in frames]
        self.assertEqual(self.dispatch(items), items)

    def test_hover_lookahead_preserves_every_kind_of_state_barrier(self):
        for changed in (dict(touching=True, pressure=500), dict(in_range=False),
                        dict(button1=True), dict(button2=True), dict(eraser=True),
                        dict(pressure=25), dict(tilt_x=1), dict(tilt_y=-1),
                        dict(distance=1)):
            with self.subTest(changed=changed):
                items = [('pen', pen(x=i)) for i in (1, 2, 3)]
                items += [('pen', pen(x=4, **changed)), ('pen', pen(x=5))]
                self.assertEqual(self.dispatch(items), [items[i] for i in (0, 2, 3, 4)])

    def test_pending_barrier_stays_ahead_of_callback_enqueues(self):
        delivered = []
        def callback(frame):
            delivered.append(('pen', frame))
            if frame.x == 3:
                c._dispatch_queue.put(('pen', pen(x=5, touching=True, pressure=600)))
        c = KindleConnector(config_for(), callback,
                            lambda code, value: delivered.append(('control', code, value)))
        for item in [('pen', pen(x=1)), ('pen', pen(x=2)), ('pen', pen(x=3)),
                     ('control', 1, 90), ('pen', pen(x=4, touching=True, pressure=500))]:
            c._dispatch_queue.put(item)
        drain(c)
        self.assertEqual([(i[0], i[1].x if i[0] == 'pen' else i[2]) for i in delivered],
                         [('pen', 1), ('pen', 3), ('control', 90), ('pen', 4), ('pen', 5)])

    def test_large_hover_backlog_has_bounded_work_per_callback(self):
        frames = [('pen', pen(x=x)) for x in range(1, 202)]
        result = self.dispatch(frames)
        xs = [frame.x for _, frame in result]
        self.assertEqual((xs[0], xs[-1]), (1, 201))
        self.assertTrue(all(0 < b-a <= 65 for a, b in zip(xs, xs[1:])))


class MonitorBehaviorTests(unittest.TestCase):
    def test_rotation_initial_value_fragmentation_and_deduplication(self):
        values = []
        c = KindleConnector(config_for(), on_control=lambda code, value: values.append((code, value)))
        channel = ScriptedChannel([b'0\n9', b'0\n90\n\ninvalid\n', b'0\n'])
        c._ssh = ScriptedSSH(channel, [b'0\n'])
        c._running = True
        c._rotation_monitor_loop()
        self.assertTrue(channel.closed)
        self.assertEqual(values, [])  # only dispatcher may call the consumer
        drain(c)
        self.assertEqual(values, [(ControlCode.CTRL_ROTATION, i) for i in [0, 90, 0]])

    def test_rotation_monitor_joins_ordered_pen_and_control_stream(self):
        result = []
        c = KindleConnector(config_for(), lambda p: result.append(('pen', p.x)),
                            lambda code, value: result.append(('control', code, value)))
        c._dispatch_queue.put(('pen', pen(x=10)))
        c._ssh = ScriptedSSH(ScriptedChannel([b'90\n']), [b'0\n'])
        c._running = True
        c._rotation_monitor_loop()
        c._dispatch_queue.put(('pen', pen(x=20, touching=True, pressure=400)))
        self.assertEqual(result, [])
        drain(c)
        self.assertEqual(result, [('pen', 10), ('control', 1, 0),
                                  ('control', 1, 90), ('pen', 20)])

    def test_shortcuts_fragmented_and_repeated(self):
        c = KindleConnector(config_for())
        channel = ScriptedChannel([b'1\n2', b'\n\ninvalid\n1\n6\n'])
        c._ssh = ScriptedSSH(channel)
        c._running = True
        c._shortcut_monitor_loop()
        self.assertTrue(channel.closed)
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_SHORTCUT, i)
                                     for i in [1, 2, 1, 6]])

    def test_stop_is_repeatable_and_closes_monitors(self):
        c = KindleConnector(config_for())
        ssh = ScriptedSSH()
        c._ssh = ssh
        channels = [ScriptedChannel(), ScriptedChannel()]
        from unittest.mock import Mock
        ssh.open_session = Mock(side_effect=channels)
        # Each worker blocks in its own read until the controller cancels.
        for channel in channels:
            def until_cancelled(size):
                c._cancel.wait(2)
                return b''
            channel.recv = until_cancelled
        c._running = True
        try:
            c._start_rotation_monitor()
            self.assertTrue(c._ready['rotation'].wait(2))
            c._start_shortcut_monitor()
            self.assertTrue(c._ready['shortcut'].wait(2))
            workers = tuple(c._threads)
        finally:
            c.stop()
        c.stop()
        self.assertTrue(ssh.closed)
        self.assertTrue(all(channel.closed for channel in channels))
        self.assertTrue(all(not t.is_alive() for t in workers))
        self.assertFalse(c._running)
        self.assertIsNone(c._ssh)
        self.assertFalse(any(event.is_set() for event in c._ready.values()))



class ScriptedSocket(ScriptedChannel):
    def __init__(self, chunks=(), fail=False):
        super().__init__(chunks)
        self.fail = fail
        self.address = None

    def settimeout(self, value):
        pass

    def setsockopt(self, *args):
        pass

    def connect(self, address):
        self.address = address
        if self.fail:
            raise ConnectionRefusedError('simulated refusal')


class TcpReaderBehaviorTests(unittest.TestCase):
    def test_tcp_retry_then_fragmented_stream(self):
        c = KindleConnector(config_for())
        first = ScriptedSocket(fail=True)
        report = Digitizer().report(in_range=True, x=100)
        second = ScriptedSocket(list(fragments(report, (3, 5, 17))))
        c._running = True
        with patch('kindle_tablet.connector.socket.socket', side_effect=[first, second]), \
             patch.object(c._cancel, 'wait', return_value=False):
            c._tcp_read_loop()
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(second.address, ('127.0.0.1', c.config.kindle.stream_port))
        self.assertEqual(signatures(queued(c)), [(100, False, True, 0)])

    def test_tcp_exhausted_retries_close_sockets(self):
        c = KindleConnector(config_for())
        sockets = [ScriptedSocket(fail=True) for _ in range(5)]
        c._running = True
        with patch('kindle_tablet.connector.socket.socket', side_effect=sockets) as factory, \
             patch.object(c._cancel, 'wait', return_value=False):
            c._tcp_read_loop()
        self.assertEqual(factory.call_count, 5)
        self.assertTrue(all(s.closed for s in sockets))
        self.assertEqual(queued(c), [('control', ControlCode.CTRL_DISCONNECT, 0)])

    def test_bug_tcp_batched_reports_preserve_each_state(self):
        c = KindleConnector(config_for())
        d = Digitizer()
        stream = b''.join([d.report(in_range=True, x=10),
                           d.report(touching=True, pressure=500),
                           d.report(touching=False, pressure=0)])
        sock = ScriptedSocket([stream])
        c._running = True
        with patch('kindle_tablet.connector.socket.socket', return_value=sock):
            c._tcp_read_loop()
        self.assertTrue(sock.closed)
        self.assertEqual(signatures(queued(c)), [(10, False, True, 0),
                                                 (10, True, True, 500),
                                                 (10, False, True, 0)])


    def test_tcp_interleaved_control_preserves_wire_order(self):
        c = KindleConnector(config_for())
        d = Digitizer()
        payload = (d.report(in_range=True, x=10) + struct.pack('<IIHHi', 0, 0, 0xff, 1, 90)
                   + d.report(x=20))
        sock = ScriptedSocket(list(fragments(payload, (7, 113, 3))))
        c._running = True
        with patch('kindle_tablet.connector.socket.socket', return_value=sock):
            c._tcp_read_loop()
        items = queued(c)
        self.assertEqual([i[0] for i in items], ['pen', 'control', 'pen', 'control'])
        self.assertEqual(items[-1], ('control', ControlCode.CTRL_DISCONNECT, 0))
        self.assertEqual(items[1], ('control', 1, 90))
        self.assertEqual(signatures(items), [(10, False, True, 0), (20, False, True, 0)])
