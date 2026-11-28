"""Actual loopback SSH integration, real production code, no native injection."""
import unittest
from contextlib import contextmanager

from kindle_tablet.connector import KindleConnector
from tests.behavior_support import config_for, handler_for, join_workers, names, report_paced
from tests.kindle_stub import Digitizer, KindleStub


@contextmanager
def session():
    with KindleStub() as stub:
        cfg = config_for(stub.port)
        handler, receiver = handler_for(cfg)
        connector = KindleConnector(cfg, handler.on_pen, handler.on_control)
        try:
            connector.connect()
            connector.start_streaming()
            stub.wait_for_stream()
            yield stub, receiver, connector
        finally:
            workers = tuple(connector._threads)
            stub.end_stream()
            connector.stop()
            join_workers(workers)
            if stub.errors:
                raise RuntimeError(f'emulator errors: {stub.errors}')


class SSHBehaviorTests(unittest.TestCase):
    def test_multiple_strokes_and_fragmented_writes(self):
        with session() as (stub, r, _):
            d = Digitizer()
            for _ in range(3):
                report_paced(stub, r, d.stroke(steps=2), (1, 11, 23))
            self.assertEqual(names(r), ['move', 'pen_down', 'move', 'move',
                                        'pen_up', 'pen_leave'] * 3)
            for call in r.calls:
                if call.name in ('move', 'pen_down'):
                    self.assertTrue(0 <= call.args[2] <= 1)

    def test_eraser_and_side_button(self):
        with session() as (stub, r, _):
            d = Digitizer()
            reports = [d.report(in_range=True, x=100, y=200),
                       d.report(button1=True), d.report(button1=False),
                       d.report(eraser=True), d.report(touching=True, pressure=2000),
                       d.report(touching=False, pressure=0),
                       d.report(eraser=False, in_range=False)]
            for report, count in zip(reports, [1, 3, 5, 6, 7, 8, 9]):
                stub.send(report)
                r.wait_for_count(count)
            self.assertEqual(names(r), ['move', 'button_down', 'move', 'button_up',
                                        'move', 'move', 'pen_down', 'pen_up', 'pen_leave'])
            self.assertTrue(r.calls[6].args[-1])

    def test_two_fresh_connections_do_not_share_pen_state(self):
        for _ in range(2):
            with session() as (stub, r, _):
                report_paced(stub, r, Digitizer().stroke(steps=1))
                self.assertEqual(names(r), ['move', 'pen_down', 'move', 'pen_up', 'pen_leave'])

    @unittest.expectedFailure
    def test_bug_network_loss_during_contact_releases_input(self):
        with session() as (stub, r, c):
            d = Digitizer()
            report_paced(stub, r, [d.report(in_range=True, x=100),
                                  d.report(touching=True, pressure=500)])
            stub.disconnect()
            readers = [t for t in c._threads if t.name == 'pen-reader']
            join_workers(readers)
        # Check after normal session cleanup too. No physical injection occurs.
        self.assertIn('pen_down', names(r))
        self.assertTrue({'pen_up', 'pen_leave'}.intersection(names(r)))
