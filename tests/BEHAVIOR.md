# Behavioral baseline (patch 0002)

Apply after `0001-kindle-stub.patch`. This patch adds tests only; it deliberately
preserves existing production defects and does not change the emulator protocol.
The tests require the installed project and Paramiko, as in the previous patch.

## Run

```sh
python3 -m tests.run_behavior
python3 -m coverage erase
python3 -m coverage run --branch --source=kindle_tablet -m tests.run_behavior
python3 -m coverage report -m
python3 -m coverage report --include='*/kindle_tablet/config.py,*/kindle_tablet/events.py,*/kindle_tablet/connector.py,*/kindle_tablet/main.py' -m
```

The full report includes GUI and native injection modules, which intentionally
remain untested. Branch coverage is a different baseline from statement-only
coverage. The CLI discovery subprocess is not necessarily included in coverage.
No physical Kindle or native input backend is required. All test credentials
are synthetic, any real network traffic is loopback-only, and config files
are temporary. Do not run the ordinary CLI in drawing mode for these tests.

## Test boundaries

- `test_behavior_core.py`: real parser, handler and config; exhaustive single
  split positions and 100 seeded chunking trials check framing and final state.
  Historical state preservation is asserted separately at the reader boundary.
- `test_behavior_connector.py`: real connector reader and dispatcher using
  exact scripted recv chunks and a finite preloaded FIFO queue. Also covers
  discovery, capabilities, monitor parsing, TCP retry and cleanup paths.
  TCP socket calls are simulated, not a real TCP daemon integration.
- `test_behavior_ssh.py`: actual localhost SSH, real connector and handler,
  recording receiver; synchronized by receiver acknowledgments. No assumption
  that a network write corresponds to a receive boundary.
- `test_behavior_cli.py`: orchestration and UI-command intent with external
  boundaries mocked; this does not simulate the actual Kindle UI/framework.
- `behavior_support.py`: narrow test doubles and harness helpers. The direct
  connector tests intentionally rely on current private seams; update these
  helpers when refactoring rather than removing the behavioral assertions.

## Expected failures

`unittest.expectedFailure` means the test states a desired invariant that the
legacy code appears to violate. Unexpected successes cause a nonzero suite
exit; investigate, then remove the annotation if the behavior is correct.
Do not turn unrelated test failures into expected failures. Standard unittest
can classify an exception inside an expected-failure test as an expected
failure, so inspect those tracebacks rather than trusting the summary alone.

The known/anticipated failure cases cover:

- SSH and TCP batched reads losing historical pen-state snapshots.
- FIFO ordering of contact transitions and control messages under backlog.
- Second stylus button edge loss during coalescing (not a decision about its
  eventual native action).
- Contact geometry loss under backlog; preservation is the proposed default
  contract, not a claim that every lossy mode is inherently wrong.
- A burst stroke through the real reader, dispatcher, and handler.
- Disconnect notification and active input cleanup (including real SSH loss).
- Out-of-range pressure/tilt normalization and rotation of tilt with position.
- Persistence of the configured pressure floor.
- Restoration of tablet mode when native backend creation fails.

The recommended `tests.run_behavior` runner prints the tracebacks for all
expected failures, treats non-AssertionError exceptions as errors, and returns
a nonzero status if any tests are skipped. Ordinary unittest discovery remains
supported. Check the failing assertion in each traceback; an infrastructure
assertion is not evidence of the intended bug.

## Still out of scope

Real TCP daemon integration, real SSH rotation/shortcut monitor channels,
real hardware traces, actual OS-level input semantics, actual Kindle UI
restoration, sustained resource/latency benchmarks, and the GUI. The SSH stub
currently returns EOF for unsupported monitor commands; the resulting closure
warnings are expected. A later emulator extension should cover those channels.
The tests do not simulate arbitrary wire corruption recovery; the unframed
Linux binary format cannot generally resynchronize after arbitrary byte loss.

The tests were authored against the upstream commit recorded in the initial
snapshot and patch 0001. The current local production files were not available
with contents, so review actual test results before establishing a baseline.

## Patch 0003: lifecycle and test determinism

No production changes. The loopback emulator now keeps rotation and shortcut
monitor channels open and can send arbitrary bytes to each. Integration tests
wait for both the emulator subscriptions and the connector's acknowledged
monitor channels before sending events or intentionally disconnecting. This
separates failure during initialization (tested with deterministic gates) from
failure after a session starts. EOF/OSError during emulator channel closure
is harmless; subscription bookkeeping is cleared even if close raises.

Run `python3 -m tests.run_behavior` (or your existing local test-report script).
The strict runner captures uncaught `threading.excepthook` exceptions, prints
original tracebacks and exits unsuccessfully even if unittest would otherwise
pass. Expected foreground assertions do not excuse a background exception.
Tests still must join all workers; exceptions after process exit cannot be
observed. Normal `unittest` remains supported but is not the strict gate.

Additional expected-failure contracts (six):

- Rotation monitor and shortcut monitor must contain SSH channel-open failures.
- Pen reader must contain SSH channel-open failures.
- An exec failure after opening a monitor channel must close that channel.
- Shutdown during monitor startup must not retain a stale channel reference.
- Reusing a stopped connector must not carry a partial evdev record into the
  next session.

Additional passing tests exercise simulator cleanup, strict-runner behavior,
CLI signal/startup cleanup, malformed config, connection authentication
selection, TCP daemon commands, socket failure, remote cleanup failures,
reader/dispatcher diagnostics, and real SSH monitor messages. Fake transports
and a fake clock test failure paths without hardware, delays, or external I/O.

Expected total against the unchanged baseline: 92 tests, 71 ordinary passes,
21 expected failures, no skips or unhandled background exceptions. These are
expected results, not a claim of full integration verification on every host.
Real SSH tests require Paramiko. The combined coverage percentage varies with
Python/coverage versions and thread execution. Physical hardware, native OS
input, deployed native daemon and GUI remain out of scope.


## Patch 0005: Class I — immutable event publication

`EventParser.feed(bytes)` now returns `("pen", PenFrame)` or
`("control", code, value)` tuples, in wire order. `PenFrame` is frozen and
contains only the eleven physical fields; mutable `parser.pen` remains the
parser's internal accumulator. Both readers enqueue the returned tuples
without looking at that accumulator. The TCP reader now forwards in-band
controls just like SSH (the current native daemon streams raw evdev data).
The callback's attributes are unchanged, but its value is now immutable.
Tests assert the full historical sequence across every split, randomized
fragmentation, both wire layouts, and the independent benchmark oracle.
The two reader expected failures become normal regressions; dispatch and
session lifetime behavior are deliberately unchanged.


## Patch 0006: Class II — deterministic dispatch

Every contact sample and control/state transition is delivered in local FIFO
order. A one-item lookahead holds any non-coalescible event locally rather
than requeueing it behind newer events. Only position-only, button-free,
zero-pressure, in-range hover moves within the same tool/tilt/distance state
may coalesce; the first frame of any new state is preserved. Lookahead is
bounded to 64 dequeues per callback. Rotation monitors now enqueue control
messages, eliminating their direct concurrent callback path. The order is
local enqueue order, not a claim about source chronology across SSH channels.

Five expected failures become normal regressions. Tests cover the barrier
with concurrent producer-style enqueue, hover transitions and held buttons,
rotation dispatch, full scripted benchmark output and real SSH bursts.
Queue capacity, overload/shutdown policies, parser reset on reconnect and
session ownership are intentionally deferred to Class III discussion. The
queue remains unbounded; lossless delivery during overload can grow backlog
and latency. Second-button edges reach the handler, but native second-button
action is not implemented by this patch. No native backend/Kindle changes.

## Patch 0007: Class III-A — worker resource ownership

This is the first Class III patch, not the complete session redesign. The
connector owns the parent SSH client, cancellation signal and worker list.
A serialized external controller calls `connect`, `start_streaming`, and
`stop`; workers do not call `stop` or mutate cancellation. The full drawing
session owner, worker failure messages and termination policy are deferred.

Each long-lived SSH stream acquires, uses and closes its own channel in a
single worker scope. Open/exec failures reach the same cleanup path as read
failures. A cancelled worker that receives a channel late does not start
reading, and one cancelled before exec does not start the command. Readiness
is communicated with `threading.Event` rather than exposing channel handles.
Each TCP reader owns its candidate sockets during connection attempts and
its connected socket during streaming. Failed setup closes the candidate;
retry waits and bounded reads observe cancellation. Idle read timeouts are
not EOF. The owner may close the parent SSH transport to interrupt child
I/O; it never directly closes a child's channel. Transport close failures
are logged, rather than silently ignored.

`stop` requests cancellation, attempts existing remote process cleanup,
closes the parent transport, and joins all tracked workers against one
six-second join budget. That budget applies to joins, not the entire call:
remote command acknowledgement, transport close, DNS and native callbacks
are not guaranteed to be interruptible. A worker which has not terminated
remains tracked; stop raises rather than declaring success, and reconnect
is rejected while any previous worker remains tracked. Repeated stop is
safe once workers have terminated. A failed SSH connect closes its local
unpublished client. No new dependencies or public callback changes.

Five expected failures are now regular regressions. New deterministic
tests exercise worker-thread ownership of channel disposal, cancellation
while exec/connect is in progress, timeout versus EOF, close failures,
TCP setup/retry failure paths, refused reuse after a failed join, partial
SSH connection failure and duplicate stream start. An additional real
loopback SSH test stops an idle session without first ending the input
stream. Existing readiness/stop tests now observe worker acknowledgements
and actual resource disposal instead of assigning shared channel handles.

Expected full suite: 123 tests, 114 ordinary passes, 9 expected failures.
Five remaining Class III scenarios cover disconnect notification, input
release (direct and network-loss), remote UI restoration on failed startup,
and parser state contamination on reconnect. These are deliberately not
fixed here. End-to-end failure decisions, release ordering, session-local
state, bounded backpressure, remote recovery and GUI/native validation
remain outside this patch. Local tests use real connector logic with
scripted transports; real SSH verification requires Paramiko.

## Session ownership (0008)

`TabletSession` is a single-use controller-owned scope, used by both CLI and GUI.
The GUI sends stop requests to its existing connection worker rather than launching
another cleanup worker. Network and dispatch workers report terminal failures to
an independent notification queue/event; they never perform session cleanup.
The session cancels input before requesting remote UI restoration, then closes the
connector and verifies worker termination. Restoration is marked necessary before
setup begins, so partially successful setup cannot bypass cleanup. The remote
commands are best-effort: submission is not proof that the remote UI recovered.
A controller timeout retains the connector/worker references and blocks GUI reuse.

The dispatcher is the sole owner of output transitions, including final release.
On explicit cancellation or application-level failure, queued drawing work may
be discarded; no input callbacks follow the dispatcher's final release. A bare
connector consumer also receives a terminal FIFO disconnect on pen EOF, I/O
failure, failed TCP setup or an in-band disconnect. Later input is ignored after
that marker. Terminal notifications do not add output for already neutral pen
state. The pen stream is required; optional rotation/shortcut monitor failures
remain logged, rather than independently terminating the session. The data queue
is still unbounded; sustained overload and dead-network watchdogs are not solved.

After a successful connector stop, parser, queue, readiness and cancellation
objects are freshly constructed; they are not reset while any worker is alive.
Each application session constructs a new handler/backend. Capability discovery
precedes handler creation and dispatch startup. Config separation and native
backend/GUI runtime validation are still out of scope. Startup/remote command I/O
can block, and `start()` indicates workers launched, not all monitors ready.

The original five remaining Class III expected-failure decorators are removed.
The expanded tests cover ownership, explicit cancellation, failures, state
isolation and actual loopback SSH disconnect handling. Full strict suite expected:
141 tests, 137 ordinary passes and 4 expected failures (Classes IV and V).


## Patch 0009: Classes IV and V — persistence and calibration

`config.py` owns load/save, with the old import names still available in
`main.py`. JSON keys/defaults remain compatible; serialization uses the
complete dataclass tree, including pressure_floor. Screen regions load as
four-value tuples. Invalid calibration settings are rejected before use or
save. A same-directory temporary file and atomic replacement protect the
previous file on write failure (not a power-loss durability guarantee).
The GUI updates the existing tablet settings instead of reconstructing a
partial subset. Credentials remain in the existing JSON format; this is
not a credential-storage or authentication redesign.

`DeviceCapabilities` holds immutable discovered min/max ranges. The legacy
configured maxima are fallback values, not updated by discovery or rotation.
Missing/invalid ranges use the configured defaults independently. The
connector's selected event device and discovered ranges are session-local;
empty configured pen_device triggers discovery on each session. Explicit
configured device paths remain honored. `prepare_streaming()` returns the
capabilities for handler construction; low-level users should prepare before
creating the handler and calling start_streaming. The old mutating
update_config_from_device method is replaced by discover_capabilities.

`Calibration` computes a centered aspect-preserving screen rectangle from
axis spans, clamps position and pressure, applies the pressure curve and
contact-only floor, and normalizes each signed tilt axis with its own
negative/positive extent. Landscape transforms positions as (y, width-x)
and tilt vectors as (ty, -tx) in normalized coordinates. Rotation changes
only the handler's runtime calibration; unknown rotations are ignored.
The vector convention is internally consistent but still requires physical
Scribe and native backend verification. Only existing 0/90 orientations
are supported. Old settings that were already overwritten by legacy code
cannot be automatically reconstructed; successful discovery supersedes them.

All four remaining original expected-failure decorators are removed without
changing their assertions. Eleven additional tests cover full configuration
roundtrip, legacy defaults, atomic replacement failure, invalid settings,
non-zero axis origins, pressure/tilt limits, independent capability fallback,
rotation persistence, display geometry and reconnect discovery. Real SSH
fixtures and benchmarks now construct the handler after discovery, just as
TabletSession does; the benchmark oracle remains unchanged. Expected full
suite: 152 tests, no expected failures. GUI runtime, native output, physical
Kindle recovery, and bounded overload behavior remain outside this scope.

## Patch 0010: Headless edge-path verification

No production code changes. `test_behavior_edges.py` adds 29 tests of
startup cancellation checkpoints, worker cancellation and channel ownership,
TCP acquisition and terminal notifications, cancellation during publication,
idle diagnostics, parser sync boundaries, optional backend capabilities, and
CLI exit/reporting behavior. Native backend selection is tested with temporary
fake modules, not by importing or invoking actual OS injection APIs. The
entry-point help test restores the process GC setting. No test contacts a
physical Kindle. All existing regression assertions and benchmark oracles
remain unchanged.

The scripted suite achieves 100% statement coverage and 375/382 branch
outcomes (98.2%) on Python 3.13 / coverage.py 7.13.3. Coverage denominators
can vary with interpreter version; full Mac suite expected: 181 tests.
The remaining seven branch outcomes involve prepared startup (covered by
real SSH fixtures on the Mac), no final control callback, unknown queue
item types, cancellation between control dispatch checks, diagnostics with
only non-pen events, successful socket ownership transfer (coverage may
attribute the break differently), and missing pen_down on an unsupported
backend. These are not all equivalent to missing behavioral guarantees;
do not fabricate unsupported queue items or bless an incomplete backend
merely to increase branch coverage. Physical hardware and native/GUI
runtime testing remain separate.

## Patch 0011: bounded backlog and explicit overload termination

The production FIFO has a fixed capacity of 1024 queued messages, including
pen frames, rotation, shortcuts and the normal EOF/disconnect marker. The
in-flight callback and one dispatcher lookahead item are outside that bound.
Each producer uses nonblocking admission; none may wait for a free slot.
The first failed admission signals cancellation and reports one overload
failure to the existing session owner outside the drawing FIFO. All producers
stop publishing cooperatively. The owner alone performs remote restoration
and resource cleanup, and the dispatcher alone performs final input release.
An active callback is allowed to finish; outstanding queued messages are
abandoned, not replayed. A full FIFO at EOF is also a failed admission and
terminates via the same path. Explicit stop before overload suppresses the
unnecessary failure report. Normal shutdown replaces the queue and its stats.

This is a fail-safe bound, not a latency target or a lossless overload mode.
A stroke can be truncated on overload, and the failure is explicit. No automatic
reconnect, rate adaptation or contact-frame coalescing is introduced. Existing
safe idle-hover coalescing remains unchanged. The queue records peak occupancy,
oldest currently waiting age and maximum residence time of dequeued messages
using a monotonic clock. These are local queue measurements, not end-to-end
latency or a bound on buffering in the OS, SSH or Kindle. The exceptional path
uses a short lock to deduplicate simultaneous full observations; neither I/O
nor callbacks execute under that lock. Normal queue operations use the existing
queue mutex. The existing periodic debug diagnostics and overload error expose
these measurements. No new persisted preference is added yet.

Ten scripted tests cover the exact production capacity, FIFO and age accounting,
full-queue EOF, all producer paths, simultaneous overflow, concurrent cancellation,
same-thread final release, fresh queues, 4800 samples across repeated temporary
backlogs and benchmark capacity. One loopback SSH test gates the recording
backend during pen contact, submits more than 1024 frames, and checks that the
actual session owner wakes, requests restoration, joins workers and releases
active input exactly once. Expected suite: 192 tests, no expected failures.
Physical input, sustained native backend performance and actual Kindle UI
restoration remain outside this test scope.
