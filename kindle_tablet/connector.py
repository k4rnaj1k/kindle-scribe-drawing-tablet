from __future__ import annotations

"""Kindle connection manager - SSH and TCP streaming modes."""

import logging
import queue
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

import paramiko

from .config import Config, KindleConfig
from .calibration import DeviceCapabilities
from .events import ControlCode, EventParser
from .dispatch import DispatchQueue, same_idle_hover

log = logging.getLogger(__name__)

# Script to detect input devices on the Kindle
DETECT_DEVICES_SCRIPT = r"""
for dev in /sys/class/input/event*/device; do
    evdev=$(basename $(dirname "$dev"))
    name=$(cat "$dev/name" 2>/dev/null || echo "unknown")
    echo "$evdev:$name"
done
"""

# Script to read digitizer capabilities (axis ranges)
READ_CAPS_SCRIPT = r"""
DEVICE="$1"
for axis in 00 01 18 1a 1b; do
    absfile="/sys/class/input/${DEVICE}/device/abs_${axis}"
    if [ -f "${absfile}/max" ]; then
        echo "${axis}:$(cat ${absfile}/min):$(cat ${absfile}/max)"
    fi
done
"""


# Select one orientation publisher per session. Native tablet-ui writes an
# append-only log; KOReader publishes a replacement snapshot in its own file.
NATIVE_ROTATION_READ = 'cat /tmp/tablet-rotation 2>/dev/null | tail -n1'
ROTATION_PROBE = (
    'if [ -f /mnt/us/koreader/patches/2-tablet-rotation.lua ] && '
    '[ -f /tmp/koreader-rotation ] && ! pidof tablet-ui >/dev/null 2>&1; then '
    "printf 'koreader:'; cat /tmp/koreader-rotation 2>/dev/null; "
    f'else {NATIVE_ROTATION_READ}; fi'
)
NATIVE_ROTATION_MONITOR = 'touch /tmp/tablet-rotation && tail -n 1 -f /tmp/tablet-rotation'
# Emit a snapshot (including duplicates) every second. This handles truncation
# and replacement without tailing the wrong inode; heartbeat writes also let
# a broken SSH output pipe terminate the remote loop even when angle is static.
KOREADER_ROTATION_MONITOR = (
    'while [ -f /mnt/us/koreader/patches/2-tablet-rotation.lua ]; do '
    'angle=$(cat /tmp/koreader-rotation 2>/dev/null) || angle=; '
    "printf '%s\\n' \"$angle\" || exit; sleep 1; done"
)


def ssh_connect_kwargs(kindle: KindleConfig) -> dict:
    """Shared SSH authentication options for streaming and maintenance."""
    connect_kwargs: dict = {
        "hostname": kindle.host,
        "port": kindle.port,
        "username": kindle.username,
        "timeout": 10,
    }

    if kindle.key_path:
        connect_kwargs["key_filename"] = kindle.key_path
    elif kindle.password:
        connect_kwargs["password"] = kindle.password
    else:
        # Try default key locations
        default_key = Path.home() / ".ssh" / "id_rsa"
        if default_key.exists():
            connect_kwargs["key_filename"] = str(default_key)

    return connect_kwargs


class KindleConnector:
    """Own the transport, cancellation signal and worker lifetimes.

    Lifecycle calls (connect/start_streaming/stop) belong to one controller
    and must be serialized by that caller. Workers own their individual I/O
    resources; they never publish handles or perform session cleanup. Workers
    may signal cancellation on queue overflow, exactly like request_stop().
    """

    def __init__(self, config: Config, on_pen: Callable | None = None,
                 on_control: Callable | None = None, *, native_rotation=False):
        self.config = config
        self._native_rotation = native_rotation
        self._screen_lease = None  # controller-owned optional KOReader overlay
        self.on_pen = on_pen
        self.on_control = on_control
        self._ssh: paramiko.SSHClient | None = None
        self._threads: list[threading.Thread] = []
        self.on_failure: Callable | None = None
        self._reset_stream()

    def _reset_stream(self) -> None:
        """Only the controller may replace state, after every worker has joined."""
        self._cancel = threading.Event()
        self._cancel.set()
        self._prepared = False
        self.pen_device = ""
        self.capabilities = None
        self.parser = EventParser(arch_bits=32)
        self._dispatch_queue = DispatchQueue()
        self._overload_lock = threading.Lock()
        # Readiness is a notification, not a transfer of resource ownership.
        self._ready = {name: threading.Event() for name in
                       ("pen", "rotation", "shortcut")}

    @property
    def _running(self) -> bool:
        return not self._cancel.is_set()

    @_running.setter
    def _running(self, value: bool) -> None:
        if value:
            self._cancel.clear()
        else:
            self._cancel.set()

    @staticmethod
    def _close_resource(resource) -> None:
        try:
            resource.close()
        except Exception as exc:
            log.warning("Resource close failed: %s", exc)

    @contextmanager
    def _worker_channel(self, command: str, name: str):
        """Acquire/use/release a channel in the same worker, including startup.

        The controller may close its parent transport to interrupt an opening
        or blocked channel, but never owns or closes this child handle.
        """
        channel = None
        ready = self._ready[name]
        try:
            if not self._running:
                yield None
                return
            ssh = self._ssh
            channel = ssh.get_transport().open_session(timeout=5)
            if not self._running:
                yield None
                return
            channel.settimeout(0.25)
            channel.exec_command(command)
            if not self._running:
                yield None
                return
            ready.set()
            yield channel
        finally:
            ready.clear()
            if channel is not None:
                self._close_resource(channel)

    def _recv(self, resource, size: int) -> bytes:
        """Poll cancellation between bounded reads; timeout is not EOF."""
        while self._running:
            try:
                data = resource.recv(size)
            except socket.timeout:
                continue
            return data if self._running else b""
        return b""

    def connect(self) -> None:
        """Establish SSH connection to the Kindle."""
        if self._ssh is not None or self._threads:
            raise RuntimeError("Stop the previous connection before connecting")
        ssh = paramiko.SSHClient()

        connect_kwargs = ssh_connect_kwargs(self.config.kindle)

        log.info("Connecting to Kindle at %s:%d...", self.config.kindle.host,
                 self.config.kindle.port)
        try:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(**connect_kwargs)
        except BaseException:
            self._close_resource(ssh)
            raise
        self._ssh = ssh

        # Disable Nagle on the SSH transport socket to reduce latency for
        # small pen event packets.
        try:
            transport = self._ssh.get_transport()
            if transport is not None:
                transport.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception as e:
            log.warning("Could not set TCP_NODELAY on SSH transport: %s", e)

        log.info("Connected to Kindle.")

    def detect_devices(self) -> dict[str, str]:
        """Detect input devices on the Kindle. Returns {event_name: device_name}."""
        if not self._ssh:
            raise RuntimeError("Not connected")

        _, stdout, _ = self._ssh.exec_command(DETECT_DEVICES_SCRIPT)
        devices = {}
        for line in stdout.read().decode().strip().split("\n"):
            if ":" in line:
                evname, devname = line.split(":", 1)
                devices[evname] = devname
                log.info("Found device: /dev/input/%s -> %s", evname, devname)
        return devices

    def auto_detect_pen_device(self) -> str:
        """Try to auto-detect the pen digitizer device path."""
        devices = self.detect_devices()
        # Look for Wacom-like device names
        pen_keywords = ["wacom", "stylus", "pen", "digitizer", "ntx_event"]
        for evname, devname in devices.items():
            lower = devname.lower()
            for kw in pen_keywords:
                if kw in lower:
                    path = f"/dev/input/{evname}"
                    log.info("Auto-detected pen device: %s (%s)", path, devname)
                    return path

        # Fallback: list all and let user choose
        log.warning("Could not auto-detect pen device. Available devices:")
        for evname, devname in devices.items():
            log.warning("  /dev/input/%s -> %s", evname, devname)
        raise RuntimeError(
            "Could not auto-detect pen device. Set pen_device in config. "
            f"Available: {devices}"
        )

    def read_device_caps(self, device_path: str) -> dict[str, tuple[int, int]]:
        """Read axis min/max from the device. Returns {axis_name: (min, max)}."""
        if not self._ssh:
            raise RuntimeError("Not connected")

        evname = device_path.split("/")[-1]
        _, stdout, _ = self._ssh.exec_command(
            f'for axis in 00 01 18 1a 1b; do '
            f'  absfile="/sys/class/input/{evname}/device/abs_${{axis}}"; '
            f'  if [ -f "${{absfile}}/max" ]; then '
            f'    echo "${{axis}}:$(cat ${{absfile}}/min):$(cat ${{absfile}}/max)"; '
            f'  fi; '
            f'done'
        )
        axis_map = {"00": "x", "01": "y", "18": "pressure", "1a": "tilt_x", "1b": "tilt_y"}
        caps = {}
        for line in stdout.read().decode().strip().split("\n"):
            parts = line.strip().split(":")
            if len(parts) == 3:
                axis_hex, min_val, max_val = parts
                name = axis_map.get(axis_hex, axis_hex)
                caps[name] = (int(min_val), int(max_val))
                log.info("  %s: min=%s max=%s", name, min_val, max_val)
        return caps

    def discover_capabilities(self, device_path: str) -> DeviceCapabilities:
        """Discover hardware ranges without modifying persisted preferences."""
        try:
            reported = self.read_device_caps(device_path)
        except Exception as exc:
            log.warning("Could not read device caps, using configured fallback: %s", exc)
            reported = None
        return DeviceCapabilities.from_config(self.config.tablet, reported)

    def prepare_streaming(self) -> DeviceCapabilities:
        """Discover capabilities before the output owner starts consuming input."""
        if not self._ssh:
            raise RuntimeError("Not connected")
        if self._threads or self._running:
            raise RuntimeError("Stop the previous stream before starting")
        self.pen_device = self.config.pen_device or self.auto_detect_pen_device()
        self.capabilities = self.discover_capabilities(self.pen_device)
        self._prepared = True
        return self.capabilities

    def start_streaming(self) -> None:
        """Start streaming input events from the Kindle."""
        if not self._ssh:
            raise RuntimeError("Not connected")
        if self._threads or self._running:
            raise RuntimeError("Stop the previous stream before starting")
        if not self._prepared:
            self.prepare_streaming()
        self._running = True

        t = threading.Thread(target=self._dispatch_worker, daemon=True, name="dispatcher")
        t.start()
        self._threads.append(t)

        if self.config.mode == "tcp":
            self._start_tcp_streaming()
        else:
            self._start_ssh_streaming()

    def _start_ssh_streaming(self) -> None:
        """Stream events from the Kindle over SSH using raw cat."""
        pen_device = self.pen_device

        # Queue the initial orientation before admitting any pen frames.
        self._start_rotation_monitor()
        if not self._running:
            return
        t = threading.Thread(target=self._ssh_read_loop, args=(pen_device, "pen"),
                             daemon=True, name="pen-reader")
        t.start()
        self._threads.append(t)

        # Monitor shortcut button presses from tablet-ui
        self._start_shortcut_monitor()

    def _ssh_read_loop(self, device: str, device_type: str,
                       parser: EventParser | None = None) -> None:
        """Read events from an SSH channel via cat on the evdev device."""
        if parser is None:
            parser = self.parser

        cmd = f"cat {device}"
        log.info("Starting SSH stream for %s: %s", device_type, cmd)
        reason = "pen stream ended"
        try:
            with self._worker_channel(cmd, "pen") as channel:
                if channel is None:
                    return
                last_recv = 0.0
                last_report = time.monotonic()
                max_recv_gap = 0.0
                max_recv_bytes = 0
                recvs = 0
                while self._running:
                    data = self._recv(channel, parser.event_size * 64)
                    now = time.monotonic()
                    if not data:
                        if not self._running:
                            break
                        log.warning("SSH channel for %s closed", device_type)
                        break

                    if last_recv:
                        gap = (now - last_recv) * 1000.0
                        if gap > max_recv_gap:
                            max_recv_gap = gap
                    last_recv = now
                    recvs += 1
                    if len(data) > max_recv_bytes:
                        max_recv_bytes = len(data)
                    if now - last_report >= 1.0:
                        log.debug("reader[%s]: %d recvs, max_gap=%.1fms, max_bytes=%d",
                                  device_type, recvs, max_recv_gap, max_recv_bytes)
                        last_report = now
                        max_recv_gap = 0.0
                        max_recv_bytes = 0
                        recvs = 0

                    if not self._publish_frames(parser.feed(data)):
                        return
        except Exception as e:
            reason = f"pen stream failed: {e}"
            if self._running:
                log.error("Error reading %s: %s", device_type, e)
        finally:
            self._stream_ended(reason)

    def _publish_frames(self, events) -> bool:
        for event in events:
            if not self._running:
                return False
            if event[0] == "control" and event[1] == ControlCode.CTRL_DISCONNECT:
                # An in-band disconnect is terminal, just like EOF.
                return False
            if not self._publish_event(event):
                return False
        return True

    def _publish_event(self, event) -> bool:
        """Never block a producer or silently discard an event on overflow.

        The first full-queue observation cancels the pipeline. In-flight
        callbacks may finish; the dispatcher alone performs final release.
        The lock is used only on the exceptional path to deduplicate reports.
        """
        if not self._running:
            return False
        try:
            self._dispatch_queue.put_nowait(event)
            return True
        except queue.Full:
            with self._overload_lock:
                if not self._running:
                    return False
                self.request_stop()
            depth, peak, oldest, max_wait = self._dispatch_queue.backlog()
            reason = (f"Input queue overload (capacity={self._dispatch_queue.maxsize}, "
                      f"depth={depth}, peak={peak}, oldest={oldest:.1f}ms, "
                      f"max_wait={max_wait:.1f}ms); cancelling drawing session")
            log.error("%s", reason)
            self._report_failure(reason)
            return False

    def _report_failure(self, reason: str) -> None:
        if self.on_failure is not None:
            self.on_failure(reason)

    def _stream_ended(self, reason: str) -> None:
        if self._publish_event(("control", ControlCode.CTRL_DISCONNECT, 0)):
            self._report_failure(reason)

    def request_stop(self) -> None:
        """Thread-safe cancellation request; only the controller calls stop()."""
        self._cancel.set()

    def _dispatch_worker(self) -> None:
        terminal_delivered = False
        try:
            terminal_delivered = self._dispatch_loop()
        except Exception as exc:
            log.exception("Dispatch failed")
            self._report_failure(f"dispatch failed: {exc}")
        finally:
            # The dispatch thread is the sole owner of input transitions.
            # A terminal message may already have released input; handlers
            # must make this final notification idempotent.
            if not terminal_delivered and self.on_control is not None:
                try:
                    self.on_control(ControlCode.CTRL_DISCONNECT, 0)
                except Exception as exc:
                    log.exception("Final input release failed")
                    self._report_failure(f"input release failed: {exc}")

    def _dispatch_loop(self) -> bool:
        """Dispatch queued events to callbacks, coalescing redundant move events.

        Runs in its own thread so HID writes never block the reader thread.
        Preserve every contact sample and state/control transition. Only
        consecutive position-only idle hover moves may be collapsed, and never
        the first frame of a new hover state. A dequeued barrier is kept locally
        instead of being put back at the tail of the queue.
        """
        # Diagnostics: track max queue depth, slow HID writes, and gaps between
        # dispatched events. Log a summary once per second.
        last_report = time.monotonic()
        max_qsize = 0
        slow_writes = 0
        max_write_ms = 0.0
        coalesced = 0
        dispatched = 0
        last_dispatch_time = 0.0
        max_gap_ms = 0.0
        pending = None
        previous_pen = None
        terminal = False

        while self._running:
            try:
                if pending is None:
                    item = self._dispatch_queue.get(timeout=0.1)
                else:
                    item, pending = pending, None
            except queue.Empty:
                now = time.monotonic()
                if now - last_report >= 1.0:
                    if dispatched > 0:
                        log.debug(
                            "dispatch: %d events, max_q=%d, coalesced=%d, "
                            "max_write=%.1fms, slow_writes=%d, max_gap=%.1fms",
                            dispatched, max_qsize, coalesced,
                            max_write_ms, slow_writes, max_gap_ms)
                        self._log_backlog()
                    last_report = now
                    max_qsize = 0
                    slow_writes = 0
                    max_write_ms = 0.0
                    coalesced = 0
                    dispatched = 0
                    max_gap_ms = 0.0
                continue

            if not self._running or terminal:
                continue
            qsize = self._dispatch_queue.qsize()
            if qsize > max_qsize:
                max_qsize = qsize

            ev_type = item[0]

            if ev_type == "pen":
                pen_state = item[1]
                # Never merge across an edge. Preserve the first frame after
                # a control or pen-state transition as well as all contact.
                if same_idle_hover(previous_pen, pen_state):
                    # Bound work per callback even with a continuous producer.
                    for _ in range(64):
                        try:
                            next_item = self._dispatch_queue.get_nowait()
                        except queue.Empty:
                            break
                        if (next_item[0] == "pen"
                                and same_idle_hover(pen_state, next_item[1])):
                            pen_state = next_item[1]
                            coalesced += 1
                        else:
                            # Preserve the original dequeue order, including
                            # a barrier followed by concurrently enqueued input.
                            pending = next_item
                            break
                previous_pen = pen_state
                if self.on_pen and self._running:
                    t0 = time.monotonic()
                    self.on_pen(pen_state)
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if elapsed_ms > max_write_ms:
                        max_write_ms = elapsed_ms
                    if elapsed_ms > 5.0:
                        slow_writes += 1
                    dispatched += 1
                    if last_dispatch_time:
                        gap_ms = (t0 - last_dispatch_time) * 1000.0
                        if gap_ms > max_gap_ms:
                            max_gap_ms = gap_ms
                    last_dispatch_time = t0

            elif ev_type == "control":
                previous_pen = None
                if self._running:
                    if self.on_control:
                        self.on_control(item[1], item[2])
                    if item[1] == ControlCode.CTRL_DISCONNECT:
                        terminal = True

            now = time.monotonic()
            if now - last_report >= 1.0:
                if dispatched > 0:
                    log.debug(
                        "dispatch: %d events, max_q=%d, coalesced=%d, "
                        "max_write=%.1fms, slow_writes=%d, max_gap=%.1fms",
                        dispatched, max_qsize, coalesced,
                        max_write_ms, slow_writes, max_gap_ms)
                    self._log_backlog()
                last_report = now
                max_qsize = 0
                slow_writes = 0
                max_write_ms = 0.0
                coalesced = 0
                dispatched = 0
                max_gap_ms = 0.0
        return terminal

    def _log_backlog(self) -> None:
        if log.isEnabledFor(logging.DEBUG):
            depth, peak, oldest, max_wait = self._dispatch_queue.backlog()
            log.debug("backlog: depth=%d, peak=%d, oldest=%.1fms, max_wait=%.1fms",
                      depth, peak, oldest, max_wait)

    @staticmethod
    def _rotation_angle(raw, koreader):
        try:
            angle = int(raw)
        except ValueError:
            return None
        if angle not in (0, 90, 180, 270):
            return None
        # KOReader's logical direction is opposite the native tablet-ui
        # convention. Keep the calibration API and native protocol unchanged.
        return (-angle) % 360 if koreader else angle

    def _initial_rotation(self):
        koreader = False
        angle = None
        try:
            command = (NATIVE_ROTATION_READ if self._native_rotation or self.config.mode == "tcp"
                       else ROTATION_PROBE)
            stdin, stdout, stderr = self._ssh.exec_command(command, timeout=5)
            try:
                initial = stdout.read(128).decode().strip()
            finally:
                # A short-lived probe is owned by the caller, even on timeout.
                channel = getattr(stdout, "channel", None)
                if channel is not None:
                    self._close_resource(channel)
                for resource in (stdin, stdout, stderr):
                    if resource is not None:
                        self._close_resource(resource)
            koreader = initial.startswith("koreader:")
            if koreader:
                initial = initial[len("koreader:"):]
            angle = self._rotation_angle(initial, koreader)
            if angle is not None and self._running:
                self._publish_event(("control", ControlCode.CTRL_ROTATION, angle))
        except Exception as exc:
            if self._running:
                log.debug("Initial rotation unavailable: %s", exc)
        return koreader, angle

    def _start_rotation_monitor(self) -> None:
        """Choose the publisher and enqueue its initial angle on the controller."""
        initial = self._initial_rotation()
        if not self._running:
            return
        t = threading.Thread(target=self._rotation_monitor_loop, args=(initial,),
                             daemon=True, name="rotation-monitor")
        t.start()
        self._threads.append(t)

    def _rotation_monitor_loop(self, initial=None) -> None:
        """Read one publisher via a single SSH channel; dispatch valid changes."""
        koreader, last_value = self._initial_rotation() if initial is None else initial
        if not self._running:
            return
        cmd = KOREADER_ROTATION_MONITOR if koreader else NATIVE_ROTATION_MONITOR
        log.info("Starting rotation monitor (%s)", "KOReader" if koreader else "tablet-ui")
        try:
            with self._worker_channel(cmd, "rotation") as channel:
                if channel is None:
                    return
                buf = b""
                while self._running:
                    data = self._recv(channel, 256)
                    if not data:
                        if not self._running:
                            break
                        log.warning("Rotation monitor channel closed")
                        break
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        angle = self._rotation_angle(line, koreader)
                        if angle is not None and angle != last_value:
                            last_value = angle
                            log.info("Rotation file changed: %d", angle)
                            if not self._publish_event(("control", ControlCode.CTRL_ROTATION, angle)):
                                return
        except Exception as e:
            if self._running:
                log.error("Rotation monitor error: %s", e)

    def _start_shortcut_monitor(self) -> None:
        """Monitor /tmp/tablet-shortcut for shortcut button presses written by tablet-ui."""
        t = threading.Thread(target=self._shortcut_monitor_loop,
                             daemon=True, name="shortcut-monitor")
        t.start()
        self._threads.append(t)

    def _shortcut_monitor_loop(self) -> None:
        """Tail /tmp/tablet-shortcut via SSH and dispatch CTRL_SHORTCUT control events."""
        from .events import ControlCode

        log.info("Starting shortcut monitor (tailing /tmp/tablet-shortcut)")

        cmd = '> /tmp/tablet-shortcut && tail -f /tmp/tablet-shortcut'
        try:
            with self._worker_channel(cmd, "shortcut") as channel:
                if channel is None:
                    return
                buf = b""
                while self._running:
                    data = self._recv(channel, 256)
                    if not data:
                        if not self._running:
                            break
                        log.warning("Shortcut monitor channel closed")
                        break
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            shortcut_id = int(line)
                            log.info("Shortcut triggered: %d", shortcut_id)
                            if not self._publish_event(
                                ("control", ControlCode.CTRL_SHORTCUT, shortcut_id)
                            ):
                                return
                        except ValueError:
                            pass
        except Exception as e:
            if self._running:
                log.error("Shortcut monitor error: %s", e)

    def _start_tcp_streaming(self) -> None:
        """Connect to the tablet-daemon running on the Kindle via TCP."""
        stream_port = self.config.kindle.stream_port
        pen_device = self.pen_device

        # Start the daemon only if it is not already running (e.g. launched by
        # tablet-mode.sh).  Always log to /tmp/tablet-daemon.log so errors are
        # visible on the Kindle.
        log.info("Ensuring tablet-daemon is running on Kindle (port %d)...", stream_port)
        self._ssh.exec_command(
            f"pgrep -f 'tablet-daemon' > /dev/null 2>&1 || "
            f"nohup /mnt/us/extensions/kindle-tablet/bin/tablet-daemon "
            f"{pen_device} {stream_port} >> /tmp/tablet-daemon.log 2>&1 &"
        )
        time.sleep(1)  # Give the server a moment to start if it wasn't running

        self._start_rotation_monitor()
        if not self._running:
            return
        t = threading.Thread(target=self._tcp_read_loop, daemon=True, name="tcp-reader")
        t.start()
        self._threads.append(t)

        self._start_shortcut_monitor()

    def _tcp_read_loop(self) -> None:
        """Report all terminal TCP exits, including exhausted startup retries."""
        try:
            self._read_tcp_stream()
        finally:
            self._stream_ended("TCP pen stream ended or failed")

    def _read_tcp_stream(self) -> None:
        """Read events from TCP socket."""
        host = self.config.kindle.host
        port = self.config.kindle.stream_port

        log.info("Connecting to tablet-daemon at %s:%d...", host, port)
        sock = None
        for attempt in range(5):
            if not self._running:
                return
            candidate = None
            try:
                candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                candidate.settimeout(5)
                candidate.connect((host, port))
                candidate.settimeout(0.25)
                candidate.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if not self._running:
                    return
                sock = candidate
                log.info("Connected to tablet-daemon.")
                break
            except (ConnectionRefusedError, socket.timeout):
                log.warning("Connection attempt %d/5 failed, retrying...", attempt + 1)
            except Exception as exc:
                if self._running:
                    log.error("TCP initialization error: %s", exc)
                return
            finally:
                if candidate is not None and sock is not candidate:
                    self._close_resource(candidate)
            if attempt < 4 and self._cancel.wait(1):
                return

        if sock is None:
            log.error("Could not connect to tablet-daemon")
            return

        parser = self.parser
        last_recv = 0.0
        last_report = time.monotonic()
        max_recv_gap = 0.0
        max_recv_bytes = 0
        recvs = 0
        try:
            self._ready["pen"].set()
            while self._running:
                data = self._recv(sock, parser.event_size * 64)
                now = time.monotonic()
                if not data:
                    break

                if last_recv:
                    gap = (now - last_recv) * 1000.0
                    if gap > max_recv_gap:
                        max_recv_gap = gap
                last_recv = now
                recvs += 1
                if len(data) > max_recv_bytes:
                    max_recv_bytes = len(data)
                if now - last_report >= 1.0:
                    log.debug("reader[tcp]: %d recvs, max_gap=%.1fms, max_bytes=%d",
                              recvs, max_recv_gap, max_recv_bytes)
                    last_report = now
                    max_recv_gap = 0.0
                    max_recv_bytes = 0
                    recvs = 0

                if not self._publish_frames(parser.feed(data)):
                    return
        except Exception as e:
            if self._running:
                log.error("TCP read error: %s", e)
        finally:
            self._ready["pen"].clear()
            self._close_resource(sock)

    def stop(self) -> None:
        """Cancel workers and confirm termination before relinquishing ownership.

        Remote process cleanup is best-effort and still uses the existing
        commands. Closing the parent SSH transport interrupts child operations;
        TCP workers observe cancellation through bounded socket reads.
        A timed-out worker remains tracked and prevents a new connection.
        """
        if threading.current_thread() in self._threads:
            raise RuntimeError("A worker cannot stop its own connector")
        self.request_stop()
        ssh = self._ssh
        if ssh is not None:
            try:
                ssh.exec_command(
                    "pkill -f 'tail.*tablet-rotation' 2>/dev/null; "
                    "pkill -f 'tail.*tablet-shortcut' 2>/dev/null"
                )
            except Exception as exc:
                log.warning("Remote monitor cleanup failed: %s", exc)
            if self.config.mode == "tcp":
                try:
                    ssh.exec_command("pkill -f 'tablet-daemon' 2>/dev/null")
                except Exception as exc:
                    log.warning("Remote daemon cleanup failed: %s", exc)
            self._close_resource(ssh)
            self._ssh = None

        deadline = time.monotonic() + 6
        for t in self._threads:
            t.join(timeout=max(0, deadline - time.monotonic()))
        self._threads[:] = [t for t in self._threads if t.is_alive()]
        if self._threads:
            raise TimeoutError("Connector workers still running: " +
                               ", ".join(t.name for t in self._threads))
        self._reset_stream()
        log.info("Disconnected from Kindle.")
