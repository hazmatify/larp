# Capture and report Tracy traces

`perf_capture.py` is a source-only diagnostic. It never launches the title or
reads game files: `capture` attaches to an already-running `larp.exe` Tracy
client on `127.0.0.1`, and `report` reads an existing trace. It needs Python
3.10+ and the official **Tracy 0.14.1** release
([download](https://github.com/wolfpld/tracy/releases/tag/v0.14.1)), using its
portable `tracy-capture` and `tracy-csvexport` executables to match the client
version.

Build the profiler client with the `tracy` feature:

```powershell
cargo build --release -p larp --features tracy
```

Then launch your own copy with the same runtime pieces as any source build
([Running a source build in place](../../README.md#running-a-source-build-in-place))
and the usual owned-copy setup ([Setup, Quick Start & Save
Migration](../../docs/setup-and-quickstart.md)). Example:

```powershell
& .\target\release\larp.exe run "C:\path\to\game_scarlett_master.exe" --execute --console series-s
```

Put `tracy-capture.exe` and `tracy-csvexport.exe` on `PATH`, or pass
`--capture-exe` / `--csvexport-exe`. The tool refuses to overwrite an existing
`capture.tracy`, `report.md` or `report.json`; use a fresh output directory.

## Capture

```powershell
python tools\perf-capture\perf_capture.py capture perf-out --seconds 300
```

The defaults are 300 seconds and port 8086. The command runs:

```text
tracy-capture -a 127.0.0.1 -p 8086 -s 300 -o perf-out\capture.tracy
```

It waits for the client on demand, so start the game first, reach the scene and
let shader compilation and streaming settle, then start the capture. The child
timeout is the requested seconds plus 60 for the handshake and trace write.
Tracy can exit 0 after an early disconnect or failed save, so the tool also
requires a non-empty trace and rejects `Instrumentation failure:` and
`Saving trace... failed!`. A short valid trace is kept and reported; it is not
deleted. Raw traces can contain local paths, user names and other local data;
review `capture.tracy` before sharing.

The command writes `perf-out/report.md` and `perf-out/report.json` and prints
the Markdown path. Use `--port 8090` if the client uses another port.

## Report an existing trace

```powershell
python tools\perf-capture\perf_capture.py report perf-out\capture.tracy perf-report
```

`report` runs the three exports itself and needs no game. It fails clearly for
a missing/empty trace, a missing exporter, an exporter error, or a trace with
no usable CPU, GPU or frame data.

## Reproducible scenes

- Use the same route, save/position, time of day, weather, display resolution,
  upscaler, graphics settings and mods for every run being compared.
- **Force frame generation off in both runs:** set
  `LARP_FRAME_GENERATION=off` (or `frame_generation = off` in `settings.ini`) on
  each direct launch. The built-in default now asks for 2x only while the
  title's configured interval is a 30 FPS cap, so an unset value is not a
  comparable baseline. The `frame ms` plot samples the layer's title-present
  cadence, not the displayed-frame rate (generated pictures add no sample). FG
  still changes workload and pacing, so keep it off. Frame generation does not
  lower the render workload: keep the upscaler and scale identical on both
  sides, and remember that DLSS/FSR Performance is the actual render-workload
  lever. An explicit `native` upscaler scale stays picked.
- Let the world settle: avoid menus, loading screens, the initial shader
  compilation and the first seconds after a teleport.
- Capture the same scene for the same duration. The report keeps the observed
  first-to-last `frame ms` span and marks it partial when a requested capture is
  materially shorter than requested; a short trace is not evidence of a full
  five-minute run.
- `LARP_TRACY_FINE=1` is optional and records many more hot-path zones. It can
  change performance; it is not the default and both sides of a comparison must
  use the same setting.
- Leave `LARP_GPU_TIMING` and `LARP_CARD_TIMES` unset for a normal capture: they
  alter what is gathered. Tracy instrumentation itself has overhead; compare
  runs collected the same way.

## Pipeline compilation traces

Investigate pipeline compilation in a **separate** trace from the gameplay
scene, so compile work is not hidden inside a frame-time comparison.

- **Cold / held compile:** capture while the title is held at its menu and is
  compiling shaders and pipelines, before input is released. Use a fresh output
  directory and do not mix this trace with a gameplay capture. Keep the
  executable, driver, replacement shaders and pipeline-cache settings unchanged
  between the traces you compare; record the cache contents (cold vs warm) so
  the difference is explicit.
- **Existing preload warm-up:** `LARP_PRELOAD=1` is a one-time run that makes the
  pipelines listed by earlier runs, saves them, then exits before input. A
  successful run logs `pipelines: preload done, leaving` with
  `blobs_not_written=0`. The next identical normal run can reuse those blobs.
  Do not compare the preload run (which exits) with a gameplay run.

Use the same direct `larp.exe run ... --console series-s` launch shown above for
the prewarm and normal runs: the package's `series-s.cmd` / `series-x.cmd`
launchers clear inherited `LARP_*` variables, so a `LARP_PRELOAD=1` set in the
parent shell would not reach `larp.exe` through them.

- **Drawn-only listing A/B:** start each run from equivalent cache state
  (restore the same test-cache snapshot to the same path: the warm manifest's
  identity includes the path), with the same gameplay settings and the same
  direct `larp.exe run ... --console series-s` command. The built-in default is
  on, so make both arms explicit: `LARP_PRELOAD_DRAWN_ONLY=0` (control: queue
  every listed pipeline) and `LARP_PRELOAD_DRAWN_ONLY=1` (drawn-only). An unset
  variable is the `1` arm, not a control; the persistent opt-out is
  `preload_drawn_only = off` under `[layer]` in `settings.ini`. Keep the rest of
  the comparison constant, including `LARP_FRAME_GENERATION=off` and the same
  upscaler and scale. Compare the time to
  `pipelines: every queued one is made, the title gets its input`, the
  `pipelines: those of the title's creations in earlier runs are queued` line
  (`queued`, `deferred_graphics`, `ms`), and first-drive p99 / worst hitch after
  input. A deferred pipeline is made when the title creates it (possibly sooner)
  or first draws with it; one never used is never made. No registry or driver
  tweaks. The switch is ignored when `LARP_PRELOAD=1` preloads all. Judge the
  change by a shorter hold with no first-drive p99/hitch or fidelity regression,
  on both NVIDIA and AMD.

The CPU report keeps the compile causes distinct: `shader translation`,
`pipeline: create` (driver create), `pipeline: load` (driver blob load),
`pipeline blob: ...` (cache retrieval/IO), `pipeline: wait ...` and
`pipeline: budgeted worker wait` (wait path: may compile on the caller or
include bookkeeping), and `host pipeline` (remaining setup). Use those
categories and the exact zone names in the top list to tell translation from
driver work, cache IO and waits; no single percentage replaces the separate
rows.

## Reading the report

The report has three separate domains:

- **CPU zones** are exclusive (self) elapsed instrumented thread-times, not
  native CPU utilization. Wait zones are wait paths: they can include their own
  bookkeeping or inline work, and `pipeline: wait until made` may compile on the
  caller when it wins the claim.
- **GPU named render phases** rank the `phase <id>[: <name>]` parent zones.
  Parent zones can contain other zones, so the ranking is not a set of disjoint
  work.
- **GPU operations** rank the non-phase rows: draws, dispatches, copies,
  presentations, opaque program names and so on. Unknown labels stay in
  `other/unclassified` rather than being guessed.

Never add the phase total, operation total or CPU total together, and the report
makes no critical-path or graphics/compute-queue-overlap claim. If GPU timing
or the `frame ms` plot is absent, that domain is reported unavailable and a
CPU-only report remains valid; it does not claim that the GPU was idle or that
the capture lasted the requested time.

A named phase such as `ped damage` or `hair` is only a render-phase name. This
report cannot infer NPC AI or physics, and it does not isolate all NPC rendering.

## Export contract

The tool calls the official 0.14.1 `tracy-csvexport` with a **literal tab**
separator (`-s <tab>`), because the exporter concatenates fields without
escaping and a comma would corrupt names such as
`draws 1920x1080, 3 targets`. It streams the large GPU export rather than
buffering it. CPU rows use `-e`; GPU rows use `-g`; frame samples use
`-u -p -f "frame ms"` and only the exact `frame ms` plot is used (other plots,
including the unrelated `Frame` plot, are ignored). The first valid frame
sample is dropped from interval statistics because its preceding frame may be
outside the capture.

## Tests

```powershell
python -m unittest discover -s tools/perf-capture -v
```
