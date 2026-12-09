"""Tests for tools/perf-capture/perf_capture.py.

Synthetic exporters and traces only: no game, no GPU, no live Tracy client.
The real official Tracy CLI smoke is run separately against the local fixture.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import perf_capture as pc


def tsv(*cells) -> str:
    return "\t".join(str(cell) for cell in cells)


def cpu_output(rows) -> str:
    lines = [pc.CPU_HEADER]
    for name, total_ns, count in rows:
        lines.append(tsv(name, "src\\main.rs", 10, total_ns, 0, count, 0, 0, 0, 0))
    return "\n".join(lines) + "\n"


def gpu_output(rows) -> str:
    lines = [pc.GPU_HEADER]
    for name, start_ns, duration_ns in rows:
        lines.append(tsv(name, "", start_ns, duration_ns))
    return "\n".join(lines) + "\n"


def plot_output(rows) -> str:
    lines = [pc.PLOT_HEADER]
    for name, timestamp, value in rows:
        lines.append(tsv(name, "", "", timestamp, "", "", value))
    return "\n".join(lines) + "\n"


class PerfCaptureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="perf-capture-test-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def script_exe(self, name: str, source: str) -> Path:
        script = self.dir / f"{name}.py"
        script.write_text("#!/usr/bin/env python3\n" + source, encoding="utf-8", newline="\n")
        if os.name == "nt":
            command = subprocess.list2cmdline([sys.executable, str(script)])
            wrapper = self.dir / f"{name}.cmd"
            wrapper.write_bytes(("@echo off\r\n" + command + " %*\r\n").encode("utf-8"))
            return wrapper
        script.chmod(0o755)
        return script

    def exporter(self, cpu: str = "", gpu: str = "", plot: str = "", returncode: int = 0) -> Path:
        source = (
            "import sys\n"
            "args = sys.argv[1:]\n"
            'if "-e" in args:\n'
            f"    sys.stdout.write({cpu!r})\n"
            'elif "-g" in args:\n'
            f"    sys.stdout.write({gpu!r})\n"
            'elif "-p" in args:\n'
            f"    sys.stdout.write({plot!r})\n"
            f"raise SystemExit({returncode})\n"
        )
        return self.script_exe("fake_export", source)

    def capture_exe(self) -> Path:
        source = (
            "import sys\n"
            "args = sys.argv[1:]\n"
            "out = args[args.index('-o') + 1]\n"
            "assert args[args.index('-a') + 1] == '127.0.0.1'\n"
            "with open(out, 'wb') as f:\n"
            "    f.write(b'fake tracy trace')\n"
            'print("Saving trace... done!")\n'
        )
        return self.script_exe("fake_capture", source)

    def trace_file(self, name: str = "smoke.trace", data: bytes = b"fake tracy trace") -> Path:
        path = self.dir / name
        path.write_bytes(data)
        return path

    # -- CLI and executable surface -----------------------------------------

    def test_capture_defaults_are_300_seconds_and_8086(self):
        args = pc.build_parser().parse_args(["capture", "out"])
        self.assertEqual(args.seconds, 300)
        self.assertEqual(args.port, 8086)
        self.assertIsNone(args.capture_exe)
        self.assertIsNone(args.csvexport_exe)

        report_args = pc.build_parser().parse_args(["report", "trace", "out"])
        self.assertEqual(report_args.trace, "trace")
        self.assertEqual(report_args.out_dir, "out")

    def test_export_command_uses_one_literal_tab(self):
        command = pc.export_command(Path("csvexport"), Path("trace.tracy"), ["-e"])
        self.assertEqual(command[1:3], ["-s", "\t"])
        self.assertEqual(command[3:], ["-e", "trace.tracy"])

    def test_missing_executables_fail_clearly(self):
        with self.assertRaises(pc.PerfError) as caught:
            pc.resolve_executable("no-such-tracy-tool-zzz", "tracy-capture", "tracy-capture", "--capture-exe")
        self.assertIn("--capture-exe", str(caught.exception))
        with self.assertRaises(pc.PerfError):
            pc.resolve_executable(str(self.dir / "missing.exe"), "tracy-capture", "tracy-capture", "--capture-exe")
        self.assertTrue(pc._has_dir("./tracy-capture"))
        self.assertFalse(pc._has_dir("tracy-capture"))

    def test_relative_executable_is_resolved_absolute(self):
        with tempfile.TemporaryDirectory(prefix="perf-capture-relative-", dir=Path.cwd()) as tmp:
            tool = Path(tmp) / "tool"
            tool.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            relative = os.path.relpath(tool, Path.cwd())
            resolved = pc.resolve_executable(relative, "tracy-capture", "tracy-capture", "--capture-exe")
            self.assertTrue(resolved.is_absolute())
            self.assertTrue(resolved.samefile(tool))

    # -- CPU ranking and pipeline causes ------------------------------------

    def test_cpu_ranking_aggregation_comma_names_and_pipeline_categories(self):
        rows = [
            ("shader translation", 250, 7),
            ("pipeline: create", 200, 4),
            ("pipeline: load", 120, 2),
            ("pipeline blob: read", 80, 2),
            ("pipeline: wait until made", 300, 5),
            ("pipeline: budgeted worker wait", 40, 1),
            ("host pipeline", 60, 3),
            ("draws 1920x1080, 3 targets", 100, 2),
            ("draws 1920x1080, 3 targets", 50, 1),
            ("title records phase 65: g-buffer, depth prepass", 180, 1),
            ("Alpha", 10, 1),
            ("beta", 10, 1),
        ]
        fake = self.exporter(cpu=cpu_output(rows))
        parsed = []
        pc.run_export(fake, Path("ignored.trace"), ["-e"], pc.CPU_HEADER, lambda line: parsed.append(pc.parse_cpu_row(line)))
        report = pc.build_report(10, parsed, {}, {}, 0, [])
        cpu = report["cpu"]

        self.assertTrue(cpu["available"])
        names = [entry["name"] for entry in cpu["zones"]]
        self.assertEqual(
            names,
            [
                "pipeline: wait until made",
                "shader translation",
                "pipeline: create",
                "title records phase 65: g-buffer, depth prepass",
                "draws 1920x1080, 3 targets",
                "pipeline: load",
                "pipeline blob: read",
                "host pipeline",
                "pipeline: budgeted worker wait",
                "Alpha",
                "beta",
            ],
        )
        draw = next(entry for entry in cpu["zones"] if entry["name"] == "draws 1920x1080, 3 targets")
        self.assertEqual((draw["total_ns"], draw["count"]), (150, 3))
        self.assertEqual(draw["category"], "draw / list / submission")

        categories = {entry["category"]: entry for entry in cpu["categories"]}
        self.assertEqual(categories["title render phases"]["total_ns"], 180)
        self.assertEqual(categories["driver pipeline create"]["total_ns"], 200)
        self.assertEqual(categories["driver pipeline load"]["total_ns"], 120)
        self.assertEqual(categories["pipeline blob cache / IO"]["total_ns"], 80)
        self.assertEqual(categories["pipeline waits / wait path"]["total_ns"], 340)
        self.assertEqual(categories["host pipeline setup"]["total_ns"], 60)
        self.assertEqual(categories["shader translation"]["total_ns"], 250)
        self.assertEqual(categories["other/unclassified"]["total_ns"], 20)
        self.assertEqual(len(categories), 9)

    # -- GPU domains --------------------------------------------------------

    def test_gpu_named_phases_and_operations_stay_separate(self):
        phases = [
            ("phase 65: g-buffer, depth prepass", 1000, 200),
            ("phase 22: cascade shadows", 2000, 100),
            ("phase 35: g-buffer", 3000, 50),
            ("phase 76: g-buffer, trees", 4000, 30),
            ("phase 1: lighting", 5000, 20),
            ("phase 7: mystery", 6000, 10),
            ("phase 8", 7000, 5),
            ("phase 38: ped damage", 8000, 7),
            ("phase 79: g-buffer, hair", 9000, 8),
            ("phase 18: reflection map", 10000, 6),
            ("phase 15: scene, post effects", 11000, 4),
            ("phase 30: hud", 12000, 3),
        ]
        operations = [
            ("draws 1920x1080, 3 targets", 100, 150),
            ("dispatches 640x360", 200, 40),
            ("Alpha", 300, 20),
            ("beta", 400, 20),
            ("mystery op", 500, 10),
            ("negative", 600, -5),
        ]
        fake = self.exporter(
            cpu=cpu_output([]),
            gpu=gpu_output(phases + operations),
            plot=plot_output([]),
        )
        report = pc.analyze_trace(self.trace_file(), fake)
        gpu = report["gpu"]

        self.assertTrue(gpu["available"])
        self.assertEqual(gpu["phase_total_ns"], 443)
        self.assertEqual(gpu["operation_total_ns"], 240)
        self.assertNotIn("total_ns", gpu)
        self.assertEqual(gpu["ignored_event_count"], 1)
        self.assertEqual(gpu["phase_event_count"], 12)
        self.assertEqual(gpu["operation_event_count"], 5)

        phase_names = [entry["name"] for entry in gpu["phases"]]
        operation_names = [entry["name"] for entry in gpu["operations"]]
        self.assertEqual(
            phase_names,
            [
                "phase 65: g-buffer, depth prepass",
                "phase 22: cascade shadows",
                "phase 35: g-buffer",
                "phase 76: g-buffer, trees",
                "phase 1: lighting",
                "phase 7: mystery",
                "phase 79: g-buffer, hair",
                "phase 38: ped damage",
                "phase 18: reflection map",
                "phase 8",
                "phase 15: scene, post effects",
                "phase 30: hud",
            ],
        )
        self.assertEqual(
            operation_names,
            ["draws 1920x1080, 3 targets", "dispatches 640x360", "Alpha", "beta", "mystery op"],
        )
        self.assertTrue(all(name.startswith("phase ") for name in phase_names))
        self.assertTrue(all(not name.startswith("phase ") for name in operation_names))
        self.assertNotIn("draws 1920x1080, 3 targets", phase_names)
        self.assertNotIn("phase 65: g-buffer, depth prepass", operation_names)

        phase_categories = {entry["category"]: entry for entry in gpu["phase_categories"]}
        self.assertEqual(phase_categories["geometry / g-buffer"]["total_ns"], 250)
        self.assertEqual(phase_categories["shadows"]["total_ns"], 100)
        self.assertEqual(phase_categories["vegetation"]["total_ns"], 30)
        self.assertEqual(phase_categories["lighting"]["total_ns"], 20)
        self.assertEqual(phase_categories["characters (named passes)"]["total_ns"], 15)
        self.assertEqual(phase_categories["reflections"]["total_ns"], 6)
        self.assertEqual(phase_categories["post effects"]["total_ns"], 4)
        self.assertEqual(phase_categories["UI"]["total_ns"], 3)
        self.assertEqual(phase_categories["other/unclassified"]["total_ns"], 15)
        self.assertEqual(
            [entry["category"] for entry in gpu["phase_categories"]],
            ["geometry / g-buffer", "shadows", "vegetation", "lighting",
             "characters (named passes)", "other/unclassified", "reflections", "post effects", "UI"],
        )

        operation_categories = {entry["category"]: entry for entry in gpu["operation_categories"]}
        self.assertEqual(operation_categories["draws"]["total_ns"], 150)
        self.assertEqual(operation_categories["dispatches"]["total_ns"], 40)
        self.assertEqual(operation_categories["other/unclassified"]["total_ns"], 50)
        self.assertEqual(report["cpu"]["available"], False)
        self.assertEqual(report["frame_timing"]["available"], False)

    def test_character_phase_names_are_exact(self):
        self.assertEqual(pc.gpu_phase_category("ped damage"), "characters (named passes)")
        for name in ("g-buffer, hair", "hair cascade shadows"):
            with self.subTest(name=name):
                self.assertEqual(pc.gpu_phase_category(name), "characters (named passes)")
        self.assertEqual(pc.gpu_phase_category("torpedo mission"), "other/unclassified")
        self.assertEqual(pc.gpu_phase_category("chair shadow"), "shadows")

    def test_gpu_events_aggregate_by_label_and_classify_once(self):
        events = [
            ("phase 1: lighting", 0, 10),
            ("phase 1: lighting", 1, 20),
            ("draws 1920x1080, 3 targets", 2, 5),
            ("draws 1920x1080, 3 targets", 3, 7),
        ]
        fake = self.exporter(cpu=cpu_output([]), gpu=gpu_output(events), plot=plot_output([]))
        with mock.patch.object(pc, "phase_info", wraps=pc.phase_info) as counted:
            report = pc.analyze_trace(self.trace_file(), fake)

        self.assertEqual(counted.call_count, 2)
        phase = report["gpu"]["phases"][0]
        self.assertEqual((phase["name"], phase["total_ns"], phase["count"]), ("phase 1: lighting", 30, 2))
        operation = report["gpu"]["operations"][0]
        self.assertEqual(
            (operation["name"], operation["total_ns"], operation["count"]),
            ("draws 1920x1080, 3 targets", 12, 2),
        )

    def test_gpu_operation_categories_for_copies_waits_and_layer_work(self):
        expected = {
            "layer: texture uploads": "copies / uploads",
            "what shaders wrote: copy back": "copies / uploads",
            "layer: title's waits for earlier work, recorded again": "waits / fences",
            "object_send": "list / submission bookkeeping",
            "layer: preludes": "layer work",
            "title records a phase": "other/unclassified",
            "pixel 0123456789": "shader programs",
        }
        for name, category in expected.items():
            with self.subTest(name=name):
                self.assertEqual(pc.gpu_operation_category(name), category)

    # -- frame plot ---------------------------------------------------------

    def test_frame_plot_selects_exact_name_and_computes_interval_stats(self):
        rows = [
            (pc.PLOT_NAME, 0, 16),
            ("Frame", 0, 100),
            ("draws", 0, 50),
            ("frame ms extra", 0, 30),
            (pc.PLOT_NAME, 10_000_000, 0),
            (pc.PLOT_NAME, 20_000_000, -2),
            (pc.PLOT_NAME, 30_000_000, "nan"),
            (pc.PLOT_NAME, 40_000_000, "inf"),
            (pc.PLOT_NAME, 50_000_000, 20),
            (pc.PLOT_NAME, 60_000_000, 10),
            (pc.PLOT_NAME, 70_000_000, 100),
            (pc.PLOT_NAME, 80_000_000, 40),
        ]
        fake = self.exporter(cpu=cpu_output([]), gpu=gpu_output([]), plot=plot_output(rows))
        samples = []
        pc.run_export(fake, Path("ignored.trace"), ["-u", "-p", "-f", pc.PLOT_NAME], pc.PLOT_HEADER,
                      lambda line: self._add_plot(line, samples))
        self.assertEqual(len(samples), 5)

        report = pc.build_report(10, [], {}, {}, 0, samples)
        frames = report["frame_timing"]
        self.assertTrue(frames["available"])
        self.assertEqual(frames["sample_count"], 5)
        self.assertEqual(frames["interval_count"], 4)
        self.assertAlmostEqual(frames["span_ms"], 80.0)
        self.assertAlmostEqual(frames["mean_ms"], 42.5)
        self.assertAlmostEqual(frames["fps"], 1000.0 / 42.5)
        self.assertAlmostEqual(frames["p50_ms"], 20.0)
        self.assertAlmostEqual(frames["p95_ms"], 100.0)
        self.assertAlmostEqual(frames["p99_ms"], 100.0)
        self.assertAlmostEqual(frames["max_ms"], 100.0)
        self.assertIsNone(frames["coverage"])

    @staticmethod
    def _add_plot(line, samples):
        row = pc.parse_plot_row(line)
        if row is not None:
            samples.append(row)

    def test_plot_row_ignores_a_matching_cpu_zone_row(self):
        zone_row = tsv(pc.PLOT_NAME, "src\\main.rs", 12, 1000, 500, 7, 16.0)
        self.assertIsNone(pc.parse_plot_row(zone_row))

    def test_short_window_coverage_is_partial_or_full_with_tolerance(self):
        def coverage(span_seconds, requested):
            samples = [(0, 16.0), (int(span_seconds * 1e9), 16.0)]
            return pc.frame_timing(samples, requested)

        self.assertEqual(coverage(10, 300)["coverage"], "partial")
        self.assertEqual(coverage(296, 300)["coverage"], "full")
        self.assertEqual(coverage(284, 300)["coverage"], "partial")
        self.assertEqual(coverage(9.5, 10)["coverage"], "full")
        self.assertEqual(coverage(8.9, 10)["coverage"], "partial")

        empty = pc.frame_timing([], 300)
        self.assertFalse(empty["available"])
        self.assertEqual(empty["coverage"], "unknown")
        self.assertEqual(pc.frame_timing([], None)["coverage"], "unknown")
        for key in ("span_ms", "mean_ms", "fps", "p50_ms", "p95_ms", "p99_ms", "max_ms"):
            self.assertIsNone(empty[key])

        no_request = pc.frame_timing([(0, 16.0), (10_000_000_000, 16.0)], None)
        self.assertIsNone(no_request["coverage"])

    def test_cpu_only_report_is_valid_and_does_not_claim_the_requested_duration(self):
        report = pc.build_report(
            100,
            [("dstorage: read", 500, 2)],
            {},
            {},
            0,
            [],
            capture_seconds=300,
            capture_port=8086,
        )
        self.assertTrue(report["cpu"]["available"])
        self.assertFalse(report["gpu"]["available"])
        self.assertFalse(report["frame_timing"]["available"])
        self.assertEqual(report["frame_timing"]["coverage"], "unknown")
        self.assertEqual(report["capture"], {"requested_seconds": 300, "port": 8086})
        markdown = pc.render_markdown(report)
        self.assertIn("does not establish a 300-second run", markdown)
        self.assertIn("GPU named render phases", markdown)
        self.assertIn("Unavailable", markdown)

    def test_report_requires_usable_data(self):
        with self.assertRaises(pc.PerfError):
            pc.build_report(1, [], {}, {}, 0, [])
        with self.assertRaises(pc.PerfError):
            pc.build_report(1, [], {}, {}, 4, [])

    # -- capture safety -----------------------------------------------------

    def test_capture_evidence_and_failure_markers(self):
        trace = self.trace_file()
        self.assertEqual(pc.validate_capture(trace, 0, "Saving trace... done!"), len(b"fake tracy trace"))
        for output in (
            "Instrumentation failure: the client failed",
            "Saving trace...\x1b[31m failed!\x1b[0m",
        ):
            with self.subTest(output=output), self.assertRaises(pc.PerfError):
                pc.validate_capture(trace, 0, output)
        with self.assertRaises(pc.PerfError):
            pc.validate_capture(trace, 2, "")
        with self.assertRaises(pc.PerfError) as caught:
            pc.validate_capture(trace, 9, "fatal: handshake failed\n")
        message = str(caught.exception)
        self.assertIn("exit code 9", message)
        self.assertIn("fatal: handshake failed", message)
        empty = self.trace_file("empty.trace", b"")
        with self.assertRaises(pc.PerfError):
            pc.validate_capture(empty, 0, "")

    def test_capture_times_out_with_seconds_plus_sixty(self):
        with mock.patch.object(
            pc.subprocess, "run", side_effect=subprocess.TimeoutExpired(["tracy-capture"], 61)
        ):
            with self.assertRaises(pc.PerfError) as caught:
                pc.run_capture(Path("capture"), Path("trace"), 1, 8086)
        self.assertIn("61 s", str(caught.exception))

    def test_capture_command_and_end_to_end_report(self):
        exporter = self.exporter(
            cpu=cpu_output([("title records phase 65: g-buffer, depth prepass", 100, 1)]),
            gpu=gpu_output([("phase 65: g-buffer, depth prepass", 0, 100)]),
            plot=plot_output([(pc.PLOT_NAME, 0, 16.0), (pc.PLOT_NAME, 10_000_000, 16.0)]),
        )
        capture = self.capture_exe()
        out = self.dir / "capture-out"
        markdown = pc.capture(out, seconds=1, port=8090, capture_exe=str(capture), csvexport_exe=str(exporter))
        self.assertEqual(markdown, out / "report.md")
        self.assertTrue((out / "capture.tracy").is_file())
        report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["capture"], {"requested_seconds": 1, "port": 8090})
        self.assertTrue(report["cpu"]["available"])
        self.assertTrue(report["gpu"]["available"])
        self.assertIn("title render phases", {entry["category"] for entry in report["cpu"]["categories"]})

        with self.assertRaises(pc.PerfError):
            pc.capture(out, seconds=1, port=8090, capture_exe=str(capture), csvexport_exe=str(exporter))

    # -- exporter failures --------------------------------------------------

    def test_export_rejects_bad_header(self):
        fake = self.exporter(cpu="wrong\theader\n", returncode=0)
        with self.assertRaises(pc.PerfError) as caught:
            pc.run_export(fake, Path("trace"), ["-e"], "expected\theader", lambda line: None)
        self.assertIn("unexpected tracy-csvexport header", str(caught.exception))

    def test_export_rejects_nonzero_exit(self):
        fake = self.exporter(cpu=cpu_output([]), returncode=3)
        with self.assertRaises(pc.PerfError) as caught:
            pc.run_export(fake, Path("trace"), ["-e"], pc.CPU_HEADER, lambda line: None)
        self.assertIn("exit code 3", str(caught.exception))

    def test_export_rejects_bad_numeric_data(self):
        bad = pc.CPU_HEADER + "\n" + tsv("zone", "src", 1, "not-a-number", 0, 1, 0, 0, 0, 0) + "\n"
        fake = self.exporter(cpu=bad)
        with self.assertRaises(pc.PerfError):
            pc.run_export(fake, Path("trace"), ["-e"], pc.CPU_HEADER,
                          lambda line: pc.parse_cpu_row(line))
        with self.assertRaises(pc.PerfError):
            pc.parse_cpu_row(tsv("zone", "src", 1, 1, 0, 1, 0, 0, 0))
        with self.assertRaises(pc.PerfError):
            pc.parse_gpu_row(tsv("phase 1: lighting", "", "start", 10))
        with self.assertRaises(pc.PerfError):
            pc.parse_plot_row(tsv(pc.PLOT_NAME, "", "", 0, "", "", "value"))

    def test_empty_or_missing_trace_fails(self):
        with self.assertRaises(pc.PerfError):
            pc.check_trace(self.dir / "missing.trace")
        empty = self.trace_file("empty.trace", b"")
        with self.assertRaises(pc.PerfError):
            pc.check_trace(empty)

    # -- no overwrite -------------------------------------------------------

    def test_report_and_capture_refuse_to_overwrite(self):
        fake = self.exporter(cpu=cpu_output([]), gpu=gpu_output([]), plot=plot_output([]))
        trace = self.trace_file()
        out = self.dir / "report-out"
        out.mkdir()
        (out / "report.md").write_text("keep me\n", encoding="utf-8")
        with self.assertRaises(pc.PerfError):
            pc.report(trace, out, csvexport_exe=str(fake))
        self.assertEqual((out / "report.md").read_text(encoding="utf-8"), "keep me\n")
        self.assertFalse((out / "report.json").exists())

        capture_out = self.dir / "capture-out"
        capture_out.mkdir()
        (capture_out / "capture.tracy").write_bytes(b"keep me")
        with self.assertRaises(pc.PerfError):
            pc.capture(capture_out, seconds=1, port=8090, capture_exe="missing", csvexport_exe="missing")
        self.assertEqual((capture_out / "capture.tracy").read_bytes(), b"keep me")
        self.assertFalse((capture_out / "report.md").exists())

    def test_report_end_to_end_and_no_paths_in_report(self):
        fake = self.exporter(
            cpu=cpu_output([("dstorage: read", 100, 1)]),
            gpu=gpu_output([("phase 1: lighting", 0, 50)]),
            plot=plot_output([(pc.PLOT_NAME, 0, 16.0), (pc.PLOT_NAME, 10_000_000, 16.0)]),
        )
        trace = self.trace_file()
        out = self.dir / "report-out"
        markdown = pc.report(trace, out, csvexport_exe=str(fake))
        self.assertEqual(markdown, out / "report.md")
        payload = (out / "report.json").read_text(encoding="utf-8")
        report = json.loads(payload)
        self.assertEqual(report["schema"], pc.SCHEMA_ID)
        self.assertNotIn(str(trace), payload)
        self.assertNotIn("smoke.trace", payload)
        self.assertNotIn(b"\r\n", (out / "report.md").read_bytes())
        self.assertIn("## CPU zones (self time)", (out / "report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
