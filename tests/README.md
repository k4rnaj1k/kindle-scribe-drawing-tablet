# Headless Kindle emulator (MVP)

This test-only harness is deliberately independent of the production event parser.
It implements the 32-bit little-endian Linux input-event wire format and a
loopback-only Paramiko SSH server. It does not execute remote commands on the
host, touch a real Kindle, import native input backends, or inject desktop input.
Production code is unchanged.

## Run

From the repository root, using the project's Python environment:

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

If Paramiko is not installed, SSH integration tests are explicitly skipped.
A successful baseline requires **zero skips**. Pure simulator tests require only
Python's standard library. The integration tests cover CLI discovery and the real
connector/parser/dispatcher/CLI TabletHandler to a recording backend.

## Standalone virtual Kindle

Terminal 1:

```sh
python -m tests.kindle_stub --port 2222
```

Terminal 2 (safe discovery, no native input backend):

```sh
kindle-tablet --host 127.0.0.1 --port 2222 --user root \
  --password kindle-test-only --config /tmp/kindle-stub-empty-config.json \
  --mode ssh --list-devices
```

Choose a config path that does not exist. Do not pass `--clear-screen` or
`--save-config`. The standalone server continuously emits sample strokes when
subscribed; `--burst` sends a whole stroke in a single application write.
Running the ordinary CLI without `--list-devices` can inject real desktop input;
use the automated test to exercise the recording receiver instead.

## Scenario authoring

`Digitizer.report(...)` emits only changed axes/keys followed by `SYN_REPORT`.
`Digitizer.stroke()` provides a reproducible sample. Tests wait for an SSH stream
subscription, then `stub.send(report)` or `stub.send(b''.join(reports))`.
`chunk_sizes=(1, 7, 19)` fragments writes; transport receive boundaries are not
guaranteed. `stub.end_stream()` signals EOF; `stub.disconnect()` closes the SSH
connection. Arbitrary malformed bytes can be sent directly. The recording backend
has a configurable delay to simulate slow input injection, and timestamps its calls.

## Scope and next steps

- This is a synthetic, approximate Scribe model, not a captured hardware trace.
- Only the SSH raw digitizer path is emulated: discovery, axis ranges, streaming,
  and the connector's monitor cleanup command. TCP daemon, rotation/shortcut
  files, KUAL/UI setup, and other commands are intentionally unsupported.
- No graphical trackpad emulator yet. A future Tk window can feed the same
  `Digitizer` and `KindleStub.send()` interface, with synthetic pressure/tilt.
- The paced smoke test is not a correctness test for burst input. Add deterministic
  parser/queue regressions, expected-failure cases and a throughput benchmark next.
- No measured hardware or OS injection performance is implied by these tests.
  A later load test should report emitted/received frame counts, output transition
  order, latency distributions and shutdown time under controlled load.
