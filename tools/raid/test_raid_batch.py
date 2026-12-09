"""Unit tests for raid_batch.py. Standard library only; every harvest, margin run and Docker call is faked.

Run with: python3 -m unittest discover -s tools/raid -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import raid_batch as rb  # noqa: E402
import raid_dossier as rd  # noqa: E402
import test_raid_dossier as fx  # noqa: E402  (writes margin-style run directories)

CLAUDE, CODEX = "Claude Code", "Codex"
STATE = {"P": "succeeded", "F": "test_failed", "I": "infra_failed"}
AGENT_INPUTS = {
    CLAUDE: {"startup_args": ["--model", "claude-opus-5-5"]},
    CODEX: {"config_toml": 'model = "gpt-6.1-sol"\n'},
}
EGRESS = {
    CLAUDE: [("api.anthropic.com", True), ("statsig.anthropic.com", False)],
    CODEX: [("chatgpt.com", True), ("mcp.example.dev", False), ("ab.chatgpt.com", False)],
}
FAILING_OUTPUT = "FAIL src/widget.test.ts\n  ● widget › renders\n\n    expect(received).toBe(expected)"


def value_after(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def harvest_case(repo: str, index: int) -> dict:
    owner, name = repo.split("/")
    pr = 101 + index
    return {
        "case": f"{owner}__{name}-{pr}",
        "pr": pr,
        "title": f"Fix widget edge case {pr}",
        "url": f"https://github.com/{repo}/pull/{pr}",
        "merged_at": f"2026-11-{10 + index:02d}T12:00:00Z",
    }


def run_spec(case: str, mark: str, label: str) -> dict:
    spec = {"case": case, "state": STATE[mark], "runtime_ms": 90_000}
    if mark != "I":
        spec.update(
            agent_seconds=60,
            usage={"input_tokens": 100_000, "output_tokens": 10_000, "tool_calls": 7},
            egress=EGRESS[label],
            stripped=True,
            stderr="" if mark == "P" else FAILING_OUTPUT,
        )
    return spec


class Plan:
    """What the fake harvest, margin and dossier steps do for one repo."""

    def __init__(self, kept=3, runs=None, harvest="ok", dossier="ok", error=None, discards=None):
        self.kept = kept
        self.runs = runs or {}  # label -> pass/fail pattern like "PPF", "fail" (no results) or "raise"
        self.harvest = harvest  # ok | crash | timeout
        self.dossier = dossier  # ok | fail
        self.error = error
        self.discards = discards or {}


class FakeRunner(rb.CommandRunner):
    def __init__(self, plans: dict[str, Plan], labels_by_config: dict[str, str]):
        super().__init__()
        self.plans = plans
        self.labels = labels_by_config
        self.calls: list[tuple[str, str | None, list[str]]] = []
        self.on_harvest = None

    def run(self, cmd, log_path, timeout_s):
        cmd = [str(part) for part in cmd]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write("$ " + " ".join(cmd) + "\n")
        if cmd[0] == "docker":
            self.calls.append(("docker", None, cmd))
            return rb.StepResult(0)
        if cmd[1].endswith("raid_harvest.py"):
            return self._harvest(cmd)
        if cmd[1] == "run":
            return self._margin(cmd)
        if cmd[1].endswith("raid_dossier.py"):
            return self._dossier(cmd)
        raise AssertionError(f"unexpected command {cmd}")

    def _harvest(self, cmd):
        repo = value_after(cmd, "--repo")
        self.calls.append(("harvest", repo, cmd))
        if self.on_harvest:
            self.on_harvest(repo)
        plan = self.plans[repo]
        if plan.harvest == "crash":
            return rb.StepResult(1)
        out = Path(value_after(cmd, "--out"))
        out.mkdir(parents=True)
        kept = [harvest_case(repo, index) for index in range(plan.kept)]
        report = {
            "repo": repo, "docker_verified": True, "kept": kept, "discarded": [],
            "candidates_inspected": plan.kept + sum(plan.discards.values()),
            "discard_counts": plan.discards, "error": plan.error,
        }
        (out / "harvest_report.json").write_text(json.dumps(report), encoding="utf-8")
        if kept:
            (out / "suite.toml").write_text('kind = "test_suite"\n', encoding="utf-8")
        if plan.harvest == "timeout":
            return rb.StepResult(None, timed_out=True)
        return rb.StepResult(0 if kept else 1)

    def _margin(self, cmd):
        assert "--sealed" in cmd and "--non-interactive" in cmd, cmd
        label = self.labels[value_after(cmd, "--agent-config")]
        report = json.loads((Path(value_after(cmd, "--suite")) / "harvest_report.json").read_text(encoding="utf-8"))
        repo = report["repo"]
        self.calls.append(("margin", repo, cmd))
        pattern = self.plans[repo].runs.get(label, "P" * len(report["kept"]))
        if pattern == "raise":
            raise RuntimeError("margin exploded")
        if pattern == "fail":
            return rb.StepResult(1)
        output = Path(value_after(cmd, "--output"))
        specs = [run_spec(case["case"], mark, label) for case, mark in zip(report["kept"], pattern)]
        fx.write_run(output.parent, output.name, AGENT_INPUTS[label], specs)
        return rb.StepResult(0)

    def _dossier(self, cmd):
        repo = value_after(cmd, "--repo")
        self.calls.append(("dossier", repo, cmd))
        if self.plans[repo].dossier == "fail":
            return rb.StepResult(1)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return rb.StepResult(rd.main(cmd[2:]))


class BatchTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.margin_bin = self.root / "bin" / "margin-sealed"
        self.margin_bin.parent.mkdir()
        self.margin_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.margin_bin.chmod(0o755)
        self.configs = {CLAUDE: self.root / "configs" / "claude", CODEX: self.root / "configs" / "codex"}
        for path in self.configs.values():
            path.mkdir(parents=True)
        self.eval_config = self.root / "eval.toml"
        self.eval_config.write_text("", encoding="utf-8")
        self.out = self.root / "out"

    def settings(self, **overrides) -> rb.Settings:
        values = dict(
            targets=self.root / "targets.txt",
            margin_bin=self.margin_bin,
            agents=[rb.Agent(CLAUDE, self.configs[CLAUDE]), rb.Agent(CODEX, self.configs[CODEX])],
            eval_config=self.eval_config,
            out_root=self.out,
        )
        values.update(overrides)
        return rb.Settings(**values)

    def run_batch(self, plans, free_gb=lambda path: 500.0, configure=None, **overrides):
        runner = FakeRunner(plans, {str(path): label for label, path in self.configs.items()})
        if configure:
            configure(runner)
        batch = rb.Batch(self.settings(**overrides), runner=runner, free_gb=free_gb)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = batch.run(list(plans))
        summary = json.loads((self.out / rb.SUMMARY_JSON).read_text(encoding="utf-8"))
        rows = {row["repo"]: row for row in summary["repos"]}
        return code, summary, rows, runner


class BatchFlowTest(BatchTestCase):
    def test_writes_dossiers_and_summary_then_cleans_up(self):
        plans = {"acme/widgets": Plan(runs={CLAUDE: "PPF", CODEX: "PFF"}), "beta/tools": Plan()}
        code, summary, rows, runner = self.run_batch(plans)
        self.assertEqual(code, 0)
        self.assertTrue(summary["finished"])
        self.assertEqual(summary["counts"], {"completed": 2})
        for slug in ("acme__widgets", "beta__tools"):
            self.assertTrue((self.out / slug / "dossier.html").is_file())
            self.assertTrue((self.out / slug / "dossier.md").is_file())
            self.assertTrue((self.out / slug / "logs" / "harvest.log").is_file())
            self.assertEqual(json.loads((self.out / slug / "summary.json").read_text())["status"], rb.COMPLETED)
            self.assertFalse((self.out / rb.WORK_DIR / slug).exists())
        acme = rows["acme/widgets"]
        self.assertEqual(acme["prs"], 3)
        claude, codex = acme["agents"][CLAUDE], acme["agents"][CODEX]
        self.assertEqual((claude["passed"], claude["valid"], codex["passed"], codex["valid"]), (2, 3, 1, 3))
        # Opus 5.5: 300K in at $4 + 30K out at $20 = $1.80 over 2 solved PRs.
        self.assertAlmostEqual(claude["cost_per_solved_usd"], 0.90)
        # GPT-6.1 Sol: 300K in at $2 + 30K out at $10 = $0.90 over 1 solved PR.
        self.assertAlmostEqual(codex["cost_per_solved_usd"], 0.90)
        self.assertEqual(acme["blocked_egress"], 3 + 6)
        self.assertTrue(acme["sealed"])
        harvest = next(cmd for kind, repo, cmd in runner.calls if kind == "harvest")
        self.assertEqual((value_after(harvest, "--limit"), value_after(harvest, "--max-candidates")), ("6", "25"))
        margin = next(cmd for kind, repo, cmd in runner.calls if kind == "margin")
        self.assertEqual(value_after(margin, "--eval"), str(self.eval_config))
        self.assertEqual(value_after(margin, "--run-timeout"), "240m")

    def test_split_prs_are_flagged_in_both_summaries(self):
        plans = {"acme/widgets": Plan(runs={CLAUDE: "PPF", CODEX: "PFF"}), "beta/tools": Plan()}
        _, _, rows, _ = self.run_batch(plans)
        acme = rows["acme/widgets"]
        self.assertTrue(acme["has_split_pr"])
        self.assertEqual(
            [(split["pr"], split["passed"], split["failed"]) for split in acme["split_prs"]],
            [(102, [CLAUDE], [CODEX])],
        )
        self.assertFalse(rows["beta/tools"]["has_split_pr"])
        md = (self.out / rb.SUMMARY_MD).read_text(encoding="utf-8")
        self.assertIn("- **acme/widgets** PR #102 (Fix widget edge case 102): Claude Code passed, Codex failed", md)
        acme_line = next(line for line in md.splitlines() if line.startswith("| 1 |"))
        self.assertIn("[acme/widgets](acme__widgets/dossier.html)", acme_line)
        self.assertIn("| 2/3 (66.7%) | $0.90 | 1/3 (33.3%) | $0.90 | 9 | yes: #102 |", acme_line)
        beta_line = next(line for line in md.splitlines() if line.startswith("| 2 |"))
        self.assertTrue(beta_line.endswith("| no |"))

    def test_repo_below_min_prs_is_skipped_without_agent_runs(self):
        plans = {"thin/repo": Plan(kept=2, discards={"no_test_changes": 9, "too_large": 4}), "beta/tools": Plan()}
        _, _, rows, runner = self.run_batch(plans)
        thin = rows["thin/repo"]
        self.assertEqual(thin["status"], rb.HARVEST_SKIPPED)
        self.assertIn("2 case(s) passed the harvest gates, fewer than --min-prs 3", thin["reason"])
        self.assertIn("no_test_changes 9", thin["reason"])
        self.assertFalse([call for call in runner.calls if call[0] == "margin" and call[1] == "thin/repo"])
        self.assertFalse((self.out / "thin__repo" / "dossier.html").exists())
        self.assertEqual(rows["beta/tools"]["status"], rb.COMPLETED)
        md = (self.out / rb.SUMMARY_MD).read_text(encoding="utf-8")
        self.assertIn("- **thin/repo** (harvest_skipped): 2 case(s) passed", md)

    def test_one_repo_failing_never_stops_the_batch(self):
        plans = {
            "crash/harvest": Plan(harvest="crash"),
            "slow/harvest": Plan(kept=1, harvest="timeout"),
            "limited/harvest": Plan(kept=0, error="GitHub API rate limit reached"),
            "boom/margin": Plan(runs={CLAUDE: "raise"}),
            "ok/repo": Plan(),
        }
        code, summary, rows, _ = self.run_batch(plans, max_consecutive_failures=0)
        self.assertEqual(code, 0)
        self.assertTrue(summary["finished"])
        self.assertEqual(rows["crash/harvest"]["status"], rb.HARVEST_FAILED)
        self.assertIn("without writing harvest_report.json", rows["crash/harvest"]["reason"])
        self.assertEqual(rows["slow/harvest"]["status"], rb.HARVEST_FAILED)
        self.assertIn("timed out", rows["slow/harvest"]["reason"])
        self.assertEqual(rows["limited/harvest"]["status"], rb.HARVEST_FAILED)
        self.assertIn("rate limit", rows["limited/harvest"]["reason"])
        self.assertEqual(rows["boom/margin"]["status"], rb.ERROR)
        self.assertIn("margin exploded", rows["boom/margin"]["reason"])
        self.assertIn("RuntimeError", (self.out / "boom__margin" / "logs" / "batch_error.log").read_text())
        self.assertEqual(rows["ok/repo"]["status"], rb.COMPLETED)
        self.assertEqual(list((self.out / rb.WORK_DIR).iterdir()), [])

    def test_partial_run_failed_and_dossier_failed(self):
        plans = {
            "half/repo": Plan(runs={CODEX: "fail"}),
            "none/repo": Plan(runs={CLAUDE: "fail", CODEX: "fail"}),
            "nodossier/repo": Plan(dossier="fail"),
        }
        _, _, rows, _ = self.run_batch(plans, max_consecutive_failures=0)
        half = rows["half/repo"]
        self.assertEqual(half["status"], rb.PARTIAL)
        self.assertEqual(half["reason"], "no results from Codex")
        self.assertFalse(half["agents"][CODEX]["run"]["results"])
        self.assertEqual(half["agents"][CLAUDE]["passed"], 3)
        self.assertTrue((self.out / "half__repo" / "dossier.html").is_file())
        self.assertEqual(rows["none/repo"]["status"], rb.RUN_FAILED)
        self.assertFalse((self.out / "none__repo" / "dossier.html").exists())
        self.assertEqual(rows["nodossier/repo"]["status"], rb.DOSSIER_FAILED)
        md = (self.out / rb.SUMMARY_MD).read_text(encoding="utf-8")
        self.assertIn("| no results | — |", md)

    def test_resume_skips_completed_dossiers_and_retries_the_rest(self):
        plans = {"acme/widgets": Plan(), "half/repo": Plan(runs={CODEX: "fail"}), "thin/repo": Plan(kept=1)}
        self.run_batch(plans, max_consecutive_failures=0)
        plans["half/repo"] = Plan()
        plans["thin/repo"] = Plan()
        _, summary, rows, runner = self.run_batch(plans, resume=True)
        self.assertEqual([repo for kind, repo, _ in runner.calls if kind == "harvest"], ["half/repo", "thin/repo"])
        self.assertTrue(rows["acme/widgets"]["from_previous_run"])
        self.assertEqual(rows["acme/widgets"]["status"], rb.COMPLETED)
        self.assertEqual(rows["acme/widgets"]["agents"][CLAUDE]["passed"], 3)
        self.assertEqual(rows["half/repo"]["status"], rb.COMPLETED)
        self.assertEqual(rows["thin/repo"]["status"], rb.COMPLETED)
        self.assertEqual(summary["counts"], {"completed": 3})
        _, _, _, runner = self.run_batch(plans)
        self.assertEqual(len([call for call in runner.calls if call[0] == "harvest"]), 3)

    def test_keep_runs_leaves_suite_and_raw_runs(self):
        _, _, rows, _ = self.run_batch({"acme/widgets": Plan()}, keep_runs=True)
        work = self.out / rb.WORK_DIR / "acme__widgets"
        self.assertTrue((work / "suite" / "harvest_report.json").is_file())
        self.assertTrue((work / "runs" / "claude-code" / "results.json").is_file())
        self.assertTrue((work / "runs" / "codex" / "results.json").is_file())
        self.assertEqual(rows["acme/widgets"]["work_dir"], str(work))

    def test_summary_is_rewritten_after_every_repo(self):
        seen = {}

        def snapshot(repo):
            if repo == "beta/tools":
                data = json.loads((self.out / rb.SUMMARY_JSON).read_text(encoding="utf-8"))
                seen.update({row["repo"]: row["status"] for row in data["repos"]})
                seen["md"] = (self.out / rb.SUMMARY_MD).read_text(encoding="utf-8")

        plans = {"acme/widgets": Plan(), "beta/tools": Plan()}
        self.run_batch(plans, configure=lambda runner: setattr(runner, "on_harvest", snapshot))
        self.assertEqual(seen["acme/widgets"], rb.COMPLETED)
        self.assertEqual(seen["beta/tools"], rb.RUNNING)
        self.assertIn("[acme/widgets](acme__widgets/dossier.html)", seen["md"])

    def test_prune_images_only_when_asked(self):
        _, _, _, runner = self.run_batch({"acme/widgets": Plan(), "beta/tools": Plan()}, prune_images=True)
        margin = [cmd for kind, _, cmd in runner.calls if kind == "margin"]
        self.assertNotIn("--prune-built-image", margin[0])
        self.assertEqual(value_after(margin[1], "--prune-built-image"), "1")
        docker = [cmd[1:3] for kind, _, cmd in runner.calls if kind == "docker"]
        self.assertEqual(docker, [["image", "prune"], ["builder", "prune"]] * 2)
        _, _, _, runner = self.run_batch({"acme/widgets": Plan()})
        self.assertFalse([call for call in runner.calls if call[0] == "docker"])
        self.assertFalse(any("--prune-built-image" in cmd for kind, _, cmd in runner.calls if kind == "margin"))

    def test_low_disk_stops_before_the_next_repo(self):
        code, summary, rows, runner = self.run_batch({"acme/widgets": Plan()}, free_gb=lambda path: 4.2)
        self.assertEqual(code, 0)
        self.assertFalse(summary["finished"])
        self.assertIn("4.2 GB free", summary["stopped_reason"])
        self.assertEqual(rows["acme/widgets"]["status"], rb.PENDING)
        self.assertEqual(runner.calls, [])

    def test_stops_after_consecutive_failures(self):
        plans = {f"bad/repo{index}": Plan(runs={CLAUDE: "fail", CODEX: "fail"}) for index in range(3)}
        plans["good/repo"] = Plan()
        _, summary, rows, _ = self.run_batch(plans)
        self.assertIn("3 repos in a row", summary["stopped_reason"])
        self.assertEqual(rows["good/repo"]["status"], rb.PENDING)
        mixed = {
            "bad/one": Plan(runs={CLAUDE: "fail", CODEX: "fail"}),
            "thin/repo": Plan(kept=1),
            "bad/two": Plan(runs={CLAUDE: "fail", CODEX: "fail"}),
            "bad/three": Plan(runs={CLAUDE: "fail", CODEX: "fail"}),
            "good/repo": Plan(),
        }
        _, summary, rows, _ = self.run_batch(mixed)
        self.assertTrue(summary["finished"])
        self.assertEqual(rows["good/repo"]["status"], rb.COMPLETED)


class TargetsTest(unittest.TestCase):
    def test_reads_targets_json_and_ignores_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "targets.json"
            path.write_text(json.dumps({
                "targets": [{"repo": "clerk/javascript", "tier": 2}, {"repo": "descope/node-sdk", "tier": 1}],
                "skipped": [{"repo": "unkeyed/unkey", "reason": "not_found"}],
            }), encoding="utf-8")
            self.assertEqual(rb.load_targets(path), ["clerk/javascript", "descope/node-sdk"])

    def test_reads_plain_lists(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "targets.txt"
            path.write_text(
                "# tier 1\nhttps://github.com/descope/node-sdk.git\nclerk/javascript  # monorepo\n\n"
                "CLERK/javascript\nnot a repo\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rb.load_targets(path), ["descope/node-sdk", "clerk/javascript"])

    def test_committed_target_list_is_consistent(self):
        path = Path(rb.__file__).with_name("targets_30.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        targets = data["targets"]
        self.assertEqual(rb.load_targets(path), [target["repo"] for target in targets])
        self.assertEqual(len(targets) + len(data["skipped"]), data["counts"]["checked"])
        order = [(target["tier"], -target["merged_prs_90d"]) for target in targets]
        self.assertEqual(order, sorted(order))
        floor = data["criteria"]["min_merged_prs_90d"]
        self.assertTrue(all(target["merged_prs_90d"] >= floor for target in targets))
        self.assertTrue(all(target["lockfile"] in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml") for target in targets))
        self.assertFalse({target["repo"] for target in targets} & {entry["repo"] for entry in data["skipped"]})
        self.assertTrue(all(entry.get("reason") and entry.get("detail") for entry in data["skipped"]))


class CommandRunnerTest(unittest.TestCase):
    def test_runs_a_command_and_logs_its_output(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "logs" / "step.log"
            result = rb.CommandRunner().run([sys.executable, "-c", "print('hello from step')"], log_path, 30)
            self.assertTrue(result.ok)
            self.assertIn("hello from step", log_path.read_text(encoding="utf-8"))

    def test_timeout_stops_the_whole_process_group(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "grandchild-survived"
            child = root / "child.py"
            child.write_text(f"import time\ntime.sleep(1.5)\nopen({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
            parent = root / "parent.py"
            parent.write_text(
                f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            started = time.monotonic()
            result = rb.CommandRunner(kill_grace_seconds=1).run([sys.executable, str(parent)], root / "step.log", 0.5)
            self.assertTrue(result.timed_out)
            self.assertFalse(result.ok)
            self.assertLess(time.monotonic() - started, 10)
            time.sleep(2)
            self.assertFalse(marker.exists())
            self.assertIn("timeout", (root / "step.log").read_text(encoding="utf-8"))

    def test_a_missing_binary_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as temp:
            result = rb.CommandRunner().run([str(Path(temp) / "no-such-binary")], Path(temp) / "step.log", 5)
            self.assertIsNone(result.returncode)
            self.assertTrue(result.describe().startswith("failed to start"))


class CliTest(unittest.TestCase):
    def test_preflight_stops_before_touching_out_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "targets.txt").write_text("acme/widgets\n", encoding="utf-8")
            (root / "agent").mkdir()
            (root / "eval.toml").write_text("", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = rb.main([
                    "--targets", str(root / "targets.txt"), "--margin-bin", str(root / "missing-margin"),
                    "--agent", f"A={root / 'agent'}", "--eval-config", str(root / "eval.toml"),
                    "--out-root", str(root / "out"),
                ])
            self.assertEqual(code, 2)
            self.assertFalse((root / "out").exists())

    def test_rejects_bad_arguments(self):
        base = ["--targets", "t", "--margin-bin", "m", "--out-root", "o"]
        bad = (
            ["--agent", "no-separator"],
            ["--agent", "A=x", "--agent", "A=y"],
            ["--agent", "A=x", "--min-prs", "7"],
            ["--agent", "A=x", "--max-consecutive-failures", "-1"],
        )
        for extra in bad:
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    rb.parse_args(base + extra)
                self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
