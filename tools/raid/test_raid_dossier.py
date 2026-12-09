"""Unit tests for raid_dossier.py. Standard library only; builds synthetic run directories.

Run with: python3 -m unittest discover -s tools/raid -v
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import raid_dossier as rd  # noqa: E402

REPO = "acme/widgets"
CASES = [
    {"case": "acme__widgets-101", "pr": 101, "title": "Honor Retry-After in the retry backoff",
     "merged_at": "2026-11-03T10:00:00Z"},
    {"case": "acme__widgets-102", "pr": 102, "title": "Escape <script> & | in rendered names",
     "merged_at": "2026-11-20T10:00:00Z"},
    {"case": "acme__widgets-103", "pr": 103, "title": "Handle empty pages in the paginator",
     "merged_at": "2026-12-01T10:00:00Z"},
]

JEST_FAILURE = "\n".join(
    ["> widgets@1.0.0 test", "> jest src/render.test.ts", ""]
    + [f"setup step {index} done" for index in range(40)]
    + [
        "\x1b[1m\x1b[31mFAIL\x1b[39m\x1b[22m src/render.test.ts",
        "  render",
        "    ✓ renders plain names (3 ms)",
        "    ✕ escapes script tags (5 ms)",
        "",
        "",
        "  ● render › escapes script tags",
        "",
        "    expect(received).toBe(expected) // Object.is equality",
        "",
        '    Expected: "&lt;script&gt;"',
        '    Received: "<script>"',
    ]
    + [f"      at Object.<anonymous> (src/render.test.ts:{line}:7)" for line in range(60)]
)
VITEST_FAILURE = "\n".join(
    [
        " RUN  v2.1.0 /app",
        "",
        " ❯ src/retry.test.ts (4 tests | 1 failed) 12ms",
        "   × retry > honors Retry-After",
        "     → expected 2000 to be 5000 // Object.is equality",
        "",
        " Test Files  1 failed (1)",
        "      Tests  1 failed | 3 passed (4)",
    ]
)

CLAUDE_INPUT = {"startup_args": ["--model", "claude-opus-5-5", "--effort", "high"], "run_args": []}
CODEX_INPUT = {"config_toml": 'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\n'}

CLAUDE_INSTANCES = [
    {"case": "acme__widgets-101", "state": "succeeded", "runtime_ms": 300_000, "agent_seconds": 240,
     "usage": {"input_tokens": 100_000, "output_tokens": 10_000, "tool_calls": 12},
     "egress": [("api.anthropic.com", True), ("api.anthropic.com", True), ("statsig.anthropic.com", False)],
     "stripped": True},
    {"case": "acme__widgets-102", "state": "test_failed", "runtime_ms": 600_000, "agent_seconds": 480,
     "usage": {"input_tokens": 200_000, "output_tokens": 20_000, "tool_calls": 30},
     "egress": [("api.anthropic.com", True), ("statsig.anthropic.com", False), ("169.254.169.254", False)],
     "stripped": True, "stderr": JEST_FAILURE},
    {"case": "acme__widgets-103", "state": "succeeded", "runtime_ms": 420_000, "agent_seconds": 360,
     "usage": {"input_tokens": 300_000, "output_tokens": 30_000, "tool_calls": 18},
     "egress": [], "stripped": True},
]
CODEX_INSTANCES = [
    {"case": "acme__widgets-101", "state": "test_failed", "runtime_ms": 200_000, "agent_seconds": 150,
     "usage": {"input_tokens": 50_000, "output_tokens": 5_000, "tool_calls": 9},
     "egress": [("chatgpt.com", True)] * 4 + [("mcp-proxy.internal.example", False)] * 2,
     "stripped": True, "stdout": VITEST_FAILURE, "stderr": "AssertionError: expected 2000 to be 5000"},
    {"case": "acme__widgets-102", "state": "test_failed", "runtime_ms": 260_000, "agent_seconds": 200,
     "usage": {"input_tokens": 70_000, "output_tokens": 7_000, "tool_calls": 11},
     "egress": [("chatgpt.com", True)] * 2 + [("mcp-proxy.internal.example", False), ("ab.chatgpt.com", False)],
     "stripped": True, "stdout": "FAIL src/render.test.ts\n  ● render › escapes script tags"},
    {"case": "acme__widgets-103", "state": "infra_failed", "runtime_ms": 30_000, "usage": None,
     "reason": "image_build_failed"},
]


def write_suite(root: Path) -> Path:
    suite = root / "suite"
    suite.mkdir()
    kept = [dict(case, url=f"https://github.com/{REPO}/pull/{case['pr']}", docker_verified=True) for case in CASES]
    report = {"repo": REPO, "generated_at": "2026-12-08T12:00:00Z", "docker_verified": True, "kept": kept}
    (suite / "harvest_report.json").write_text(json.dumps(report), encoding="utf-8")
    return suite


def write_run(root: Path, name: str, agent_input: dict, specs: list[dict]) -> Path:
    """A margin run output directory laid out the way margin run writes one."""
    run = root / name
    (run / "internal").mkdir(parents=True)
    bundle = {"resolved_snapshot": {"agent": {"config": {"name": name, "mode": "direct", "input": agent_input}}}}
    (run / "internal" / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    start = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)
    stamp = "%Y-%m-%dT%H:%M:%S.123456789Z"
    summaries = []
    for ordinal, spec in enumerate(specs):
        instance_id = f"run_{name}-inst-{ordinal + 1:04d}"
        directory = run / "instances" / instance_id
        (directory / "test").mkdir(parents=True)
        (directory / "run").mkdir()
        result = {
            "instance_id": instance_id,
            "case_id": spec["case"],
            "final_state": spec["state"],
            "usage": spec.get("usage"),
            "files": {
                "test": {
                    "test_stdout": f"instances/{instance_id}/test/test_stdout.txt",
                    "test_stderr": f"instances/{instance_id}/test/test_stderr.txt",
                }
            },
        }
        if "agent_seconds" in spec:
            result["agent_started_at"] = start.strftime(stamp)
            result["agent_ended_at"] = (start + dt.timedelta(seconds=spec["agent_seconds"])).strftime(stamp)
        (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (directory / "test" / "test_stdout.txt").write_text(spec.get("stdout", ""), encoding="utf-8")
        (directory / "test" / "test_stderr.txt").write_text(spec.get("stderr", ""), encoding="utf-8")
        if "egress" in spec:
            lines = [
                json.dumps({"ts": "2026-12-08T06:01:00Z", "method": "CONNECT", "host": host, "port": "443",
                            "allowed": allowed, "reason": "allowlisted" if allowed else "host not in allowlist"})
                for host, allowed in spec["egress"]
            ]
            (directory / "egress_audit.jsonl").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        if spec.get("stripped"):
            step = {"v": 1, "kind": "step", "ts": "2026-12-08T06:00:00Z", "step": "sealed.git.strip",
                    "status": "completed", "details": {"git_dir": "/app/.git"}}
            log = json.dumps(dict(step, status="start")) + "\n" + json.dumps(step) + "\n"
            (directory / "run" / "agent_server_control.log").write_text(log, encoding="utf-8")
        summaries.append({
            "instance_id": instance_id, "ordinal": ordinal, "case_id": spec["case"], "final_state": spec["state"],
            "infra_failure_reason": spec.get("reason"), "runtime_ms": spec.get("runtime_ms"),
            "usage": spec.get("usage"),
        })
    results = {"run_id": f"run_{name}", "state": "completed", "total_cases": len(specs), "instances": summaries}
    (run / "results.json").write_text(json.dumps(results), encoding="utf-8")
    return run


class FixtureMixin:
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.suite_dir = write_suite(cls.root)
        cls.claude_dir = write_run(cls.root, "claude", CLAUDE_INPUT, CLAUDE_INSTANCES)
        cls.codex_dir = write_run(cls.root, "codex", CODEX_INPUT, CODEX_INSTANCES)

    def build(self, pricing=None, runs=None):
        suite = rd.load_suite(self.suite_dir)
        runs = runs or [rd.load_run("Claude Code", self.claude_dir), rd.load_run("Codex", self.codex_dir)]
        return rd.build_dossier(REPO, suite, runs, pricing or rd.load_pricing(None), date=dt.date(2026, 12, 9))


class MetricsTest(FixtureMixin, unittest.TestCase):
    def test_pass_rates_count_infra_separately(self):
        dossier = self.build()
        claude, codex = dossier.metrics["Claude Code"], dossier.metrics["Codex"]
        self.assertEqual((claude.passed, claude.valid, claude.total, claude.infra), (2, 3, 3, 0))
        self.assertEqual((codex.passed, codex.valid, codex.total, codex.infra), (0, 2, 3, 1))
        kpis = dict(dossier.kpi_rows())
        self.assertEqual(kpis["Pass rate (valid cases)"], ["2/3 (66.7%)", "0/2 (0.0%)"])
        self.assertEqual(kpis["Pass rate (all cases)"], ["2/3 (66.7%)", "0/3 (0.0%)"])
        self.assertEqual(kpis["Infra failures (not in valid cases)"], ["0", "1"])

    def test_missing_cases_count_against_the_all_cases_rate(self):
        partial = write_run(self.root / "partial", "gemini", {"model": "gemini-4-neon-high"}, [
            dict(CLAUDE_INSTANCES[0]),
            {"case": "other__repo-9", "state": "succeeded", "runtime_ms": 1000, "usage": None},
        ])
        dossier = self.build(runs=[rd.load_run("Antigravity", partial)])
        metrics = dossier.metrics["Antigravity"]
        self.assertEqual((metrics.passed, metrics.valid, metrics.total, metrics.not_run), (1, 1, 3, 2))
        self.assertTrue(any("left out 1 instance" in warning for warning in dossier.warnings))

    def test_cost_per_solved_pr(self):
        dossier = self.build()
        claude, codex = dossier.metrics["Claude Code"], dossier.metrics["Codex"]
        # Claude: 600K in x $4 + 60K out x $20 = $3.60 over 2 solved PRs.
        self.assertEqual((claude.input_tokens, claude.output_tokens, claude.tool_calls), (600_000, 60_000, 60))
        self.assertAlmostEqual(claude.cost, 3.60)
        self.assertAlmostEqual(claude.cost_per_solved, 1.80)
        # Codex: 120K in x $2 + 12K out x $10 = $0.36, nothing solved.
        self.assertAlmostEqual(codex.cost, 0.36)
        self.assertIsNone(codex.cost_per_solved)
        self.assertEqual(codex.without_usage, 1)
        self.assertEqual(dict(dossier.kpi_rows())["Cost per solved PR"], ["$1.80", "N/A"])

    def test_pricing_override_by_model_and_label(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "prices.json"
            path.write_text(json.dumps({
                "claude-opus-5-5": {"input_per_mtok": 5, "output_per_mtok": 25},
                "Codex": {"input_per_mtok": 1, "output_per_mtok": 1},
            }), encoding="utf-8")
            dossier = self.build(pricing=rd.load_pricing(path))
        self.assertAlmostEqual(dossier.metrics["Claude Code"].cost, 4.50)
        self.assertAlmostEqual(dossier.metrics["Claude Code"].cost_per_solved, 2.25)
        self.assertAlmostEqual(dossier.metrics["Codex"].cost, 0.132)
        self.assertIn("--pricing-json entry for 'Codex'", dossier.runs[1].price_source)

    def test_latency_uses_agent_time_of_cases_that_ran(self):
        dossier = self.build()
        claude, codex = dossier.metrics["Claude Code"], dossier.metrics["Codex"]
        self.assertEqual((claude.agent_median, claude.agent_mean), (360, 360))
        self.assertEqual(codex.agent_median, 175)  # the infra failure has no agent time
        self.assertEqual(dict(dossier.kpi_rows())["Median latency (agent time)"], ["6m 00s", "2m 55s"])

    def test_egress_aggregates_blocked_hosts_across_cases(self):
        dossier = self.build()
        claude, codex = (run.egress for run in dossier.runs)
        self.assertEqual(claude.allowed, 3)
        self.assertEqual(dict(claude.allowed_hosts), {"api.anthropic.com": 3})
        self.assertEqual(claude.blocked, 3)
        self.assertEqual(dict(claude.blocked_hosts), {"statsig.anthropic.com": 2, "169.254.169.254": 1})
        self.assertEqual(codex.blocked, 4)
        self.assertEqual(dict(codex.blocked_hosts), {"mcp-proxy.internal.example": 3, "ab.chatgpt.com": 1})
        self.assertEqual(dict(dossier.kpi_rows())["Blocked egress attempts"], ["3 (2 hosts)", "4 (2 hosts)"])
        self.assertTrue(dossier.all_sealed)

    def test_traces_prefer_a_pr_another_agent_solved(self):
        traces = self.build().traces
        self.assertEqual([(trace.case.pr, trace.agent) for trace in traces], [(101, "Codex"), (102, "Claude Code")])
        self.assertEqual(traces[0].summary, "Codex failed; Claude Code passed.")
        self.assertEqual(traces[1].summary, "Every agent failed this PR.")
        self.assertIn("   × retry > honors Retry-After", traces[0].excerpt)
        self.assertIn("AssertionError: expected 2000 to be 5000", traces[0].excerpt)
        for trace in traces:
            self.assertLessEqual(len(trace.excerpt), 25)


class ExcerptTest(unittest.TestCase):
    def test_starts_at_the_failure_and_stops_at_25_lines(self):
        excerpt = rd.failure_excerpt(JEST_FAILURE)
        self.assertEqual(len(excerpt), 25)
        self.assertEqual(excerpt[0], "FAIL src/render.test.ts")
        self.assertIn("  ● render › escapes script tags", excerpt)
        self.assertEqual(excerpt[-1], "… 47 more lines")
        self.assertFalse(any("\x1b" in line or "setup step" in line for line in excerpt))
        self.assertNotIn(("", ""), list(zip(excerpt, excerpt[1:])))  # blank runs collapsed

    def test_skips_jest_console_blocks(self):
        text = "  ● Console\n\n    console.log\n      hello\n\n  ● suite › breaks\n\n    expect(1).toBe(2)"
        excerpt = rd.failure_excerpt(text)
        self.assertEqual(excerpt[3], "  ● suite › breaks")

    def test_without_a_marker_keeps_the_tail(self):
        excerpt = rd.failure_excerpt("\n".join(f"line {index}" for index in range(100)))
        self.assertEqual(excerpt[0], "line 75")
        self.assertEqual(len(excerpt), 25)
        self.assertEqual(rd.failure_excerpt(""), ["(no test output was captured)"])


class PricingTest(unittest.TestCase):
    def test_normalize_model(self):
        prices = rd.DEFAULT_PRICING
        self.assertEqual(rd.normalize_model("gemini-4-neon-high", prices), "gemini-4-neon")
        self.assertEqual(rd.normalize_model("openai/gpt-6.2-sol", prices), "gpt-6.2-sol")
        self.assertEqual(rd.normalize_model("sonnet", prices), "claude-sonnet-5-5")
        self.assertEqual(rd.normalize_model("Claude-Opus-5-5", prices), "claude-opus-5-5")
        self.assertIsNone(rd.normalize_model("gpt-5.4", prices))

    def test_model_from_bundle_and_label_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            claude = write_run(root, "claude", CLAUDE_INPUT, [])
            codex = write_run(root, "codex", CODEX_INPUT, [])
            bare = write_run(root, "bare", {}, [])
            self.assertEqual(rd.model_from_bundle(claude), "claude-opus-5-5")
            self.assertEqual(rd.model_from_bundle(codex), "gpt-6.2-sol")
            self.assertIsNone(rd.model_from_bundle(bare))
            labelled = rd.load_run("Antigravity Gemini 4 Neon High", bare)
            price, source = rd.resolve_price(labelled, rd.DEFAULT_PRICING)
            self.assertEqual(price, rd.DEFAULT_PRICING["gemini-4-neon"])
            self.assertIn("matched from the run label", source)
            self.assertEqual(rd.resolve_price(rd.load_run("Mystery", bare), rd.DEFAULT_PRICING)[0], None)


class RenderTest(FixtureMixin, unittest.TestCase):
    def run_cli(self, *extra):
        out = self.root / "out"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = rd.main([
                "--repo", REPO, "--suite", str(self.suite_dir),
                "--run", f"Claude Code Opus 5.5={self.claude_dir}", "--run", f"Codex={self.codex_dir}",
                "--out", str(out), *extra,
            ])
        return code, out, stderr.getvalue()

    def test_writes_markdown_dossier(self):
        code, out, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        markdown = (out / "dossier.md").read_text(encoding="utf-8")
        self.assertTrue(markdown.startswith("# MarginLab Sealed Agent Audit — `acme/widgets`"))
        self.assertIn("**PR window:** 3 PRs merged Nov 3 – Dec 1, 2026", markdown)
        self.assertIn("Allowlist-only egress, stripped `.git`, offline verification", markdown)
        self.assertIn("| Cost per solved PR | $1.80 | N/A |", markdown)
        self.assertIn("| Blocked egress attempts | 3 (2 hosts) | 4 (2 hosts) |", markdown)
        self.assertIn("| [#101](https://github.com/acme/widgets/pull/101) | Honor Retry-After", markdown)
        self.assertIn("Escape &lt;script> & \\| in rendered names", markdown)
        self.assertIn("### PR #101 — Honor Retry-After in the retry backoff", markdown)
        self.assertEqual(markdown.count("```text"), 2)

    def test_writes_standalone_print_html(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        page = (out / "dossier.html").read_text(encoding="utf-8")
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIn("@page", page)
        self.assertIn("MarginLab Sealed Agent Audit — <code>acme/widgets</code>", page)
        self.assertIn("Escape &lt;script&gt; &amp; | in rendered names", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("<link", page)
        self.assertIn('<span class="chip infra_failed">Infra</span>', page)
        self.assertIn("<td>$1.80</td><td>N/A</td>", page)
        self.assertEqual(page.count("<pre>"), 2)

    def test_badge_needs_every_run_sealed(self):
        unsealed = write_run(self.root / "unsealed", "claude", CLAUDE_INPUT, [
            {key: value for key, value in spec.items() if key not in ("egress", "stripped")}
            for spec in CLAUDE_INSTANCES
        ])
        dossier = self.build(runs=[rd.load_run("Claude Code", unsealed), rd.load_run("Codex", self.codex_dir)])
        self.assertFalse(dossier.all_sealed)
        markdown = rd.render_markdown(dossier)
        self.assertNotIn("Allowlist-only egress", markdown)
        self.assertIn("Not every case ran sealed", markdown)
        self.assertIn("| Blocked egress attempts | n/a (not sealed) | 4 (2 hosts) |", markdown)

    def test_rejects_bad_run_arguments(self):
        for run_args in (["--run", "no-separator"], ["--run", f"A={self.claude_dir}", "--run", f"A={self.codex_dir}"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                rd.parse_args(["--repo", REPO, "--suite", str(self.suite_dir), "--out", "x", *run_args])
            self.assertEqual(raised.exception.code, 2)


class TimeTest(unittest.TestCase):
    def test_parses_go_timestamps(self):
        self.assertEqual(rd.parse_time("2026-12-09T04:48:24.746683773Z").microsecond, 746683)
        self.assertEqual(rd.parse_time("2026-12-09T04:48:24.5Z").microsecond, 500000)
        self.assertEqual(rd.parse_time("2026-12-09T04:48:24-05:00").utcoffset(), dt.timedelta(hours=-5))
        self.assertIsNone(rd.parse_time("yesterday"))
        result = {"agent_started_at": "2026-12-09T04:48:24.746683773Z", "agent_ended_at": "2026-12-09T04:48:49.949119639Z"}
        self.assertAlmostEqual(rd.agent_seconds(result), 25.202436)


if __name__ == "__main__":
    unittest.main()
