"""Test seams for the legacy connector, never a replacement for its logic."""
import gc
import io
import queue
import time
from collections import deque

from tests.kindle_stub import DEVICE, HOST, PASSWORD, USER
from tests.recording_backend import RecordingBackend

# Import the real entry point without leaving its global GC side effect active.
from kindle_tablet.config import Config
from kindle_tablet.connector import KindleConnector
from kindle_tablet.events import PenFrame
from kindle_tablet.dispatch import DispatchQueue

_was_enabled = gc.isenabled()
try:
    from kindle_tablet.main import TabletHandler
finally:
    if _was_enabled:
        gc.enable()


def config_for(port=2222):
    cfg = Config()
    cfg.kindle.host = HOST
    cfg.kindle.port = port
    cfg.kindle.username = USER
    cfg.kindle.password = PASSWORD
    cfg.mode = 'ssh'
    return cfg


class ScriptedChannel:
    """Exact recv boundaries, including EOF/error, unlike a real SSH stream."""
    def __init__(self, chunks=()):
        self.chunks = deque(chunks)
        self.commands = []
        self.closed = False
        self.reads = 0

    def exec_command(self, command):
        self.commands.append(command)

    def settimeout(self, value):
        self.timeout = value

    def recv(self, size):
        self.reads += 1
        if not self.chunks:
            return b''
        part = self.chunks.popleft()
        if isinstance(part, Exception):
            raise part
        if len(part) > size:
            self.chunks.appendleft(part[size:])
        return part[:size]

    def close(self):
        self.closed = True


class ScriptedSSH:
    """Records remote commands; cannot run shell commands or access hardware."""
    def __init__(self, channel=None, responses=()):
        self.channel = channel or ScriptedChannel()
        self.responses = deque(responses)
        self.commands = []
        self.closed = False

    def get_transport(self):
        return self

    def open_session(self, timeout=None):
        return self.channel

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        result = self.responses.popleft() if self.responses else b''
        if isinstance(result, Exception):
            raise result
        return None, io.BytesIO(result), io.BytesIO()

    def close(self):
        self.closed = True
        self.channel.close()


class DrainQueue(DispatchQueue):
    """Let the real dispatcher finish synchronously after a finite workload."""
    def __init__(self, connector):
        super().__init__()
        self.connector = connector

    def get(self, block=True, timeout=None):
        try:
            return super().get(block=False)
        except queue.Empty:
            if block:
                self.connector._running = False
            raise


def drain(connector):
    # All producers have finished before this method is called. We do not
    # alter get_nowait behavior or any ordering/coalescing decision.
    old = connector._dispatch_queue
    finite = DrainQueue(connector)
    while True:
        try:
            finite.put(old.get_nowait())
        except queue.Empty:
            break
    connector._dispatch_queue = finite
    connector._running = True
    try:
        connector._dispatch_loop()
    finally:
        connector._running = False


def queued(connector):
    items = []
    while True:
        try:
            items.append(connector._dispatch_queue.get_nowait())
        except queue.Empty:
            return items


def run_reader(chunks, connector=None):
    connector = connector or KindleConnector(config_for())
    channel = ScriptedChannel(chunks)
    connector._ssh = ScriptedSSH(channel)
    connector._running = True
    try:
        connector._ssh_read_loop(DEVICE, 'pen')
    finally:
        connector._running = False
    if not channel.closed:
        raise RuntimeError('reader did not close the scripted channel')
    return connector


def pen(**kwargs):
    return PenFrame(**{'in_range': True, **kwargs})


def handler_for(cfg=None, capabilities=None, **receiver_options):
    cfg = cfg or config_for()
    receiver = RecordingBackend(**receiver_options)
    return TabletHandler(cfg, receiver, capabilities), receiver


def names(receiver):
    return [call.name for call in receiver.calls]


def report_paced(stub, receiver, reports, chunk_sizes=None):
    """Synchronize at receiver, not sleeps or assumed TCP packet boundaries."""
    for report in reports:
        count = len(receiver.calls)
        stub.send(report, chunk_sizes=chunk_sizes)
        receiver.wait_for_count(count + 1)


def join_workers(threads, timeout=5):
    for thread in threads:
        thread.join(timeout)
    alive = [thread.name for thread in threads if thread.is_alive()]
    if alive:
        raise RuntimeError(f'connector worker(s) still running: {alive}')


def wait_for_session(stub, connector, timeout=5):
    """Wait for server subscription AND client exec acknowledgement.

    A server-side exec callback can run before the production worker receives
    the SSH acknowledgement and publishes its channel reference.
    """
    deadline = time.monotonic() + timeout
    stub.wait_for_stream(timeout)
    stub.wait_for_monitors(max(0, deadline - time.monotonic()))
    for name in ('pen', 'rotation', 'shortcut'):
        if not connector._ready[name].wait(max(0, deadline - time.monotonic())):
            raise TimeoutError(f'client {name} channel did not initialize')
