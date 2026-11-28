"""Verbose unittest baseline runner with expected-failure diagnostics."""
import sys
import unittest


class BaselineResult(unittest.TextTestResult):
    def addExpectedFailure(self, test, err):
        # A missing API, network timeout or other unexpected exception is not
        # evidence that the intended invariant failed. Treat it as an error.
        if not issubclass(err[0], AssertionError):
            self.addError(test, err)
        else:
            super().addExpectedFailure(test, err)

    def printErrors(self):
        super().printErrors()
        self.printErrorList('EXPECTED FAILURE', self.expectedFailures)


def main():
    suite = unittest.defaultTestLoader.discover('tests', top_level_dir='.')
    result = unittest.TextTestRunner(verbosity=2, resultclass=BaselineResult).run(suite)
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == '__main__':
    sys.exit(main())
