# Headless performance baseline

Run from the repository root with the project's normal dependencies installed:

```sh
python3 -m tests.benchmark_pipeline > scripts/benchmark-baseline.jsonl
```

This is separate from coverage and the strict test suite. It runs the real
production connector, parser, dispatch loop and handler, without a physical
Kindle, native injection, or GUI. It reports JSON Lines (metadata, one object
per workload/repeat, and a completion marker). Defaults: three repetitions,
240 reports per scripted/burst case, one second of submissions at each paced
rate (60/120/240/500/1000 Hz). Report counts are rounded up to complete strokes
of 12 frames. All rates are synthetic workloads, not measured Scribe rates.

For a quick run, use `--repeat 1`. Use `--scripted-only` to omit real SSH;
`--reports`, `--rates`, and `--seconds` change workload sizes. The real SSH
emulator uses loopback only, on an ephemeral port. The recording receiver
never injects desktop input. Keep the settings and machine constant for
before/after comparisons. Run outside coverage instrumentation.

## Cases

- **scripted-report**: one report per `recv`, then drain the full backlog.
- **scripted-fragmented**: repeat a deterministic sequence of chunk lengths
  (1, 7, 19, 131 bytes); a read can contain parts of multiple reports.
- **scripted-burst**: feed a whole stream as one scripted chunk, split by
  the real reader's requested maximum read size.
- **scripted-report-slow**: same backlog, with 1 ms artificial backend delay.
- **ssh-{rate}**: real loopback SSH, open-loop scheduled submissions; no
  acknowledgement pacing, and no claim that SSH writes correspond to reads.
- **ssh-burst**: submit all reports together.
- **ssh-240-slow**: 240 Hz paced submissions and 5 ms per backend operation,
  deliberately exceeding the receiver's nominal capacity.

The scripted cases deliberately separate reader and dispatcher phases. They
exercise exact receive boundaries and a worst-case initial queue backlog, not
normal real-time latency. The SSH cases run the real concurrent pipeline. They
wait for pen and monitor channels, end the stream after submitting all reports,
join the reader, and wait for the dispatcher's next blocking empty-queue read
before collecting metrics. Connection setup and shutdown are excluded from
workload wall time; SSH shutdown time is reported separately.

## Metrics

- `reader`: scripted reader's exact raw frame fidelity before dispatch.
- `frames`: exact raw pen signatures delivered to the handler. Each benchmark
  sample has a distinct signature; all eleven physical pen fields are compared.
- `backend`: expected vs actual recording-backend commands, coordinates,
  pressure and tilt (floats rounded to six decimal places). Expected commands
  come from an independent oracle for the fixed portrait profile.
- Each fidelity object reports expected/observed counts, exact matches,
  missing expected samples, extra incorrect or duplicate samples, backwards
  steps among first matching appearances, and exact sequence equality.
  Missing and extra may coexist even when counts are identical.
- `transitions`: expected/observed down/up/leave counts. Counts alone do not
  prove correct order or that the transitions occurred at the right positions.
- `callbacks_per_second` vs `matching_frames_per_second`: raw throughput vs
  fidelity-adjusted throughput. Neither is proof of sequence correctness.
- `peak_queue_depth`: observed peak occupancy of the actual production queue,
  including requeued events; measured via a queue subclass in the test harness.
- `submit_to_callback_ms`: p50/p95/p99/max from emulator **submission** to
  handler callback completion, for the first occurrence of each exactly
  matched raw frame only. Check `matched_latency_samples` and fidelity before
  comparing latency. No samples produces null rather than zero. A low latency
  for a few surviving frames does not imply a responsive tablet.
- `process_cpu_seconds`/`process_cpu_percent`: whole Python process, including
  the emulator, instrumentation and recording backend; 100% means one CPU core.
- `process_peak_rss_bytes`: process-lifetime high-water RSS (not per workload,
  not a leak measurement, unavailable on platforms without `resource`).

Metrics are collected outside coverage. The observer and recording receiver
have overhead, and the legacy application normally disables cyclic GC in its
entry point; the test support restores GC after importing it. Neither the
macOS native input path nor Kindle hardware is benchmarked. The workloads do
not test all features (rotation, eraser and buttons remain behavioral tests).
Sustained memory leak tests, real TCP daemon tests and device-to-display
latency measurements are separate future work.

## Before/after use

Keep this baseline output. Re-run the same command after each production patch.
A complete run with bad fidelity exits zero: known broken behavior is the
baseline, not a benchmark-infrastructure failure. Unhandled worker exceptions,
readiness timeouts or failures to drain the workload are errors and produce a
nonzero exit. The strict behavioral suite remains the correctness gate.
Never optimize for throughput at the expense of correctness. In particular,
Class I should improve reader fidelity under burst/fragmentation; Class II
should improve dispatch fidelity and ordering. No exact legacy loss counts
are asserted by the benchmark instrument tests.

## Patch 0011: bounded production queue

The measuring queue now subclasses the actual bounded `DispatchQueue` (1024
messages). Default workloads are unchanged; normal EOF consumes a queue slot.
`--reports` is limited to 1020 so the rounded scripted preload plus EOF fits.
The new fields `oldest_queued_ms` and `max_queue_wait_ms` describe local FIFO
residence, not callback time or source-to-screen latency. An unexpected
production cancellation is a benchmark error, not successful event loss.
The normal suite exercises deliberate overload separately with deterministic
callback gates, including a real loopback SSH session. It checks safe abort,
not lossless delivery beyond capacity.

For longer paced normal workloads without increasing the preloaded bursts:

```sh
python3 -m tests.benchmark_pipeline --seconds 10 --rates 240 1000 --repeat 3
```

The 5 ms slow-receiver case remains the original 240-report workload for
comparability. The long paced cases send 2400 and 10008 frames respectively
(rounded to complete strokes); they can expose accumulation that a one-second
sample misses. They still use a recording backend, not native hardware.
