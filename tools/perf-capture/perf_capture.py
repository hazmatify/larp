#!/usr/bin/env python3
"""Capture and report LarpCity Tracy traces without mixing CPU and GPU views.

``capture`` attaches ``tracy-capture`` to a running client on 127.0.0.1,
writes ``OUT_DIR/capture.tracy`` and then writes ``report.md`` and
``report.json``.  ``report`` analyzes an existing trace.  Both use the
official Tracy 0.14.1 ``tracy-csvexport``, passed a literal tab separator so
zone names containing commas survive.  Standard library only, Python 3.10+.

Reports keep three separate domains: CPU self times, GPU named render-phase
parent zones, and GPU operations (non-phase rows).  Their totals are never
added together.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

SCHEMA_ID = "larp-perf-capture@1"
DEFAULT_SECONDS = 300
DEFAULT_PORT = 8086
CAPTURE_HOST = "127.0.0.1"
CAPTURE_TIMEOUT_SLACK = 60
TOP_LIMIT = 20

CPU_HEADER = "\t".join(
    ("name", "src_file", "src_line", "total_ns", "total_perc", "counts", "mean_ns", "min_ns", "max_ns", "std_ns")
)
GPU_HEADER = "\t".join(("name", "src_file", "Time from start of program", "GPU execution time"))
PLOT_HEADER = "\t".join(("name", "src_file", "src_line", "ns_since_start", "exec_time_ns", "thread", "value"))
PLOT_NAME = "frame ms"

CAPTURE_FAILURE_MARKERS = (
    "Instrumentation failure:",
    "Saving trace... failed!",
)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PHASE = re.compile(r"phase ([0-9]+)(?:: (.*))?")
_HAIR_WORD = re.compile(r"\bhair\b")

LIMITS = (
    "CPU rows are exclusive (self) elapsed instrumented thread-times, not native CPU utilization.",
    "Wait zones are wait paths, not pure blocked time: they can include their own bookkeeping or "
    "inline work, and 'pipeline: wait until made' may compile on the caller when it wins the claim.",
    "The 'frame ms' plot samples the layer's title-present cadence, not the displayed-frame rate; "
    "generated pictures do not add samples.",
    "GPU named render-phase parent zones and GPU operations are separate views. Their totals are "
    "not added to each other or to CPU, and the report makes no critical-path or "
    "graphics/compute-queue-overlap claim.",
    "A raw .tracy trace can contain local paths, user names and other local data; review it before sharing.",
    "Tracy instrumentation has overhead. Compare only runs captured the same way.",
    "A named render phase such as 'ped damage' or 'hair' is only a phase name: it does not identify "
    "NPC AI or physics, and it does not isolate all NPC rendering.",
)


class PerfError(Exception):
    """A clear, user-facing failure: missing tool, bad export, or no data."""


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _has_dir(value: str) -> bool:
    separators = [sep for sep in (os.sep, os.altsep) if sep]
    return any(sep in value for sep in separators) or value.startswith(("/", "\\")) or (
        len(value) >= 2 and value[1] == ":"
    )


def resolve_executable(value: str | None, default: str, label: str, flag: str) -> Path:
    """Resolve an executable from an explicit path or PATH, failing clearly."""
    text = value or default
    raw = Path(text).expanduser()
    if _has_dir(text) or _has_dir(str(raw)):
        candidates = [raw]
        if os.name == "nt" and raw.suffix == "":
            candidates.append(raw.with_suffix(".exe"))
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
    else:
        found = shutil.which(str(raw))
        if found:
            return Path(found).resolve()
        if os.name == "nt" and raw.suffix == "":
            found = shutil.which(str(raw) + ".exe")
            if found:
                return Path(found).resolve()
    raise PerfError(
        f"{label} not found: {value or default!r}. Install the official Tracy 0.14.1 portable "
        f"tools and put them on PATH, or pass {flag} PATH."
    )


def resolve_capture_exe(value: str | None) -> Path:
    return resolve_executable(value, "tracy-capture", "tracy-capture", "--capture-exe")


def resolve_csvexport_exe(value: str | None) -> Path:
    return resolve_executable(value, "tracy-csvexport", "tracy-csvexport", "--csvexport-exe")


def prepare_out_dir(out_dir: str | Path, artifact_names: tuple[str, ...]) -> Path:
    """Create OUT_DIR, refusing to overwrite any artifact it already holds."""
    out = Path(out_dir)
    if out.exists() and not out.is_dir():
        raise PerfError(f"output path is not a directory: {out}")
    out.mkdir(parents=True, exist_ok=True)
    existing = [name for name in artifact_names if (out / name).exists()]
    if existing:
        raise PerfError("refusing to overwrite existing artifact(s): " + ", ".join(existing))
    return out


def write_exclusive(path: Path, text: str) -> None:
    try:
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(text)
    except FileExistsError as exc:
        raise PerfError(f"refusing to overwrite existing artifact: {path.name}") from exc


def export_command(exe: Path, trace: Path, args: list[str]) -> list[str]:
    # A literal tab, not the two characters "\t": csvexport joins fields without
    # escaping, so a comma separator corrupts names such as
    # "draws 1920x1080, 3 targets".
    return [str(exe), "-s", "\t", *args, str(trace)]


def _bounded_tail(text: str, limit: int = 800) -> str:
    clean = strip_ansi(text)
    clean = clean[-4000:]
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    return " | ".join(lines)[-limit:]


def _process_tail(data: bytes, limit: int = 800) -> str:
    return _bounded_tail(data.decode("utf-8", errors="replace"), limit)


def run_export(
    exe: Path,
    trace: Path,
    args: list[str],
    expected_header: str,
    on_row,
) -> None:
    """Stream one csvexport run, checking its header, rows and exit status."""
    command = export_command(exe, trace, args)
    try:
        with tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
            except OSError as exc:
                raise PerfError(f"could not run tracy-csvexport: {exc}") from exc
            try:
                seen_header = False
                for raw in process.stdout:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        continue
                    if not seen_header:
                        if line != expected_header:
                            raise PerfError(
                                "unexpected tracy-csvexport header; expected the Tracy 0.14.1 "
                                f"CSV format ({expected_header!r}), got {line[:200]!r}"
                            )
                        seen_header = True
                        continue
                    on_row(line)
                process.wait()
            except BaseException:
                process.kill()
                process.wait()
                raise
            finally:
                process.stdout.close()
            if process.returncode != 0:
                errors.seek(0)
                tail = _process_tail(errors.read())
                suffix = f": {tail}" if tail else ""
                raise PerfError(f"tracy-csvexport failed with exit code {process.returncode}{suffix}")
            if not seen_header:
                raise PerfError("tracy-csvexport wrote no CSV header")
    except PerfError:
        raise
    except OSError as exc:
        raise PerfError(f"could not read tracy-csvexport output: {exc}") from exc


def _columns(line: str, expected: int, domain: str) -> list[str]:
    parts = line.split("\t")
    if len(parts) != expected:
        raise PerfError(f"{domain} export row has {len(parts)} columns, expected {expected}")
    return parts


def _int_field(value: str, domain: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise PerfError(f"{domain} export row has a non-integer value: {value!r}") from exc


def _float_field(value: str, domain: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise PerfError(f"{domain} export row has a non-numeric value: {value!r}") from exc


def parse_cpu_row(line: str) -> tuple[str, int, int]:
    """One `-e` aggregate row: only total_ns and counts are trusted."""
    parts = _columns(line, 10, "CPU")
    name = parts[0]
    if not name:
        raise PerfError("CPU export row has an empty name")
    total_ns = _int_field(parts[3], "CPU")
    counts = _int_field(parts[5], "CPU")
    if total_ns < 0 or counts < 0:
        raise PerfError("CPU export row has a negative duration or count")
    return name, total_ns, counts


def phase_info(name: str) -> tuple[int, str] | None:
    """Parse a GPU parent-zone name: `phase <id>[: <name>]`."""
    match = _PHASE.fullmatch(name)
    if not match:
        return None
    return int(match.group(1)), (match.group(2) or "")


def parse_gpu_row(line: str) -> tuple[str, int, int] | None:
    """One `-g` event row, or None for a negative timestamp."""
    parts = _columns(line, 4, "GPU")
    name = parts[0]
    if not name:
        raise PerfError("GPU export row has an empty name")
    start_ns = _int_field(parts[2], "GPU")
    duration_ns = _int_field(parts[3], "GPU")
    if start_ns < 0 or duration_ns < 0:
        return None
    return name, start_ns, duration_ns


def parse_plot_row(line: str) -> tuple[int, float] | None:
    """One `-u -p` row, if it is the exact `frame ms` plot and is valid."""
    parts = _columns(line, 7, "plot")
    if parts[0] != PLOT_NAME:
        return None
    if any(parts[index] for index in (1, 2, 4, 5)):
        # A CPU zone row that happened to match the filter, not plot data.
        return None
    timestamp = _int_field(parts[3], "plot")
    value = _float_field(parts[6], "plot")
    if timestamp < 0 or not math.isfinite(value) or value <= 0:
        return None
    return timestamp, value


def gpu_phase_category(label: str) -> str:
    """Category a named GPU render phase by its exact label."""
    low = label.casefold()
    if "ped damage" in low or _HAIR_WORD.search(low):
        return "characters (named passes)"
    if "shadow" in low or "paraboloid" in low:
        return "shadows"
    if "reflection" in low or "mirror" in low:
        return "reflections"
    if "water" in low or "rain" in low:
        return "water / rain"
    if "post effects" in low or "lens distortion" in low:
        return "post effects"
    if "lighting" in low:
        return "lighting"
    if "tree" in low or "grass" in low or "vegetation" in low or "foliage" in low:
        return "vegetation"
    if any(word in low for word in ("hud", "front end", "phone", "radar", "video", "menu")):
        return "UI"
    if any(
        word in low
        for word in ("g-buffer", "depth prepass", "terrain", "height map", "meshlet", "scene")
    ):
        return "geometry / g-buffer"
    if "begin of the frame" in low or "end of the frame" in low or "preamble" in low:
        return "frame bookkeeping"
    if "script" in low:
        return "script"
    return "other/unclassified"


def gpu_operation_category(name: str) -> str:
    """Category a non-phase GPU zone, keeping opaque labels unknown."""
    low = name.casefold()
    if low.startswith("draws"):
        return "draws"
    if low.startswith("dispatches"):
        return "dispatches"
    if "frame generation" in low or "upscal" in low or "dlss" in low or "fsr" in low:
        return "upscaling / frame generation"
    if low.startswith("present") or "swap chain present" in low:
        return "present"
    if low.startswith("ray") or "ray tracing" in low or "ray-traced" in low:
        return "ray tracing"
    if (
        low.startswith("copy")
        or low.startswith("relay:")
        or "copy" in low
        or "copies" in low
        or "readback" in low
        or "upload" in low
        or "hand back" in low
    ):
        return "copies / uploads"
    if low.startswith("list") or low.startswith("between lists") or "submission" in low or low.endswith("_send"):
        return "list / submission bookkeeping"
    if low.startswith("wait") or "wait" in low or "fence" in low:
        return "waits / fences"
    if low.startswith("shader") or low.startswith("pipeline") or low.startswith("translate"):
        return "pipeline / shader work"
    if low.startswith("layer:"):
        return "layer work"
    if any(low.startswith(stage + " ") for stage in ("vertex", "pixel", "mesh", "compute", "vs", "ps", "cs", "ms")):
        return "shader programs"
    return "other/unclassified"


def cpu_category(name: str) -> str:
    """Category an actual CPU zone, keeping pipeline-compile causes distinct."""
    low = name.casefold()
    if low.startswith("title records"):
        return "title render phases"
    if low.startswith("pipeline blob:"):
        return "pipeline blob cache / IO"
    if low.startswith("pipeline: load"):
        return "driver pipeline load"
    if low.startswith("pipeline: create"):
        return "driver pipeline create"
    if low.startswith("pipeline: wait") or low.startswith("pipeline: budgeted worker wait"):
        return "pipeline waits / wait path"
    if low.startswith("host pipeline"):
        return "host pipeline setup"
    if low.startswith("shader cache:"):
        return "shader cache"
    if "shader translation" in low or low.startswith("translate") or low.startswith("shader:"):
        return "shader translation"
    if low.startswith("pipeline:"):
        return "pipeline other"
    if any(word in low for word in ("upscal", "dlss", "fsr", "frame generation", "reflex")):
        return "upscaling / frame generation"
    if any(word in low for word in ("wait", "fence", "present", "sleep")):
        return "waits / fences / present"
    if "ray tracing" in low or "ray-traced" in low or "bvh" in low:
        return "ray tracing"
    if any(word in low for word in ("dstorage", "mips", "texture", "copy", "copies", "readback", "upload")):
        return "resource transfers"
    if any(word in low for word in ("draw", "list", "tables", "descriptor", "views", "bind", "heap", "submission")):
        return "draw / list / submission"
    if any(word in low for word in ("cache", "memory", "streamed", "refresh", "write watch")):
        return "cache / memory"
    return "other/unclassified"


def _add_total(totals: dict[str, list[int]], name: str, total_ns: int, count: int = 1) -> None:
    entry = totals.get(name)
    if entry is None:
        totals[name] = [total_ns, count]
    else:
        entry[0] += total_ns
        entry[1] += count


def _aggregate(rows) -> dict[str, list[int]]:
    totals: dict[str, list[int]] = {}
    for name, total_ns, count in rows:
        _add_total(totals, name, total_ns, count)
    return totals


def _ranked(totals: dict[str, list[int]], category) -> tuple[list[dict], list[dict]]:
    entries = [
        {"name": name, "category": category(name), "total_ns": total, "count": count}
        for name, (total, count) in totals.items()
    ]
    entries.sort(key=lambda entry: (-entry["total_ns"], entry["name"].casefold(), entry["name"]))

    categories: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for entry in entries:
        categories[entry["category"]][0] += entry["total_ns"]
        categories[entry["category"]][1] += entry["count"]
    category_rows = [
        {"category": name, "total_ns": total, "count": count}
        for name, (total, count) in categories.items()
    ]
    category_rows.sort(key=lambda entry: (-entry["total_ns"], entry["category"].casefold(), entry["category"]))
    return entries, category_rows


def nearest_rank(sorted_values: list[float], percentile: float) -> float:
    """Nearest-rank percentile of an already sorted list (no interpolation)."""
    rank = max(1, math.ceil(percentile * len(sorted_values)))
    return sorted_values[rank - 1]


def frame_timing(samples: list[tuple[int, float]], requested_seconds: int | None) -> dict:
    """Frame-plot summary; the first sample is dropped from interval metrics."""
    if not samples:
        return {
            "available": False,
            "sample_count": 0,
            "interval_count": 0,
            "span_ms": None,
            "requested_seconds": requested_seconds,
            "coverage": "unknown",
            "mean_ms": None,
            "fps": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
        }

    ordered = sorted(samples, key=lambda sample: sample[0])
    span_ms = (ordered[-1][0] - ordered[0][0]) / 1e6
    intervals = sorted(value for _, value in ordered[1:])
    mean_ms = sum(intervals) / len(intervals) if intervals else None
    fps = 1000.0 / mean_ms if mean_ms and mean_ms > 0 else None
    coverage = None
    if requested_seconds is not None:
        tolerance = max(1.0, requested_seconds * 0.05)
        coverage = "full" if requested_seconds - span_ms / 1000.0 <= tolerance else "partial"
    return {
        "available": True,
        "sample_count": len(ordered),
        "interval_count": len(intervals),
        "span_ms": span_ms,
        "requested_seconds": requested_seconds,
        "coverage": coverage,
        "mean_ms": mean_ms,
        "fps": fps,
        "p50_ms": nearest_rank(intervals, 0.50) if intervals else None,
        "p95_ms": nearest_rank(intervals, 0.95) if intervals else None,
        "p99_ms": nearest_rank(intervals, 0.99) if intervals else None,
        "max_ms": intervals[-1] if intervals else None,
    }


def _phase_category(name: str) -> str:
    info = phase_info(name)
    return gpu_phase_category(info[1]) if info is not None else "other/unclassified"


def build_report(
    trace_bytes: int,
    cpu_rows,
    phase_totals: dict[str, list[int]],
    operation_totals: dict[str, list[int]],
    gpu_ignored: int,
    frame_samples: list[tuple[int, float]],
    capture_seconds: int | None = None,
    capture_port: int | None = None,
    phase_category_by_name: dict[str, str] | None = None,
) -> dict:
    cpu_totals = _aggregate(cpu_rows)
    cpu_entries, cpu_categories = _ranked(cpu_totals, cpu_category)
    if phase_category_by_name is None:
        phase_category_by_name = {name: _phase_category(name) for name in phase_totals}
    phase_entries, phase_category_rows = _ranked(
        phase_totals, lambda name: phase_category_by_name.get(name) or _phase_category(name)
    )
    operation_entries, operation_categories = _ranked(operation_totals, gpu_operation_category)
    frames = frame_timing(frame_samples, capture_seconds)

    if not (cpu_entries or phase_entries or operation_entries or frames["available"]):
        ignored = f" ({gpu_ignored} GPU events ignored for negative times)" if gpu_ignored else ""
        raise PerfError(f"the trace has no usable CPU zones, GPU timing or frame samples{ignored}")

    return {
        "schema": SCHEMA_ID,
        "capture": (
            {"requested_seconds": capture_seconds, "port": capture_port}
            if capture_seconds is not None
            else None
        ),
        "trace": {"size_bytes": trace_bytes},
        "frame_timing": frames,
        "gpu": {
            "available": bool(phase_entries or operation_entries),
            "ignored_event_count": gpu_ignored,
            "phase_event_count": sum(entry["count"] for entry in phase_entries),
            "phase_total_ns": sum(entry["total_ns"] for entry in phase_entries) if phase_entries else None,
            "operation_event_count": sum(entry["count"] for entry in operation_entries),
            "operation_total_ns": (
                sum(entry["total_ns"] for entry in operation_entries) if operation_entries else None
            ),
            "phases": phase_entries[:TOP_LIMIT],
            "phase_categories": phase_category_rows,
            "operations": operation_entries[:TOP_LIMIT],
            "operation_categories": operation_categories,
        },
        "cpu": {
            "available": bool(cpu_entries),
            "self_total_ns": sum(entry["total_ns"] for entry in cpu_entries) if cpu_entries else None,
            "zones": cpu_entries[:TOP_LIMIT],
            "categories": cpu_categories,
        },
        "limits": list(LIMITS),
    }


def check_trace(trace: Path) -> int:
    if not trace.is_file():
        raise PerfError(f"trace file not found: {trace}")
    size = trace.stat().st_size
    if size == 0:
        raise PerfError(f"trace file is empty: {trace}")
    return size


def analyze_trace(
    trace: Path,
    csvexport: Path,
    capture_seconds: int | None = None,
    capture_port: int | None = None,
) -> dict:
    """Run the three exports and aggregate GPU events as they stream."""
    trace_size = check_trace(trace)
    cpu_rows: list[tuple[str, int, int]] = []
    phase_totals: dict[str, list[int]] = {}
    operation_totals: dict[str, list[int]] = {}
    phase_kind: dict[str, bool] = {}
    phase_categories: dict[str, str] = {}
    ignored = 0
    frame_samples: list[tuple[int, float]] = []

    def add_cpu(line: str) -> None:
        cpu_rows.append(parse_cpu_row(line))

    def add_gpu(line: str) -> None:
        nonlocal ignored
        row = parse_gpu_row(line)
        if row is None:
            ignored += 1
            return
        name, _start_ns, duration_ns = row
        kind = phase_kind.get(name)
        if kind is None:
            info = phase_info(name)
            kind = info is not None
            phase_kind[name] = kind
            if info is not None:
                phase_categories[name] = gpu_phase_category(info[1])
        _add_total(phase_totals if kind else operation_totals, name, duration_ns)

    def add_plot(line: str) -> None:
        row = parse_plot_row(line)
        if row is not None:
            frame_samples.append(row)

    run_export(csvexport, trace, ["-e"], CPU_HEADER, add_cpu)
    run_export(csvexport, trace, ["-g"], GPU_HEADER, add_gpu)
    run_export(csvexport, trace, ["-u", "-p", "-f", PLOT_NAME], PLOT_HEADER, add_plot)
    return build_report(
        trace_size,
        cpu_rows,
        phase_totals,
        operation_totals,
        ignored,
        frame_samples,
        capture_seconds,
        capture_port,
        phase_category_by_name=phase_categories,
    )


def md_cell(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _ms(ns: int | None) -> str:
    return "unavailable" if ns is None else f"{ns / 1e6:.2f}"


def _table(rows: list[dict], heading: str, unit: str) -> list[str]:
    if not rows:
        return [f"No {heading}.", ""]
    lines = [f"| {heading} | Category | {unit} | Events |", "|---|---|---:|---:|"]
    for row in rows:
        lines.append(
            f"| {md_cell(row['name'])} | {md_cell(row['category'])} | "
            f"{row['total_ns'] / 1e6:.2f} | {row['count']} |"
        )
    return lines + [""]


def _category_table(rows: list[dict]) -> list[str]:
    if not rows:
        return ["No categories.", ""]
    lines = ["| Category | Time (ms) | Events |", "|---|---:|---:|"]
    for row in rows:
        lines.append(f"| {md_cell(row['category'])} | {row['total_ns'] / 1e6:.2f} | {row['count']} |")
    return lines + [""]


def render_markdown(report: dict) -> str:
    frames = report["frame_timing"]
    capture = report["capture"]
    lines = ["# Tracy capture report", ""]
    if capture:
        lines.append(
            f"- Capture request: {capture['requested_seconds']} s on 127.0.0.1:{capture['port']}."
        )
    lines.append(f"- Trace size: {report['trace']['size_bytes']} bytes (path not recorded).")

    lines += ["", "## Frame timing", ""]
    if not frames["available"]:
        if capture:
            lines.append(
                f"- No `{PLOT_NAME}` samples. Frame timing is unavailable and coverage is unknown, "
                f"so this report does not establish a {capture['requested_seconds']}-second run."
            )
        else:
            lines.append(
                f"- No `{PLOT_NAME}` samples. Frame timing is unavailable and coverage is unknown."
            )
    else:
        span = frames["span_ms"] / 1000.0
        coverage = frames["coverage"]
        if coverage == "partial":
            lines.append(
                f"- Coverage: **partial**. Observed frame timing span is {span:.2f} s of the "
                f"requested {frames['requested_seconds']} s."
            )
        elif coverage == "full":
            lines.append(
                f"- Coverage: full. Observed frame timing span is {span:.2f} s of the "
                f"requested {frames['requested_seconds']} s."
            )
        else:
            lines.append(
                f"- Observed frame timing span: {span:.2f} s (first-to-last `{PLOT_NAME}` timestamp)."
            )
        lines.append(f"- Valid frame samples: {frames['sample_count']}; intervals after dropping the first: {frames['interval_count']}.")
        if frames["mean_ms"] is None:
            lines.append("- Interval statistics: unavailable (fewer than two valid samples).")
        else:
            lines.append(
                f"- Mean interval: {frames['mean_ms']:.2f} ms; FPS from the mean: {frames['fps']:.2f}."
            )
            lines.append(
                f"- p50 / p95 / p99 / max: {frames['p50_ms']:.2f} / {frames['p95_ms']:.2f} / "
                f"{frames['p99_ms']:.2f} / {frames['max_ms']:.2f} ms."
            )

    gpu = report["gpu"]
    lines += ["", "## GPU named render phases", ""]
    if not gpu["phases"]:
        lines.append("- Unavailable: the trace has no GPU named render-phase parent zones.")
    else:
        lines.append(
            f"- Named-phase parent-zone time: {_ms(gpu['phase_total_ns'])} ms over "
            f"{gpu['phase_event_count']} events."
        )
        lines.append("- Parent zones can contain one another; this is a ranking, not a sum of disjoint work.")
        lines.append("")
        lines += _table(gpu["phases"], "Phase", "Time (ms)")
        lines += _category_table(gpu["phase_categories"])

    lines += ["", "## GPU operations", ""]
    if not gpu["operations"]:
        lines.append("- Unavailable: the trace has no non-phase GPU operations.")
    else:
        lines.append(
            f"- Operation time: {_ms(gpu['operation_total_ns'])} ms over "
            f"{gpu['operation_event_count']} events."
        )
        if gpu["ignored_event_count"]:
            lines.append(
                f"- Ignored {gpu['ignored_event_count']} GPU event(s) with negative or incomplete timestamps."
            )
        lines.append("- This ranking is separate from the named-phase ranking above.")
        lines.append("")
        lines += _table(gpu["operations"], "Operation", "Time (ms)")
        lines += _category_table(gpu["operation_categories"])

    cpu = report["cpu"]
    lines += ["", "## CPU zones (self time)", ""]
    if not cpu["zones"]:
        lines.append("- Unavailable: the trace has no CPU zones.")
    else:
        lines.append(f"- CPU self time: {_ms(cpu['self_total_ns'])} ms across the instrumented threads.")
        lines.append(
            "- Self time excludes nested zones and is elapsed instrumented time, not native CPU "
            "utilization. Wait zones are wait paths: they can include bookkeeping or inline work, "
            "and 'pipeline: wait until made' may compile on the caller."
        )
        lines.append("")
        lines += _table(cpu["zones"], "CPU zone", "Self time (ms)")
        lines += _category_table(cpu["categories"])

    lines += ["", "## Limits", ""]
    lines += [f"- {text}" for text in report["limits"]]
    return "\n".join(lines) + "\n"


def write_reports(out: Path, report: dict) -> Path:
    markdown = render_markdown(report)
    payload = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    write_exclusive(out / "report.json", payload)
    markdown_path = out / "report.md"
    write_exclusive(markdown_path, markdown)
    return markdown_path


def run_capture(capture_exe: Path, trace: Path, seconds: int, port: int) -> None:
    command = [
        str(capture_exe),
        "-a",
        CAPTURE_HOST,
        "-p",
        str(port),
        "-s",
        str(seconds),
        "-o",
        str(trace),
    ]
    timeout = seconds + CAPTURE_TIMEOUT_SLACK
    try:
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PerfError(
            f"tracy-capture did not finish within {timeout} s (seconds + {CAPTURE_TIMEOUT_SLACK}); "
            "check that the game is running and its Tracy client is listening on 127.0.0.1"
        ) from exc
    except OSError as exc:
        raise PerfError(f"could not run tracy-capture: {exc}") from exc

    output = strip_ansi(process.stdout.decode("utf-8", errors="replace"))
    validate_capture(trace, process.returncode, output)


def validate_capture(trace: Path, returncode: int, output: str) -> int:
    """Tracy exits 0 after early disconnects and failed saves, so check all evidence."""
    clean = strip_ansi(output)
    if returncode != 0:
        tail = _bounded_tail(clean)
        suffix = f": {tail}" if tail else ""
        raise PerfError(f"tracy-capture failed with exit code {returncode}{suffix}")
    for marker in CAPTURE_FAILURE_MARKERS:
        if marker in clean:
            raise PerfError(f"tracy-capture reported failure: {marker}")
    if not trace.is_file():
        raise PerfError("tracy-capture wrote no trace file")
    size = trace.stat().st_size
    if size == 0:
        raise PerfError("tracy-capture wrote an empty trace file")
    return size


def capture(
    out_dir: str | Path,
    seconds: int = DEFAULT_SECONDS,
    port: int = DEFAULT_PORT,
    capture_exe: str | None = None,
    csvexport_exe: str | None = None,
) -> Path:
    if seconds < 1:
        raise PerfError("--seconds must be at least 1")
    if not 1 <= port <= 65535:
        raise PerfError("--port must be between 1 and 65535")
    out = prepare_out_dir(out_dir, ("capture.tracy", "report.md", "report.json"))
    capture_path = resolve_capture_exe(capture_exe)
    exporter = resolve_csvexport_exe(csvexport_exe)
    trace = out / "capture.tracy"
    print(f"perf-capture: capturing {seconds} s on {CAPTURE_HOST}:{port} into {trace}", file=sys.stderr)
    run_capture(capture_path, trace, seconds, port)
    print(f"perf-capture: trace written to {trace}", file=sys.stderr)
    try:
        report = analyze_trace(trace, exporter, capture_seconds=seconds, capture_port=port)
    except PerfError as exc:
        raise PerfError(
            f"{exc}; the trace was kept at {trace}. Analyze it later with the report command."
        ) from exc
    return write_reports(out, report)


def report(trace: str | Path, out_dir: str | Path, csvexport_exe: str | None = None) -> Path:
    trace_path = Path(trace)
    check_trace(trace_path)
    out = prepare_out_dir(out_dir, ("report.md", "report.json"))
    exporter = resolve_csvexport_exe(csvexport_exe)
    data = analyze_trace(trace_path, exporter)
    return write_reports(out, data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture_parser = subparsers.add_parser("capture", help="capture a running client and report it")
    capture_parser.add_argument("out_dir", help="new directory for capture.tracy, report.md and report.json")
    capture_parser.add_argument(
        "--seconds", type=int, default=DEFAULT_SECONDS, help=f"capture length (default {DEFAULT_SECONDS})"
    )
    capture_parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"client port (default {DEFAULT_PORT})")
    capture_parser.add_argument("--capture-exe", help="path to tracy-capture 0.14.1 (default: PATH)")
    capture_parser.add_argument("--csvexport-exe", help="path to tracy-csvexport 0.14.1 (default: PATH)")

    report_parser = subparsers.add_parser("report", help="analyze an existing .tracy trace")
    report_parser.add_argument("trace", help="existing .tracy trace")
    report_parser.add_argument("out_dir", help="new directory for report.md and report.json")
    report_parser.add_argument("--csvexport-exe", help="path to tracy-csvexport 0.14.1 (default: PATH)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "capture":
            markdown = capture(args.out_dir, args.seconds, args.port, args.capture_exe, args.csvexport_exe)
        else:
            markdown = report(args.trace, args.out_dir, args.csvexport_exe)
    except PerfError as exc:
        print(f"perf-capture: {exc}", file=sys.stderr)
        return 1
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
