"""One controller owns a drawing session; workers report facts, never stop it."""
from __future__ import annotations

import queue
import threading


class TabletSession:
    """Single-use resource scope, controlled by the thread calling start/close.

    Only request_stop() and the failure callback cross thread boundaries.
    Neither performs cleanup. The dispatcher owns the handler until joined.
    """

    def __init__(self, config, connector, backend_factory, handler_factory,
                 setup, restore, clear_screen=False, *, heartbeat=None, heartbeat_interval=5):
        self.config = config
        self.connector = connector
        self._backend_factory = backend_factory
        self._handler_factory = handler_factory
        self._setup = setup
        self._restore = restore
        self._clear_screen = clear_screen
        self._heartbeat = heartbeat
        self._heartbeat_interval = heartbeat_interval
        self._stop_requested = threading.Event()
        self._failures = queue.Queue()
        self._owner = None
        self._restore_pending = False
        self._connected = False
        self._started = False
        self.closed = False

    def request_stop(self):
        """Safe from a signal handler, GUI thread or worker; no I/O here."""
        self._stop_requested.set()

    def _failed(self, reason):
        self._failures.put(reason)
        self.request_stop()

    def _check_owner(self):
        if self._owner != threading.get_ident():
            raise RuntimeError("Session lifecycle belongs to its controller thread")

    def start(self):
        """Acquire resources once; caller must close even on partial startup."""
        if self._started or self.closed:
            raise RuntimeError("A drawing session cannot be reused")
        self._started = True
        self._owner = threading.get_ident()
        if self._stop_requested.is_set():
            return False
        self.connector.connect()
        self._connected = True
        if self._stop_requested.is_set():
            return False
        # Mark restoration necessary BEFORE issuing a potentially partial setup.
        if self._clear_screen:
            self._restore_pending = True
            if self._setup(self.connector) is False:
                raise RuntimeError("Could not request Kindle tablet mode")
        if self._stop_requested.is_set():
            return False
        backend = self._backend_factory()
        capabilities = self.connector.prepare_streaming()
        handler = self._handler_factory(self.config, backend, capabilities)
        self.connector.on_pen = handler.on_pen
        self.connector.on_control = handler.on_control
        self.connector.on_failure = self._failed
        if self._stop_requested.is_set():
            return False
        self.connector.start_streaming()
        return not self._stop_requested.is_set()

    def wait(self):
        self._check_owner()
        if self._heartbeat is None:
            self._stop_requested.wait()
            return
        while not self._stop_requested.wait(self._heartbeat_interval):
            try:
                self._heartbeat()
            except Exception as exc:
                self._failed(f"Tablet screen heartbeat failed: {exc}")

    def failures(self):
        """Controller collects worker reports, including final-release errors."""
        self._check_owner()
        reports = []
        while True:
            try:
                reports.append(self._failures.get_nowait())
            except queue.Empty:
                return reports

    def close(self):
        self._check_owner()
        if self.closed:
            return
        self.request_stop()
        try:
            if self._connected:
                # Cancel the input pipeline first. Restoration still needs SSH.
                self.connector.request_stop()
                try:
                    if self._restore_pending:
                        self._restore_pending = False
                        if self._restore(self.connector) is False:
                            self._failures.put("Kindle UI restoration could not be confirmed")
                finally:
                    self.connector.stop()
                    self._connected = False
        finally:
            # Never claim closed or clear callbacks if a worker is still alive.
            if not self._connected:
                self.connector.on_pen = None
                self.connector.on_control = None
                self.connector.on_failure = None
                self.closed = True
