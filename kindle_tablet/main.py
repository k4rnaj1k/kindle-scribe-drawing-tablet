from __future__ import annotations

"""Main entry point for kindle-tablet.

Connects to a Kindle Scribe via SSH, reads pen/touch input events,
and injects them as tablet input on the host machine.
"""

import argparse
import gc
import logging
import signal
import sys
import threading
import time
from pathlib import Path

# Disable cyclic GC to avoid periodic pauses during pen streaming.
# PenState/TouchState objects don't form reference cycles, so refcounting
# is sufficient for cleanup.
gc.disable()

from .config import (Config, KindleConfig, TabletConfig, CONFIG_PATH,
                     load_config, save_config, validate_tablet)
from .calibration import Calibration, DeviceCapabilities
from .connector import KindleConnector
from .session import TabletSession
from .koreader_screen import ScreenLease, RENEW_SECONDS
from .events import ControlCode, PenFrame, SHORTCUT_UNDO, SHORTCUT_REDO, \
    SHORTCUT_BRUSH_SMALLER, SHORTCUT_BRUSH_BIGGER, SHORTCUT_SAVE, SHORTCUT_SLASH

log = logging.getLogger("kindle_tablet")

def create_input_backend():
    """Create the platform-specific input backend."""
    if sys.platform == "darwin":
        from .input_macos import MacOSInput
        return MacOSInput()
    elif sys.platform == "win32":
        from .input_windows import WindowsInput
        return WindowsInput()
    else:
        raise RuntimeError(f"Unsupported platform: {sys.platform}")


class TabletHandler:
    """Translates Kindle pen/touch events to host input."""

    def __init__(self, config: Config, backend,
                 capabilities: DeviceCapabilities | None = None):
        self.config = config
        self.backend = backend
        self._pen_was_touching = False
        self._pen_was_button1 = False
        self._pen_was_in_range = False
        self._last_position = (0.0, 0.0)
        self._capabilities = (capabilities if capabilities is not None
                              else DeviceCapabilities.from_config(config.tablet))
        self._rotation = 0
        self._compute_mapping()

    def _compute_mapping(self) -> None:
        self._calibration = Calibration.build(self.config.tablet, self._capabilities,
                                              self.backend.screen_width, self.backend.screen_height,
                                              self._rotation)
        c = self._calibration
        log.info("Mapping: kindle %dx%d -> %.0fx%.0f px (offset %.0f,%.0f, scale %.4f)",
                 c.width, c.height, c.width * c.scale, c.height * c.scale,
                 c.offset_x, c.offset_y, c.scale)

    def map_coords(self, kindle_x: int, kindle_y: int) -> tuple[float, float]:
        return self._calibration.map_coords(kindle_x, kindle_y)

    def map_pressure(self, raw_pressure: int, touching: bool = False) -> float:
        return self._calibration.map_pressure(raw_pressure, touching)

    def map_tilt(self, raw_tilt: int) -> float:
        return self._calibration.map_tilt(raw_tilt)

    def on_pen(self, pen: PenFrame) -> None:
        """Handle a pen state update."""
        self._last_position = self.map_coords(pen.x, pen.y)
        if not pen.in_range:
            # Ordinary proximity exit preserves the existing backend contract.
            x, y = self._last_position
            if self._pen_was_button1:
                self.backend.button_up(x, y)
                self._pen_was_button1 = False
            if hasattr(self.backend, "pen_leave"):
                self.backend.pen_leave(x, y)
            else:
                self.backend.pen_up(x, y)
            self._pen_was_touching = False
            self._pen_was_in_range = False
            return

        self._pen_was_in_range = True
        x, y = self._last_position
        pressure = self.map_pressure(pen.pressure, touching=pen.touching)
        tilt_x, tilt_y = self._calibration.map_tilt_pair(pen.tilt_x, pen.tilt_y)
        eraser = pen.eraser

        # Handle stylus button (right-click)
        if pen.button1 and not self._pen_was_button1:
            self._pen_was_button1 = True
            self.backend.button_down(x, y)
        elif not pen.button1 and self._pen_was_button1:
            self.backend.button_up(x, y)
            self._pen_was_button1 = False

        # Handle pen touch (left-click / draw)
        if pen.touching and not self._pen_was_touching:
            self._pen_was_touching = True
            if hasattr(self.backend, "pen_down"):
                self.backend.pen_down(x, y, pressure, tilt_x, tilt_y, eraser)
        elif not pen.touching and self._pen_was_touching:
            self.backend.pen_up(x, y)
            self._pen_was_touching = False
        else:
            # Hovering or dragging - send move with current pressure
            self.backend.move(x, y, pressure, tilt_x, tilt_y, eraser)

    def on_control(self, code: int, value: int) -> None:
        """Handle a control message (rotation change, shortcut, etc.) from tablet-ui."""
        if code == ControlCode.CTRL_ROTATION:
            if value not in (0, 90, 180, 270):
                log.warning("Ignoring unsupported rotation: %s", value)
                return
            self._rotation = value
            self._compute_mapping()
        elif code == ControlCode.CTRL_SHORTCUT:
            shortcut_names = {
                SHORTCUT_UNDO:          "Undo",
                SHORTCUT_REDO:          "Redo",
                SHORTCUT_BRUSH_SMALLER: "Brush smaller",
                SHORTCUT_BRUSH_BIGGER:  "Brush bigger",
                SHORTCUT_SAVE:          "Save",
                SHORTCUT_SLASH:         "Slash (/)",
            }
            log.info("Shortcut: %s (%d)",
                     shortcut_names.get(value, "unknown"), value)
            if hasattr(self.backend, "send_shortcut"):
                self.backend.send_shortcut(value)
            else:
                log.warning("Backend does not support send_shortcut()")
        elif code == ControlCode.CTRL_DISCONNECT:
            self.release_input()

    def release_input(self) -> None:
        """Called by the output owner, never concurrently with on_pen()."""
        x, y = self._last_position
        # Try both independent releases even if the backend fails one of them.
        try:
            if self._pen_was_button1:
                self.backend.button_up(x, y)
                self._pen_was_button1 = False
        finally:
            if self._pen_was_in_range or self._pen_was_touching:
                if hasattr(self.backend, "pen_leave"):
                    self.backend.pen_leave(x, y)
                elif self._pen_was_touching:
                    self.backend.pen_up(x, y)
                self._pen_was_touching = False
                self._pen_was_in_range = False


# In the manual clear-screen fallback only, seed the existing native rotation
# file before changing the screen. KOReader's rotation direction is reversed.
# The deployed native application retains complete ownership of its own state.
_TABLET_MODE_PROBE = """\
if test -x /mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh; then
    echo ok
elif [ -f /mnt/us/koreader/patches/2-tablet-screen.lua ] && ! pidof tablet-ui >/dev/null 2>&1; then
    echo koreader-screen
elif [ -f /mnt/us/koreader/patches/2-tablet-rotation.lua ] &&
     [ -f /tmp/koreader-rotation ] && ! pidof tablet-ui >/dev/null 2>&1; then
    case "$(cat /tmp/koreader-rotation 2>/dev/null)" in
        0) angle=0 ;;
        90) angle=270 ;;
        180) angle=180 ;;
        270) angle=90 ;;
        *) angle= ;;
    esac
    if [ -n "$angle" ] && printf '%s\\n' "$angle" > /tmp/tablet-rotation; then
        printf 'rotation:%s\\n' "$angle"
    fi
fi
"""


def setup_kindle_tablet_mode(connector: KindleConnector) -> bool:
    """Select native tablet mode, KOReader overlay, or the legacy fallback."""
    try:
        ssh = connector._ssh
        if ssh:
            # Use the tablet-mode.sh script if deployed, otherwise do it manually
            _, stdout, _ = ssh.exec_command(_TABLET_MODE_PROBE)
            result = stdout.read().decode().strip()
            if result == "ok":
                ssh.exec_command(
                    "/mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh start &"
                )
                log.info("Started tablet mode via KUAL extension script.")
            elif result == "koreader-screen":
                # Record the lease before requesting it, including partial setup.
                connector._screen_lease = ScreenLease()
                connector._screen_lease.start(ssh)
                connector._native_rotation = False
                log.info("KOReader blank screen acknowledged.")
            else:
                # Manual fallback: stop framework and clear screen
                if result.startswith("rotation:"):
                    log.info("Initial clear-screen rotation from KOReader: %s",
                             result[len("rotation:"):])
                ssh.exec_command("stop lab126_gui 2>/dev/null")
                ssh.exec_command(
                    "lipc-set-prop com.lab126.pillow disableEnablePillow disable 2>/dev/null"
                )
                time.sleep(1)
                ssh.exec_command("eips -c")
                ssh.exec_command('eips 5 20 "Tablet mode active"')
                ssh.exec_command('eips 5 22 "Press Ctrl+C on host to exit"')
                log.info("Kindle framework stopped, screen cleared.")
            return True
    except Exception as e:
        log.warning("Could not set up tablet mode on Kindle: %s", e)
    return False


# Keep the original recovery commands, but don't invoke a missing extension.
# A running framework is also a successful restart (e.g. native stop did it).
# Attempt each recovery step even if the preceding step failed.
_RESTORE_COMMAND = """\
result=0
if [ -x /mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh ]; then
    /mnt/us/extensions/kindle-tablet/bin/tablet-mode.sh stop || result=1
fi
start lab126_gui || status lab126_gui | grep -q 'start/running' || result=2
lipc-set-prop com.lab126.pillow disableEnablePillow enable || result=3
exit "$result"
"""
_RESTORE_TIMEOUT = 15.0


def restore_kindle(connector: KindleConnector) -> bool:
    """Wait for remote recovery before the session owner closes SSH."""
    try:
        ssh = connector._ssh
        if ssh:
            if connector._screen_lease is not None:
                connector._screen_lease.stop(ssh)
                log.info("KOReader blank screen closed.")
                return True
            # Redirect output: a native helper may inherit its parent's file
            # descriptors, and recovery must not block on reading stream EOF.
            _, stdout, _ = ssh.exec_command(
                "{\n" + _RESTORE_COMMAND + "} >/dev/null 2>&1",
                timeout=_RESTORE_TIMEOUT,
            )
            channel = stdout.channel
            try:
                deadline = time.monotonic() + _RESTORE_TIMEOUT
                while not channel.exit_status_ready():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Kindle UI restoration did not finish")
                    time.sleep(min(0.05, remaining))
                status = channel.recv_exit_status()
                if status != 0:
                    step = {1: "native tablet stop", 2: "framework restart",
                            3: "Pillow re-enable"}.get(status, "unknown or missing exit status")
                    log.warning("Kindle UI restoration failed: %s (remote exit %s)",
                                step, status)
                    return False
            finally:
                channel.close()
            log.info("Kindle UI restoration command completed.")
            return True
    except Exception as e:
        log.warning("Could not restore Kindle UI: %s", e)
    return False


def create_session(cfg: Config, clear_screen=False) -> TabletSession:
    connector = KindleConnector(cfg, native_rotation=clear_screen)

    def renew_screen():
        if connector._screen_lease is not None:
            connector._screen_lease.renew(connector._ssh)

    return TabletSession(cfg, connector, create_input_backend, TabletHandler,
                         setup_kindle_tablet_mode, restore_kindle, clear_screen,
                         heartbeat=renew_screen if clear_screen else None,
                         heartbeat_interval=RENEW_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Use your Kindle Scribe as a drawing tablet"
    )
    parser.add_argument("--host", help="Kindle IP address")
    parser.add_argument("--port", type=int, help="SSH port (default: 22)")
    parser.add_argument("--user", help="SSH username (default: root)")
    parser.add_argument("--password", help="SSH password")
    parser.add_argument("--key", help="SSH private key path")
    parser.add_argument("--mode", choices=["ssh", "tcp"],
                        help="Connection mode (default: ssh)")
    parser.add_argument("--pen-device", help="Pen input device path on Kindle")
    parser.add_argument("--pressure-curve", type=float,
                        help="Pressure curve (0.1-3.0, default: 0.7)")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH,
                        help=f"Config file path (default: {CONFIG_PATH})")
    parser.add_argument("--save-config", action="store_true",
                        help="Save current settings to config file")
    parser.add_argument("--list-devices", action="store_true",
                        help="List input devices on the Kindle and exit")
    parser.add_argument("--clear-screen", action="store_true",
                        help="Clear the Kindle screen on connect")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # Load config
    cfg = load_config(args.config)

    # Apply CLI overrides
    if args.host:
        cfg.kindle.host = args.host
    if args.port:
        cfg.kindle.port = args.port
    if args.user:
        cfg.kindle.username = args.user
    if args.password:
        cfg.kindle.password = args.password
    if args.key:
        cfg.kindle.key_path = args.key
    if args.mode:
        cfg.mode = args.mode
    if args.pen_device:
        cfg.pen_device = args.pen_device
    if args.pressure_curve is not None:
        cfg.tablet.pressure_curve = args.pressure_curve

    try:
        validate_tablet(cfg.tablet)
    except ValueError as exc:
        parser.error(str(exc))

    if args.save_config:
        save_config(cfg, args.config)

    # Device listing does not acquire drawing-session resources.
    if args.list_devices:
        connector = KindleConnector(cfg)
        try:
            connector.connect()
            devices = connector.detect_devices()
            print("\nInput devices on Kindle:")
            for evname, devname in devices.items():
                print(f"  /dev/input/{evname} -> {devname}")
        except Exception as e:
            log.error("Could not list devices: %s", e)
            sys.exit(1)
        finally:
            connector.stop()
        return

    session = create_session(cfg, args.clear_screen)

    def on_signal(signum, frame):
        session.request_stop()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    status = 0
    try:
        if session.start():
            print("\n  Kindle Tablet active!")
            print(f"  Mode: {cfg.mode} | Pen: {session.connector.pen_device}")
            print("  Press Ctrl+C to stop.\n")
            if args.save_config:
                save_config(cfg, args.config)
            session.wait()
    except Exception as e:
        log.error("Error: %s", e)
        status = 1
    finally:
        try:
            session.close()
        except Exception as e:
            log.error("Session cleanup failed: %s", e)
            status = 1
        for reason in session.failures():
            log.error("Session failed: %s", reason)
            status = 1
        print("Kindle Tablet stopped." if session.closed else "Kindle Tablet cleanup incomplete.")
    if status:
        sys.exit(status)


if __name__ == "__main__":
    main()
