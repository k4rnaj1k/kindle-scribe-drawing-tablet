"""Loopback-only Scribe emulator. No commands are executed on the host.

The wire format is defined independently of the production parser so changes
in that parser cannot silently change the expected input of the tests.
"""
from __future__ import annotations

import argparse
import queue
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass, replace

HOST = "127.0.0.1"
USER = "root"
PASSWORD = "kindle-test-only"
DEVICE = "/dev/input/event2"
# Linux 32-bit little-endian input_event ABI.
EVENT = struct.Struct("<IIHHi")
CAPS = {"00": (0, 15725), "01": (0, 20966), "18": (0, 4095),
        "1a": (-90, 90), "1b": (-90, 90)}
DEVICES = b"event0:gpio-keys\nevent1:touchscreen\nevent2:Wacom Digitizer\n"
EOF = object()
ROTATION_COMMAND = 'touch /tmp/tablet-rotation && tail -n 1 -f /tmp/tablet-rotation'
SHORTCUT_COMMAND = '> /tmp/tablet-shortcut && tail -f /tmp/tablet-shortcut'
KOREADER_COMMAND = (
    'while [ -f /mnt/us/koreader/patches/2-tablet-rotation.lua ]; do '
    'angle=$(cat /tmp/koreader-rotation 2>/dev/null) || angle=; '
    "printf '%s\\n' \"$angle\" || exit; sleep 1; done"
)
ROTATION_PROBE = (
    'if [ -f /mnt/us/koreader/patches/2-tablet-rotation.lua ] && '
    '[ -f /tmp/koreader-rotation ] && ! pidof tablet-ui >/dev/null 2>&1; then '
    "printf 'koreader:'; cat /tmp/koreader-rotation 2>/dev/null; "
    'else cat /tmp/tablet-rotation 2>/dev/null | tail -n1; fi'
)
MONITOR_COMMANDS = {ROTATION_COMMAND: 'rotation', KOREADER_COMMAND: 'rotation',
                    SHORTCUT_COMMAND: 'shortcut'}


@dataclass(frozen=True)
class Pen:
    x: int = 0
    y: int = 0
    pressure: int = 0
    tilt_x: int = 0
    tilt_y: int = 0
    distance: int = 0
    in_range: bool = False
    touching: bool = False
    button1: bool = False
    button2: bool = False
    eraser: bool = False


class Digitizer:
    """Generate realistic delta reports, with deterministic device timestamps."""
    def __init__(self, period_us=8333):
        if period_us <= 0:
            raise ValueError("period_us must be positive")
        self.state = Pen()
        self.timestamp_us = 0
        self.period_us = period_us

    def report(self, **changes):
        old = self.state
        new = replace(old, **changes)
        for name, lo, hi in (("x", 0, 15725), ("y", 0, 20966),
                             ("pressure", 0, 4095), ("tilt_x", -90, 90),
                             ("tilt_y", -90, 90), ("distance", 0, 255)):
            if not lo <= getattr(new, name) <= hi:
                raise ValueError(f"{name} outside simulated range")
        if (new.touching or new.button1 or new.button2 or new.eraser) and not new.in_range:
            raise ValueError("tool must be in proximity")
        if not new.touching and new.pressure:
            raise ValueError("hover must have zero pressure")
        sec, usec = divmod(self.timestamp_us, 1_000_000)
        records = []

        def emit(kind, code, value):
            records.append(EVENT.pack(sec, usec, kind, code, int(value)))

        old_tool = (0x141 if old.eraser else 0x140) if old.in_range else None
        new_tool = (0x141 if new.eraser else 0x140) if new.in_range else None
        if old_tool != new_tool and old_tool is not None:
            emit(1, old_tool, 0)
        if old_tool != new_tool and new_tool is not None:
            emit(1, new_tool, 1)
        for name, code in (("x", 0), ("y", 1), ("pressure", 0x18),
                           ("distance", 0x19), ("tilt_x", 0x1a), ("tilt_y", 0x1b)):
            if getattr(old, name) != getattr(new, name):
                emit(3, code, getattr(new, name))
        for name, code in (("touching", 0x14a), ("button1", 0x14b), ("button2", 0x14c)):
            if getattr(old, name) != getattr(new, name):
                emit(1, code, getattr(new, name))
        emit(0, 0, 0)
        self.state = new
        self.timestamp_us += self.period_us
        return b"".join(records)

    def stroke(self, steps=12):
        """One hover, press, variable-pressure drag, release and proximity exit."""
        if not 1 <= steps <= 147:
            raise ValueError("steps must be between 1 and 147")
        yield self.report(in_range=True, x=1000, y=2000, distance=10)
        yield self.report(touching=True, pressure=400, distance=0)
        for i in range(1, steps + 1):
            yield self.report(x=1000 + 100 * i, y=2000 + 60 * i,
                              pressure=400 + (i * 137) % 3000, tilt_x=-12, tilt_y=17)
        yield self.report(touching=False, pressure=0, distance=10)
        yield self.report(in_range=False, distance=0)


def fragments(data, sizes):
    """Cycle a positive chunk pattern; TCP/SSH may still merge/split writes."""
    sizes = tuple(sizes)
    if not sizes or any(n <= 0 for n in sizes):
        raise ValueError("fragment sizes must be positive")
    offset = index = 0
    while offset < len(data):
        size = sizes[index % len(sizes)]
        yield data[offset:offset + size]
        offset += size
        index += 1


def route_command(command):
    """Return (stream?, response, exit status). Reject unknown commands.

    Match the remote command vocabulary, not arbitrary shell syntax. The
    command is never evaluated, even for malformed or hostile input.
    """
    command = " ".join(command.split())
    if re.fullmatch(r'for dev in /sys/class/input/event\*/device; do .* done', command):
        return False, DEVICES, 0
    if (command.startswith('for axis in 00 01 18 1a 1b; do ')
            and '/sys/class/input/event2/device/abs_' in command
            and command.endswith('done')):
        payload = ''.join(f'{axis}:{lo}:{hi}\n' for axis, (lo, hi) in CAPS.items())
        return False, payload.encode(), 0
    if command in (ROTATION_PROBE, "cat /tmp/tablet-rotation 2>/dev/null | tail -n1"):
        return False, b'', 0
    if command in MONITOR_COMMANDS:
        return True, b'', 0
    if command == f'cat {DEVICE}':
        return True, b'', 0
    if command == "pkill -f 'tail.*tablet-rotation' 2>/dev/null; pkill -f 'tail.*tablet-shortcut' 2>/dev/null":
        return False, b'', 0
    return False, b'Unsupported emulator command\n', 127


class KindleStub:
    """Real SSH endpoint, one active digitizer stream per emulator.

    A scenario producer waits for subscription then sends bytes explicitly.
    Bind only to loopback, use an ephemeral host key, and never open a shell.
    """
    def __init__(self, port=0, *, koreader_angle=None):
        self.port = port
        self.koreader_angle = koreader_angle
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._stream = None
        self._outbox = None
        self._monitors = {}
        self._monitor_ready = {name: threading.Event() for name in MONITOR_COMMANDS.values()}
        self._listener = None
        self._transports = []
        self._workers = []
        self._acceptor = None
        self._commands = []
        self._errors = []

    @property
    def commands(self):
        with self._lock:
            return tuple(self._commands)

    @property
    def errors(self):
        with self._lock:
            return tuple(self._errors)

    def __enter__(self):
        import paramiko
        if self._listener is not None or self._stop.is_set():
            raise RuntimeError("emulator instances are single-use")
        self._key = paramiko.RSAKey.generate(2048)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._listener.bind((HOST, self.port))
            self._listener.listen(4)
            self._listener.settimeout(0.1)
            self.port = self._listener.getsockname()[1]
            self._acceptor = threading.Thread(target=self._accept, daemon=True)
            self._acceptor.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

    def _spawn(self, target, *args):
        with self._lock:
            if self._stop.is_set():
                return False
            thread = threading.Thread(target=target, args=args, daemon=True)
            self._workers.append(thread)
            thread.start()
            return True

    def _accept(self):
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._spawn(self._serve, client):
                client.close()

    def _serve(self, client):
        import paramiko
        stub = self

        class Server(paramiko.ServerInterface):
            def get_allowed_auths(self, username):
                return 'password'

            def check_auth_password(self, username, password):
                if (username, password) == (USER, PASSWORD):
                    return paramiko.AUTH_SUCCESSFUL
                return paramiko.AUTH_FAILED

            def check_channel_request(self, kind, chanid):
                if kind == 'session':
                    return paramiko.OPEN_SUCCEEDED
                return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

            def check_channel_exec_request(self, channel, command):
                return stub._spawn(stub._execute, channel, command.decode('utf-8', 'replace'))

        transport = paramiko.Transport(client)
        with self._lock:
            if self._stop.is_set():
                transport.close()
                return
            self._transports.append(transport)
        try:
            transport.add_server_key(self._key)
            transport.start_server(server=Server())
            # Drain Paramiko's accept queue; exec workers own the active channels.
            channels = []
            while transport.is_active() and not self._stop.is_set():
                channel = transport.accept(0.1)
                if channel is not None:
                    channels.append(channel)
                channels = [ch for ch in channels if not ch.closed]
        except (OSError, paramiko.SSHException, EOFError):
            # An interrupted SSH connection is a normal simulation scenario.
            pass
        finally:
            transport.close()
            client.close()
            with self._lock:
                self._transports.remove(transport)

    def _execute(self, channel, command):
        with self._lock:
            self._commands.append(command)
        stream, response, status = route_command(command)
        if command == ROTATION_PROBE and self.koreader_angle is not None:
            response = f'koreader:{self.koreader_angle}\n'.encode()
        outbox = None
        monitor = MONITOR_COMMANDS.get(" ".join(command.split()))
        try:
            channel.settimeout(2)
            if stream:
                with self._lock:
                    if monitor:
                        if monitor in self._monitors:
                            status, response = 1, b'Monitor already subscribed\n'
                        else:
                            outbox = self._monitors[monitor] = queue.Queue()
                            self._monitor_ready[monitor].set()
                    elif self._stream is not None:
                        status, response = 1, b'Digitizer already subscribed\n'
                    else:
                        self._stream = channel
                        outbox = self._outbox = queue.Queue()
                        self._ready.set()
                if outbox is not None:
                    while not self._stop.is_set() and not channel.closed:
                        try:
                            item = outbox.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if item is EOF:
                            break
                        channel.sendall(item)
            if response:
                (channel.sendall if status == 0 else channel.sendall_stderr)(response)
            if not channel.closed:
                channel.send_exit_status(status)
                channel.shutdown_write()
                # Do not immediately close a short-lived exec channel: the
                # transport thread must finish acknowledging the exec request.
                self._stop.wait(0.25)
        except (OSError, EOFError):
            pass
        except Exception as exc:
            if not self._stop.is_set():
                with self._lock:
                    self._errors.append(repr(exc))
        finally:
            try:
                # Peer may disconnect between close's state check and EOF send.
                channel.close()
            except (OSError, EOFError):
                pass
            finally:
                if outbox is not None:
                    with self._lock:
                        if monitor:
                            if self._monitors.get(monitor) is outbox:
                                del self._monitors[monitor]
                                self._monitor_ready[monitor].clear()
                        elif self._outbox is outbox:
                            self._stream = self._outbox = None
                            self._ready.clear()

    def wait_for_monitors(self, timeout=5):
        deadline = time.monotonic() + timeout
        for name, ready in self._monitor_ready.items():
            if not ready.wait(max(0, deadline - time.monotonic())):
                raise TimeoutError(f'no {name} subscription')

    def send_monitor(self, name, data):
        with self._lock:
            outbox = self._monitors.get(name)
        if outbox is None:
            raise RuntimeError(f'no active {name} subscription')
        outbox.put(bytes(data))

    def wait_for_stream(self, timeout=5):
        if not self._ready.wait(timeout):
            raise TimeoutError("no digitizer subscription")

    def send(self, data, *, chunk_sizes=None, delay=0):
        """Schedule wire writes; delay is seconds between enqueued chunks."""
        with self._lock:
            outbox = self._outbox
        if outbox is None:
            raise RuntimeError("no active digitizer subscription")
        for chunk in (fragments(data, chunk_sizes) if chunk_sizes is not None else (data,)):
            outbox.put(bytes(chunk))
            if delay:
                time.sleep(delay)

    def end_stream(self):
        with self._lock:
            if self._outbox is not None:
                self._outbox.put(EOF)

    def disconnect(self):
        """Simulate connection loss, not a normal pen-up."""
        with self._lock:
            transports = tuple(self._transports)
        for transport in transports:
            transport.close()

    def close(self):
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        self.end_stream()
        self.disconnect()
        if self._acceptor is not None:
            self._acceptor.join(3)
        with self._lock:
            workers = tuple(self._workers)
        for worker in workers:
            worker.join(3)
        if any(worker.is_alive() for worker in workers):
            raise RuntimeError("emulator worker failed to stop")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=2222)
    parser.add_argument('--interval', type=float, default=0.025,
                        help='seconds between digitizer reports')
    parser.add_argument('--burst', action='store_true', help='send whole strokes as one write')
    args = parser.parse_args()
    if args.interval < 0:
        parser.error('--interval must be nonnegative')
    with KindleStub(args.port) as stub:
        print(f'Simulated Kindle: {HOST}:{stub.port}, user={USER}, password={PASSWORD}', flush=True)
        print('Waiting for digitizer subscription; Ctrl+C to exit.', flush=True)
        digitizer = Digitizer()
        try:
            while True:
                try:
                    stub.wait_for_stream(timeout=0.5)
                except TimeoutError:
                    continue
                reports = list(digitizer.stroke())
                try:
                    if args.burst:
                        stub.send(b''.join(reports))
                    else:
                        for report in reports:
                            stub.send(report)
                            time.sleep(args.interval)
                except RuntimeError:
                    continue  # client disconnected during the demo
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
