"""Repeatable, non-injecting performance and fidelity baseline (not a unit test).

Run from the repository root: python3 -m tests.benchmark_pipeline
All sockets, when requested, connect only to the loopback KindleStub.
"""
import argparse
from collections import Counter
from dataclasses import fields
import json
import logging
import math
import platform
import queue
try:
    import resource
except ImportError:
    resource = None
import sys
import threading
import time

from kindle_tablet.connector import KindleConnector
from kindle_tablet.dispatch import DISPATCH_CAPACITY, DispatchQueue
from tests.behavior_support import (config_for, handler_for, join_workers,
                                    run_reader, wait_for_session)
from tests.kindle_stub import Digitizer, KindleStub, Pen, fragments


FIELDS = tuple(f.name for f in fields(Pen))


def signature(pen):
    return tuple(getattr(pen, name) for name in FIELDS)


def workload(count, rate=120):
    """Independent oracle: unique positions, variable pressure, full strokes.

    A cycle has one hover, one down, eight drag points, one up and one leave.
    Round the requested report count up to a whole cycle.
    """
    d = Digitizer(period_us=max(1, round(1_000_000 / rate)))
    reports, expected = [], []
    for i in range(((count + 11) // 12) * 12):
        phase = i % 12
        touching = 1 <= phase <= 9
        # Distinct pairs for all practical workload sizes, even after wrap.
        x, y = 100 + i % 15000, 200 + ((i % 15000) * 97 + i // 15000) % 20000
        reports.append(d.report(x=x, y=y, in_range=phase != 11,
                                touching=touching,
                                pressure=100 + (i * 137) % 3900 if touching else 0,
                                tilt_x=i % 121 - 60, tilt_y=60 - i % 121,
                                distance=0 if touching or phase == 11 else 10))
        expected.append(signature(d.state))
    return reports, expected


def fidelity(expected, actual):
    """Multiset fidelity plus ordering. Duplicate/incorrect frames do not earn credit."""
    want, got = Counter(expected), Counter(actual)
    matching = sum((want & got).values())
    # Workload signatures are unique; compare first appearances of valid frames.
    positions = {value: i for i, value in enumerate(expected)}
    seen, order = set(), []
    for value in actual:
        if value in positions and value not in seen:
            order.append(positions[value])
            seen.add(value)
    return dict(expected=len(expected), observed=len(actual), matching=matching,
                missing=len(expected)-matching, extra=len(actual)-matching,
                backward_steps=sum(b < a for a, b in zip(order, order[1:])),
                exact_order=(expected == actual))


def percentiles(values):
    """Nearest-rank percentiles in milliseconds; empty is not zero latency."""
    if not values:
        return None
    ordered = sorted(values)
    return {name: round(ordered[max(0, math.ceil(p * len(ordered)) - 1)], 4)
            for name, p in [('p50', .5), ('p95', .95), ('p99', .99), ('max', 1)]}


class MeasuredQueue(DispatchQueue):
    """Observe the existing queue without changing enqueue/dequeue/coalescing.

    Idle is set by the dispatcher's next blocking get on an empty queue, not
    by a momentary empty queue while a backend callback is still executing.
    Finite mode is only for synchronous, preloaded scripted workloads.
    """
    def __init__(self, connector):
        super().__init__()
        self.connector = connector
        self.idle = threading.Event()
        self.finite = False

    def _put(self, item):
        super()._put(item)
        self.idle.clear()

    def get(self, block=True, timeout=None):
        if block:
            with self.mutex:
                if not self._qsize():
                    self.idle.set()
                    if self.finite:
                        self.connector._running = False
                        raise queue.Empty
        return super().get(block, timeout)


def expected_calls(expected):
    """Output oracle for the fixed benchmark profile (1920x1080, portrait).

    Compare command kind and coordinates/pressure/tilt, not merely call count.
    The workload uses no side buttons or eraser; behavioral tests cover those.
    """
    calls = []
    scale = 1080 / 20966
    offset = (1920 - 15725 * scale) / 2
    was_touching = False
    for sample in expected:
        p = dict(zip(FIELDS, sample))
        xy = (offset + p['x'] * scale, p['y'] * scale)
        if not p['in_range']:
            name, args = 'pen_leave', xy
        elif not p['touching'] and was_touching:
            name, args = 'pen_up', xy
        else:
            name = 'pen_down' if p['touching'] and not was_touching else 'move'
            pressure = (p['pressure'] / 4095) ** .7
            if p['touching']:
                pressure = max(.05, pressure)
            args = xy + (pressure, p['tilt_x'] / 90, p['tilt_y'] / 90, False)
        calls.append(call_signature(name, args))
        was_touching = p['touching']
    return calls


def call_signature(name, args):
    return (name, tuple(round(v, 6) if isinstance(v, float) else v for v in args))


class Observation:
    def __init__(self, handler):
        self.handler = handler
        self.completed = []

    def on_pen(self, pen):
        key = signature(pen)
        self.handler.on_pen(pen)
        self.completed.append((key, time.monotonic_ns()))


def metrics(expected, observation, receiver, measured, wall, cpu, sent=None):
    actual = [key for key, _ in observation.completed]
    outputs = [call_signature(c.name, c.args) for c in receiver.calls]
    desired = expected_calls(expected)
    result = dict(wall_seconds=round(wall, 6), process_cpu_seconds=round(cpu, 6),
                  process_cpu_percent=round(100 * cpu / max(wall, 1e-9), 2),
                  peak_queue_depth=measured.peak, frames=fidelity(expected, actual),
                  backend=fidelity(desired, outputs),
                  transitions={name: {'expected': sum(c[0] == name for c in desired),
                                      'observed': sum(c[0] == name for c in outputs)}
                               for name in ('pen_down', 'pen_up', 'pen_leave')})
    _, _, oldest_ms, max_wait_ms = measured.backlog()
    result.update(oldest_queued_ms=round(oldest_ms, 4), max_queue_wait_ms=round(max_wait_ms, 4))
    result['callbacks_per_second'] = round(len(actual) / max(wall, 1e-9), 2)
    result['matching_frames_per_second'] = round(result['frames']['matching'] / max(wall, 1e-9), 2)
    if sent is not None:
        # Only first exact matches; lost/corrupt events cannot appear as low latency.
        latencies, seen = [], set()
        for key, finished in observation.completed:
            if key in sent and key not in seen and finished >= sent[key]:
                latencies.append((finished - sent[key]) / 1e6)
                seen.add(key)
        result['matched_latency_samples'] = len(latencies)
        result['submit_to_callback_ms'] = percentiles(latencies)
    return result


def run_scripted(count, mode, delay=0):
    reports, expected = workload(count)
    if len(reports) + 1 > DISPATCH_CAPACITY:
        raise ValueError("Scripted preload must fit the bounded queue, including EOF")
    chunks = reports if mode == 'report' else [b''.join(reports)]
    if mode == 'fragmented':
        chunks = list(fragments(chunks[0], (1, 7, 19, 131)))
    handler, receiver = handler_for(delay=delay)
    observation = Observation(handler)
    c = KindleConnector(handler.config, observation.on_pen, handler.on_control)
    measured = MeasuredQueue(c)
    c._dispatch_queue = measured
    wall, cpu = time.monotonic(), time.process_time()
    run_reader(chunks, c)
    read_wall, read_cpu = time.monotonic()-wall, time.process_time()-cpu
    with measured.mutex:
        reader = [signature(item[1]) for item in measured.queue if item[0] == 'pen']
    measured.finite = True
    c._running = True
    dispatch_start = time.monotonic()
    try:
        c._dispatch_loop()
    finally:
        c._running = False
    dispatch_seconds = time.monotonic()-dispatch_start
    result = metrics(expected, observation, receiver, measured,
                     time.monotonic()-wall, time.process_time()-cpu)
    result.update(name='scripted-'+mode+('-slow' if delay else ''),
                  requested_reports=count, backend_delay_ms=delay*1000,
                  reader=fidelity(expected, reader),
                  reader_seconds=round(read_wall, 6), reader_cpu_seconds=round(read_cpu, 6),
                  dispatch_seconds=round(dispatch_seconds, 6))
    return result


def run_ssh(count, rate, delay=0):
    reports, expected = workload(count, rate or 120)
    sent = {}
    with KindleStub() as stub:
        cfg = config_for(stub.port)
        c = KindleConnector(cfg)
        failures = []
        c.on_failure = failures.append
        measured = MeasuredQueue(c)
        c._dispatch_queue = measured
        try:
            c.connect()
            handler, receiver = handler_for(cfg, c.prepare_streaming(), delay=delay)
            observation = Observation(handler)
            c.on_pen, c.on_control = observation.on_pen, handler.on_control
            c.start_streaming()
            wait_for_session(stub, c)
            wall, cpu = time.monotonic(), time.process_time()
            start_ns = time.monotonic_ns()
            if rate:
                for i, (report, key) in enumerate(zip(reports, expected)):
                    remaining = (start_ns + round(i * 1e9 / rate) - time.monotonic_ns()) / 1e9
                    if remaining > 0:
                        time.sleep(remaining)
                    sent[key] = time.monotonic_ns()
                    stub.send(report)
            else:
                now = time.monotonic_ns()
                sent.update((key, now) for key in expected)
                stub.send(b''.join(reports))
            submit_seconds = time.monotonic()-wall
            stub.end_stream()
            readers = [t for t in c._threads if t.name == 'pen-reader']
            if len(readers) != 1:
                raise RuntimeError('expected one production pen reader')
            join_workers(readers)
            if not c._running:
                raise RuntimeError(f"benchmark pipeline cancelled: {failures}")
            if not measured.idle.wait(10):
                raise TimeoutError('dispatcher did not finish workload')
            result = metrics(expected, observation, receiver, measured,
                             time.monotonic()-wall, time.process_time()-cpu, sent)
            result.update(name='ssh-'+(str(rate) if rate else 'burst')+('-slow' if delay else ''),
                          target_rate=rate or None, requested_reports=count,
                          backend_delay_ms=delay*1000, submission_seconds=round(submit_seconds, 6))
        finally:
            workers = tuple(c._threads)
            stub.end_stream()
            shutdown = time.monotonic()
            c.stop()
            join_workers(workers)
        result['shutdown_seconds'] = round(time.monotonic()-shutdown, 6)
    if stub.errors:
        raise RuntimeError(f'emulator errors: {stub.errors}')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reports', type=int, default=240, help='scripted and burst size')
    parser.add_argument('--seconds', type=float, default=1, help='duration per paced rate')
    parser.add_argument('--rates', type=int, nargs='+', default=[60, 120, 240, 500, 1000])
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--scripted-only', action='store_true')
    args = parser.parse_args(argv)
    if (not 1 <= args.reports <= ((DISPATCH_CAPACITY - 1) // 12) * 12 or not 1 <= args.repeat <= 20 or
            not math.isfinite(args.seconds) or not 0 < args.seconds <= 60 or
            any(not 1 <= r <= 10000 or r * args.seconds > 100000 for r in args.rates)):
        parser.error('positive bounded workload required (max 1020 scripted/burst reports, 100000 paced reports)')
    logging.basicConfig(level=logging.ERROR)
    failures = []
    original_hook = threading.excepthook

    def hook(exc):
        failures.append(exc.thread.name)
        original_hook(exc)

    threading.excepthook = hook
    try:
        print(json.dumps(dict(schema=1, python=sys.version, platform=platform.platform(),
                              clock='monotonic', cpu_scope='whole process including emulator and observer',
                              gc_enabled=__import__('gc').isenabled(), parameters=vars(args))), flush=True)
        for repeat in range(1, args.repeat+1):
            cases = [(run_scripted, (args.reports, mode)) for mode in ('report', 'fragmented', 'burst')]
            cases.append((run_scripted, (args.reports, 'report', .001)))
            if not args.scripted_only:
                cases += [(run_ssh, (max(1, round(rate*args.seconds)), rate)) for rate in args.rates]
                cases += [(run_ssh, (args.reports, 0)), (run_ssh, (args.reports, 240, .005))]
            for fn, params in cases:
                result = fn(*params)
                result['repeat'] = repeat
                # ru_maxrss is process lifetime high-water RSS; platform units differ.
                if resource is not None:
                    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                    result['process_peak_rss_bytes'] = rss if sys.platform == 'darwin' else rss*1024
                print(json.dumps(result, sort_keys=True), flush=True)
        print(json.dumps({'background_errors': failures, 'complete': True}), flush=True)
        return 1 if failures else 0
    finally:
        threading.excepthook = original_hook


if __name__ == '__main__':
    sys.exit(main())
