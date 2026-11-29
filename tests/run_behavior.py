"""Strict baseline runner: unexpected errors, skips and thread crashes fail."""
import sys
import threading
import traceback
import unittest


class BaselineResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.thread_errors = []
        self._thread_lock = threading.Lock()
        self._active_test = None

    def capture_thread(self, args):
        # Preserve the original exception and traceback; do not let an
        # expectedFailure annotation absorb a crash in a different thread.
        with self._thread_lock:
            self.thread_errors.append((self._active_test, args.thread.name,
                                       (args.exc_type, args.exc_value, args.exc_traceback)))

    def startTest(self, test):
        with self._thread_lock:
            self._active_test = test
        super().startTest(test)

    def stopTest(self, test):
        with self._thread_lock:
            self._active_test = None
        super().stopTest(test)

    def addExpectedFailure(self, test, err):
        if not issubclass(err[0], AssertionError):
            self.addError(test, err)
        else:
            super().addExpectedFailure(test, err)

    def wasSuccessful(self):
        return super().wasSuccessful() and not self.thread_errors and not self.skipped

    def printErrors(self):
        super().printErrors()
        self.printErrorList('EXPECTED FAILURE', self.expectedFailures)
        with self._thread_lock:
            failures = tuple(self.thread_errors)
        for test, name, err in failures:
            self.stream.writeln(f'BACKGROUND THREAD ERROR: {name} (during {test})')
            self.stream.writeln(''.join(traceback.format_exception(*err)))


class BaselineRunner(unittest.TextTestRunner):
    def run(self, test):
        # Install once for the run, rather than swapping hooks while workers
        # are live. Restore even if the suite itself raises.
        original = threading.excepthook
        result = self._makeResult()
        threading.excepthook = result.capture_thread
        try:
            # TextTestRunner normally creates its own result. Reuse this one.
            self._makeResult = lambda: result
            return super().run(test)
        finally:
            threading.excepthook = original
            del self._makeResult


def main():
    suite = unittest.defaultTestLoader.discover('tests', top_level_dir='.')
    result = BaselineRunner(verbosity=2, resultclass=BaselineResult).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
