#!/usr/bin/env python3
r"""Run sealed Repo Raids over a list of target repos, unattended.

For each repo, in order:
  1. raid_harvest.py builds a suite of recently merged PRs in a work directory.
  2. `<margin-bin> run --sealed --non-interactive` runs that suite once per --agent.
  3. raid_dossier.py writes dossier.md and dossier.html into <out-root>/<owner>__<repo>/.
  4. <out-root>/batch_summary.json and batch_summary.md are rewritten.
  5. The work directory (suite and raw runs) is deleted, unless --keep-runs is set.

A repo that fails at any step gets a status and a reason, and the batch moves on to the next
repo. Each step runs as a subprocess in its own process group with a timeout; its output goes to
<out-root>/<slug>/logs/. --resume skips repos whose dossier is already complete, so a batch
stopped by a crash, a reboot, SIGTERM or Ctrl-C restarts with the same command. The batch stops
on its own when free disk runs low (--min-free-gb) or when several repos in a row fail
(--max-consecutive-failures), since that usually means expired agent auth or a broken worker.

Usage:
  python3 tools/raid/raid_batch.py --targets tools/raid/targets_30.json \
      --margin-bin /opt/margin/margin-sealed \
      --agent "Claude Code Opus 5.5=configs/example-agent-configs/claude-code-opus-5.5-high" \
      --agent "Codex GPT-6.1 Sol=configs/example-agent-configs/codex-gpt-6.1-sol-high" \
      --out-root ~/raids --resume --prune-images

Repo statuses: completed, partial (some agent produced no results), harvest_skipped (fewer than
--min-prs cases passed the harvest gates), harvest_failed, run_failed (no agent produced results),
dossier_failed, error (an unexpected exception), interrupted, and pending (not reached yet).

Python 3.10+ standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import raid_dossier as rd  # noqa: E402

HARVEST_SCRIPT = HERE / "raid_harvest.py"
DOSSIER_SCRIPT = HERE / "raid_dossier.py"
DEFAULT_EVAL_CONFIG = HERE.parents[1] / "configs" / "example-eval-configs" / "default.toml"

SUMMARY_JSON = "batch_summary.json"
SUMMARY_MD = "batch_summary.md"
REPO_SUMMARY = "summary.json"
WORK_DIR = ".work"
DOSSIER_TIMEOUT_MINUTES = 15
PRUNE_TIMEOUT_MINUTES = 30
RUN_TIMEOUT_SLACK_MINUTES = 15

PENDING, RUNNING = "pending", "running"
COMPLETED, PARTIAL = "completed", "partial"
HARVEST_SKIPPED, HARVEST_FAILED = "harvest_skipped", "harvest_failed"
RUN_FAILED, DOSSIER_FAILED = "run_failed", "dossier_failed"
ERROR, INTERRUPTED = "error", "interrupted"
STATUS_ORDER = (
    COMPLETED, PARTIAL, HARVEST_SKIPPED, HARVEST_FAILED, RUN_FAILED, DOSSIER_FAILED, ERROR, INTERRUPTED,
    RUNNING, PENDING,
)
DOSSIER_STATUSES = (COMPLETED, PARTIAL)
# Outcomes that point at a problem on the worker (auth, Docker, rate limits) more often than at the repo.
FAILURE_STATUSES = (PARTIAL, HARVEST_FAILED, RUN_FAILED, DOSSIER_FAILED, ERROR)

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[raid_batch {stamp}] {message}", flush=True)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def atomic_write(path: Path, text: str) -> None:
    """Write via a temp file and rename, so a reader never sees a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Targets and agents
# ---------------------------------------------------------------------------


def normalize_repo(value: str) -> str | None:
    text = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", value.strip())
    text = re.sub(r"\.git$", "", text.rstrip("/"))
    return text if _REPO.match(text) else None


def load_targets(path: Path) -> list[str]:
    """owner/repo names from a targets JSON file or a text file with one repo per line."""
    text = path.read_text(encoding="utf-8")
    entries: list[str] = []
    if text.lstrip()[:1] in ("{", "["):
        data = json.loads(text)
        items = data.get("targets", []) if isinstance(data, dict) else data
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str):
                entries.append(item)
            elif isinstance(item, dict) and isinstance(item.get("repo"), str):
                entries.append(item["repo"])
    else:
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                entries.append(line)
    repos: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        repo = normalize_repo(entry)
        if repo is None:
            log(f"ignoring target {entry!r}: expected owner/repo")
            continue
        if repo.lower() not in seen:
            seen.add(repo.lower())
            repos.append(repo)
    return repos


def repo_slug(repo: str) -> str:
    owner, name = repo.split("/", 1)
    return re.sub(r"[^a-z0-9._-]+", "-", f"{owner}__{name}".lower())


@dataclasses.dataclass(frozen=True)
class Agent:
    label: str
    config_dir: Path

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.label.lower()).strip("-") or "agent"


def parse_agent(value: str) -> Agent:
    label, sep, path = value.partition("=")
    label, path = label.strip(), path.strip()
    if not sep or not label or not path:
        raise argparse.ArgumentTypeError(f'expected "<label>=<agent config dir>", got {value!r}')
    return Agent(label, Path(path).expanduser())


# ---------------------------------------------------------------------------
# Running steps
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StepResult:
    returncode: int | None
    timed_out: bool = False
    seconds: float = 0.0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def describe(self) -> str:
        if self.timed_out:
            return "timed out"
        if self.error:
            return f"failed to start ({self.error})"
        return f"with code {self.returncode}"


class CommandRunner:
    """Runs one step as a subprocess in its own process group, appending its output to a log file.

    On timeout or interrupt the whole group gets SIGTERM, then SIGKILL after a grace period, so
    child processes such as docker builds don't outlive the step.
    """

    def __init__(self, kill_grace_seconds: float = 60.0):
        self.kill_grace_seconds = kill_grace_seconds

    def run(self, cmd: list, log_path: Path, timeout_s: float | None) -> StepResult:
        args = [str(part) for part in cmd]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write(f"\n[{now_iso()}] $ {shlex.join(args)}\n")
            log_file.flush()
            try:
                proc = subprocess.Popen(
                    args, stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                log_file.write(f"[raid_batch] could not start: {exc}\n")
                return StepResult(None, error=str(exc))
            try:
                code = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self._stop(proc)
                log_file.write(f"\n[raid_batch] stopped after the {timeout_s / 60:.0f}-minute timeout\n")
                return StepResult(None, timed_out=True, seconds=time.monotonic() - started)
            except BaseException:
                self._stop(proc)
                raise
            log_file.write(f"[raid_batch] exit {code} after {time.monotonic() - started:.0f}s\n")
        return StepResult(code, seconds=time.monotonic() - started)

    def _stop(self, proc: subprocess.Popen) -> None:
        for sig, grace in ((signal.SIGTERM, self.kill_grace_seconds), (signal.SIGKILL, 10.0)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue


# ---------------------------------------------------------------------------
# Metrics for the summary
# ---------------------------------------------------------------------------


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def summarize_raid(repo: str, suite_dir: Path, runs: dict[str, Path], pricing_json: Path | None) -> dict:
    """Per-agent metrics, blocked egress and split PRs, computed the same way raid_dossier.py does."""
    suite = rd.load_suite(suite_dir)
    loaded = [rd.load_run(label, path) for label, path in runs.items()]
    dossier = rd.build_dossier(repo, suite, loaded, rd.load_pricing(pricing_json))
    agents: dict[str, dict] = {}
    blocked_total, any_audit = 0, False
    for run in dossier.runs:
        metrics = dossier.metrics[run.label]
        egress = run.egress
        if run.any_audit:
            any_audit = True
            blocked_total += egress.blocked
        agents[run.label] = {
            "model": run.model,
            "passed": metrics.passed,
            "valid": metrics.valid,
            "total": metrics.total,
            "infra": metrics.infra,
            "pass_rate": _round(metrics.passed / metrics.valid) if metrics.valid else None,
            "cost_usd": _round(metrics.cost),
            "cost_per_solved_usd": _round(metrics.cost_per_solved),
            "median_agent_seconds": _round(metrics.agent_median, 1),
            "blocked_egress": egress.blocked if run.any_audit else None,
            "blocked_hosts": dict(egress.blocked_hosts.most_common(10)) if run.any_audit else {},
        }
    splits = []
    for case in suite.cases:
        cells = {run.label: rd.case_cell(run, case.case_id) for run in dossier.runs}
        passed = [label for label, cell in cells.items() if cell.state == rd.PASS]
        failed = [label for label, cell in cells.items() if cell.state == rd.FAIL]
        if passed and failed:
            splits.append({
                "pr": case.pr, "case": case.case_id, "title": case.title, "url": case.url,
                "passed": passed, "failed": failed,
            })
    return {
        "agent_metrics": agents,
        "blocked_egress": blocked_total if any_audit else None,
        "sealed": dossier.all_sealed,
        "has_split_pr": bool(splits),
        "split_prs": splits,
    }


# ---------------------------------------------------------------------------
# The batch
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Settings:
    targets: Path
    margin_bin: Path
    agents: list[Agent]
    eval_config: Path
    out_root: Path
    prs_per_repo: int = 6
    min_prs: int = 3
    max_candidates: int = 25
    resume: bool = False
    keep_runs: bool = False
    prune_images: bool = False
    harvest_timeout_minutes: float = 240.0
    run_timeout_minutes: float = 240.0
    min_free_gb: float = 15.0
    max_consecutive_failures: int = 3
    pricing_json: Path | None = None
    python: str = sys.executable


def free_disk_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9


class Batch:
    def __init__(
        self,
        settings: Settings,
        runner: CommandRunner | None = None,
        free_gb: Callable[[Path], float] = free_disk_gb,
    ):
        self.s = settings
        self.runner = runner or CommandRunner()
        self.free_gb = free_gb
        self.rows: list[dict] = []
        self.started_at = now_iso()
        self.finished = False
        self.stopped_reason: str | None = None

    # -- summary files ----------------------------------------------------

    def summary_data(self) -> dict:
        counts: dict[str, int] = {}
        for row in self.rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        s = self.s
        return {
            "tool": "tools/raid/raid_batch.py",
            "started_at": self.started_at,
            "updated_at": now_iso(),
            "finished": self.finished,
            "stopped_reason": self.stopped_reason,
            "parameters": {
                "targets": str(s.targets),
                "margin_bin": str(s.margin_bin),
                "agents": [{"label": a.label, "config": str(a.config_dir)} for a in s.agents],
                "eval_config": str(s.eval_config),
                "prs_per_repo": s.prs_per_repo,
                "min_prs": s.min_prs,
                "max_candidates": s.max_candidates,
                "resume": s.resume,
                "keep_runs": s.keep_runs,
                "prune_images": s.prune_images,
                "min_free_gb": s.min_free_gb,
                "max_consecutive_failures": s.max_consecutive_failures,
            },
            "counts": {status: counts[status] for status in STATUS_ORDER if status in counts},
            "repos": self.rows,
        }

    def write_summary(self) -> None:
        data = self.summary_data()
        atomic_write(self.s.out_root / SUMMARY_JSON, json.dumps(data, indent=2) + "\n")
        atomic_write(self.s.out_root / SUMMARY_MD, render_summary_md(data))

    # -- resume -----------------------------------------------------------

    def completed_record(self, slug: str) -> dict | None:
        """The saved row for a repo whose dossier is complete, or None if it should run again."""
        repo_out = self.s.out_root / slug
        html = repo_out / "dossier.html"
        if not html.is_file() or html.stat().st_size == 0:
            return None
        record = read_json(repo_out / REPO_SUMMARY)
        if record is None:
            return {
                "status": COMPLETED,
                "reason": "dossier from an earlier batch with no saved summary",
                "dossier_html": f"{slug}/dossier.html",
            }
        return record if record.get("status") == COMPLETED else None

    def initial_row(self, repo: str) -> dict:
        slug = repo_slug(repo)
        if self.s.resume:
            record = self.completed_record(slug)
            if record is not None:
                return {**record, "repo": repo, "slug": slug, "from_previous_run": True}
        return {"repo": repo, "slug": slug, "status": PENDING}

    # -- main loop --------------------------------------------------------

    def run(self, repos: list[str]) -> int:
        self.s.out_root.mkdir(parents=True, exist_ok=True)
        self.rows = [self.initial_row(repo) for repo in repos]
        self.write_summary()
        failures_in_a_row = 0
        try:
            for index, repo in enumerate(repos):
                row = self.rows[index]
                if row.get("from_previous_run"):
                    log(f"{repo}: dossier already complete; skipped (--resume)")
                    continue
                free = self.free_gb(self.s.out_root)
                if free < self.s.min_free_gb:
                    self.stopped_reason = (
                        f"stopped before {repo}: {free:.1f} GB free, under --min-free-gb {self.s.min_free_gb:g}"
                    )
                    log(self.stopped_reason)
                    break
                log(f"{repo}: starting ({index + 1} of {len(repos)})")
                self.rows[index] = {**row, "status": RUNNING, "started_at": now_iso()}
                self.write_summary()
                self.rows[index] = self.process_repo(repo)
                done = self.rows[index]
                log(f"{repo}: {done['status']}" + (f" ({done['reason']})" if done.get("reason") else ""))
                failures_in_a_row = failures_in_a_row + 1 if done["status"] in FAILURE_STATUSES else 0
                limit = self.s.max_consecutive_failures
                if limit and failures_in_a_row >= limit and index + 1 < len(repos):
                    self.stopped_reason = (
                        f"stopped after {failures_in_a_row} repos in a row ended partial or failed "
                        "(check agent auth, Docker and the GitHub token, then rerun with --resume)"
                    )
                    log(self.stopped_reason)
                    self.write_summary()
                    break
                self.write_summary()
            else:
                self.finished = True
        except KeyboardInterrupt:
            self.stopped_reason = "interrupted"
            for row in self.rows:
                if row["status"] == RUNNING:
                    row.update(status=INTERRUPTED, reason="the batch stopped while this repo was running",
                               finished_at=now_iso())
            self.write_summary()
            log("interrupted; batch summary saved")
            return 130
        self.write_summary()
        return 0

    def process_repo(self, repo: str) -> dict:
        """Harvest, run and write the dossier for one repo. Never raises except on interrupt."""
        slug = repo_slug(repo)
        repo_out = self.s.out_root / slug
        work = self.s.out_root / WORK_DIR / slug
        logs = repo_out / "logs"
        row: dict = {
            "repo": repo, "slug": slug, "status": RUNNING, "reason": None, "started_at": now_iso(),
            "prs": None, "agents": {}, "logs": f"{slug}/logs",
        }
        started = time.monotonic()
        interrupted = False
        try:
            shutil.rmtree(work, ignore_errors=True)  # left over from a crashed batch
            shutil.rmtree(logs, ignore_errors=True)
            work.mkdir(parents=True)
            logs.mkdir(parents=True)
            status, reason = self._raid(repo, slug, work, logs, repo_out, row)
            row.update(status=status, reason=reason)
        except KeyboardInterrupt:
            interrupted = True
            raise
        except (Exception, SystemExit) as exc:
            row.update(status=ERROR, reason=f"{type(exc).__name__}: {exc}")
            try:
                logs.mkdir(parents=True, exist_ok=True)
                (logs / "batch_error.log").write_text(traceback.format_exc(), encoding="utf-8")
            except OSError:
                pass
        finally:
            if self.s.keep_runs:
                row["work_dir"] = str(work)
            else:
                shutil.rmtree(work, ignore_errors=True)
            if self.s.prune_images and not interrupted:
                self._prune_images(logs)
            row["finished_at"] = now_iso()
            row["seconds"] = round(time.monotonic() - started)
        self._save_repo_record(repo_out, row)
        return row

    def _raid(self, repo: str, slug: str, work: Path, logs: Path, repo_out: Path, row: dict) -> tuple[str, str | None]:
        s = self.s
        suite = work / "suite"

        harvest = self.runner.run(
            [s.python, HARVEST_SCRIPT, "--repo", repo, "--out", suite, "--limit", s.prs_per_repo,
             "--max-candidates", s.max_candidates],
            logs / "harvest.log",
            s.harvest_timeout_minutes * 60,
        )
        report = read_json(suite / "harvest_report.json")
        kept = len(report.get("kept") or []) if report else 0
        row["prs"] = kept
        row["harvest"] = {
            "exit_code": harvest.returncode,
            "timed_out": harvest.timed_out,
            "inspected": report.get("candidates_inspected") if report else None,
            "kept": kept,
            "discard_counts": report.get("discard_counts") if report else None,
            "error": report.get("error") if report else None,
        }
        if kept < s.min_prs:
            if harvest.timed_out:
                return HARVEST_FAILED, f"harvest timed out after {s.harvest_timeout_minutes:g} min with {kept} case(s) kept"
            if report is None:
                return HARVEST_FAILED, f"harvest exited {harvest.describe()} without writing harvest_report.json"
            if report.get("error"):
                return HARVEST_FAILED, f"harvest stopped: {report['error']}"
            reason = f"{kept} case(s) passed the harvest gates, fewer than --min-prs {s.min_prs}"
            discards = report.get("discard_counts") or {}
            if discards:
                top = sorted(discards.items(), key=lambda item: -item[1])[:3]
                reason += " (discarded: " + ", ".join(f"{name} {count}" for name, count in top) + ")"
            return HARVEST_SKIPPED, reason
        if not (suite / "suite.toml").is_file():
            return HARVEST_FAILED, "harvest kept cases but wrote no suite.toml"

        runs: dict[str, Path] = {}
        for position, agent in enumerate(s.agents):
            run_dir = work / "runs" / agent.slug
            run_dir.parent.mkdir(parents=True, exist_ok=True)
            cmd = [
                s.margin_bin, "run", "--suite", suite, "--agent-config", agent.config_dir,
                "--eval", s.eval_config, "--output", run_dir, "--non-interactive", "--sealed",
                "--run-timeout", f"{int(s.run_timeout_minutes)}m",
            ]
            if s.prune_images and position == len(s.agents) - 1:
                # The last agent removes each case image once it is done with it; earlier agents
                # leave theirs so the later ones reuse the build.
                cmd += ["--prune-built-image", "1"]
            result = self.runner.run(
                cmd, logs / f"run-{agent.slug}.log", (s.run_timeout_minutes + RUN_TIMEOUT_SLACK_MINUTES) * 60
            )
            produced = (run_dir / "results.json").is_file()
            row["agents"][agent.label] = {
                "run": {"exit_code": result.returncode, "timed_out": result.timed_out, "results": produced}
            }
            if produced:
                runs[agent.label] = run_dir
            else:
                log(f"{repo}: {agent.label} wrote no results.json (margin exited {result.describe()})")
        if not runs:
            return RUN_FAILED, "no agent run wrote results.json"

        dossier_dir = work / "dossier"
        cmd = [s.python, DOSSIER_SCRIPT, "--repo", repo, "--suite", suite]
        for label, run_dir in runs.items():
            cmd += ["--run", f"{label}={run_dir}"]
        cmd += ["--out", dossier_dir]
        if s.pricing_json:
            cmd += ["--pricing-json", s.pricing_json]
        result = self.runner.run(cmd, logs / "dossier.log", DOSSIER_TIMEOUT_MINUTES * 60)
        md, html = dossier_dir / "dossier.md", dossier_dir / "dossier.html"
        if not (md.is_file() and html.is_file()):
            return DOSSIER_FAILED, f"raid_dossier.py exited {result.describe()} without writing both dossier files"

        try:
            summary = summarize_raid(repo, suite, runs, s.pricing_json)
        except (Exception, SystemExit) as exc:
            row["metrics_error"] = f"{type(exc).__name__}: {exc}"
        else:
            for label, metrics in summary.pop("agent_metrics").items():
                row["agents"].setdefault(label, {}).update(metrics)
            row.update(summary)

        missing = [agent.label for agent in s.agents if agent.label not in runs]
        status, reason = (PARTIAL, "no results from " + ", ".join(missing)) if missing else (COMPLETED, None)
        row.update(status=status, reason=reason, dossier_md=f"{slug}/dossier.md", dossier_html=f"{slug}/dossier.html")
        repo_out.mkdir(parents=True, exist_ok=True)
        os.replace(md, repo_out / "dossier.md")
        # Record the outcome before dossier.html lands: --resume treats a dossier.html whose saved
        # status is completed as done.
        self._save_repo_record(repo_out, row)
        os.replace(html, repo_out / "dossier.html")
        return status, reason

    def _save_repo_record(self, repo_out: Path, row: dict) -> None:
        try:
            atomic_write(repo_out / REPO_SUMMARY, json.dumps(row, indent=2) + "\n")
        except OSError as exc:
            log(f"could not save {repo_out / REPO_SUMMARY}: {exc}")

    def _prune_images(self, logs: Path) -> None:
        for cmd in (["docker", "image", "prune", "-af"], ["docker", "builder", "prune", "-af"]):
            try:
                self.runner.run(cmd, logs / "prune.log", PRUNE_TIMEOUT_MINUTES * 60)
            except Exception as exc:  # pruning is best effort
                log(f"{shlex.join(cmd)} failed: {exc}")


# ---------------------------------------------------------------------------
# Markdown summary
# ---------------------------------------------------------------------------


def _md(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _pass_cell(agent: dict) -> str:
    if agent.get("valid") is not None:
        text = rd.fmt_rate(agent["passed"], agent["valid"])
        return f"{text} +{agent['infra']} infra" if agent.get("infra") else text
    if agent.get("run") and not agent["run"].get("results"):
        return "no results"
    return "—"


def _cost_cell(agent: dict) -> str:
    return rd.fmt_usd(agent.get("cost_per_solved_usd")) if "cost_per_solved_usd" in agent else "—"


def render_summary_md(data: dict) -> str:
    agents = [agent["label"] for agent in data["parameters"]["agents"]]
    rows = data["repos"]
    if data["finished"]:
        state = "finished"
    elif data.get("stopped_reason"):
        state = f"stopped ({data['stopped_reason']})"
    else:
        state = "in progress"
    out = ["# Repo Raid batch summary", ""]
    out.append(f"Updated {data['updated_at']} · {len(rows)} repos · {', '.join(agents)} · {state}")
    out.append("")
    out.append(" · ".join(f"{status.replace('_', ' ')}: {count}" for status, count in data["counts"].items()))
    out.append("")

    out += ["## Split-PR hooks", "", "PRs one agent solved and another failed.", ""]
    hooks = [(row, split) for row in rows if row.get("has_split_pr") for split in row.get("split_prs") or []]
    for row, split in hooks:
        title = f" ({_md(rd.short_title(split['title']))})" if split.get("title") else ""
        link = f" · [dossier]({row['dossier_html']})" if row.get("dossier_html") else ""
        out.append(
            f"- **{row['repo']}** PR #{split['pr']}{title}: {', '.join(split['passed'])} passed, "
            f"{', '.join(split['failed'])} failed{link}"
        )
    if not hooks:
        out.append("None yet.")
    out.append("")

    out += ["## Repos", ""]
    header = ["#", "Repo", "Status", "PRs"]
    for label in agents:
        header += [f"{label} pass rate", f"{label} cost per solved PR"]
    header += ["Blocked egress", "Split PR"]
    out.append("| " + " | ".join(_md(cell) for cell in header) + " |")
    out.append("|" + "|".join(["---:", "---", "---", "---:"] + ["---", "---:"] * len(agents) + ["---:", "---"]) + "|")
    for number, row in enumerate(rows, 1):
        repo_cell = f"[{row['repo']}]({row['dossier_html']})" if row.get("dossier_html") else row["repo"]
        cells = [str(number), repo_cell, row["status"], "—" if row.get("prs") is None else str(row["prs"])]
        for label in agents:
            agent = (row.get("agents") or {}).get(label) or {}
            cells += [_pass_cell(agent), _cost_cell(agent)]
        blocked = row.get("blocked_egress")
        cells.append("—" if blocked is None else str(blocked))
        if row.get("has_split_pr"):
            cells.append("yes: " + ", ".join(f"#{split['pr']}" for split in row.get("split_prs") or []))
        else:
            cells.append("no" if row["status"] in DOSSIER_STATUSES else "—")
        out.append("| " + " | ".join(_md(cell) for cell in cells) + " |")
    out.append("")

    notes = [row for row in rows if row["status"] not in (COMPLETED, PENDING) and row.get("reason")]
    if notes:
        out += ["## Not completed", ""]
        out += [f"- **{row['repo']}** ({row['status']}): {_md(row['reason'])}" for row in notes]
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run sealed Repo Raids over a list of target repos and keep a running batch summary."
    )
    parser.add_argument("--targets", required=True,
                        help="targets JSON (a 'targets' list of {\"repo\": ...}) or a text file with one owner/repo per line")
    parser.add_argument("--margin-bin", required=True, help="path to the margin binary built with --sealed support")
    parser.add_argument("--agent", action="append", required=True, type=parse_agent,
                        help='"<label>=<agent config dir>"; repeat once per agent')
    parser.add_argument("--eval-config", default=str(DEFAULT_EVAL_CONFIG),
                        help="eval config for margin run --eval (default: configs/example-eval-configs/default.toml)")
    parser.add_argument("--out-root", required=True, help="directory for per-repo dossiers and the batch summary")
    parser.add_argument("--prs-per-repo", type=int, default=6, help="cases to harvest per repo (default 6)")
    parser.add_argument("--min-prs", type=int, default=3,
                        help="skip a repo's agent runs when the harvest keeps fewer cases (default 3)")
    parser.add_argument("--max-candidates", type=int, default=25,
                        help="merged PRs the harvest inspects per repo at most (default 25)")
    parser.add_argument("--resume", action="store_true", help="skip repos whose dossier.html is already complete")
    parser.add_argument("--keep-runs", action="store_true",
                        help="keep each repo's suite and raw runs under <out-root>/.work instead of deleting them")
    parser.add_argument("--prune-images", action="store_true",
                        help="dedicated workers only: let margin remove case images as it finishes with them, and "
                             "prune all unused Docker images and build cache after each repo")
    parser.add_argument("--harvest-timeout", type=float, default=240.0, metavar="MINUTES",
                        help="stop a repo's harvest after this many minutes (default 240)")
    parser.add_argument("--run-timeout", type=float, default=240.0, metavar="MINUTES",
                        help="margin --run-timeout for each agent run, in minutes (default 240)")
    parser.add_argument("--min-free-gb", type=float, default=15.0,
                        help="stop before the next repo when free disk under --out-root is below this (default 15)")
    parser.add_argument("--max-consecutive-failures", type=int, default=3, metavar="N",
                        help="stop the batch after N repos in a row end partial or failed, which usually means "
                             "expired agent auth or a broken worker (default 3; 0 never stops)")
    parser.add_argument("--pricing-json", help="price overrides passed through to raid_dossier.py")
    args = parser.parse_args(argv)
    if args.max_consecutive_failures < 0:
        parser.error("--max-consecutive-failures can't be negative")
    for name in ("prs_per_repo", "min_prs", "max_candidates"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be at least 1")
    if args.min_prs > args.prs_per_repo:
        parser.error("--min-prs can't be higher than --prs-per-repo")
    if args.harvest_timeout <= 0 or args.run_timeout <= 0:
        parser.error("timeouts must be positive")
    labels = [agent.label for agent in args.agent]
    slugs = [agent.slug for agent in args.agent]
    if len(set(labels)) != len(labels) or len(set(slugs)) != len(slugs):
        parser.error("each --agent needs its own label")
    return args


def settings_from_args(args: argparse.Namespace) -> Settings:
    return Settings(
        targets=Path(args.targets).expanduser(),
        margin_bin=Path(args.margin_bin).expanduser(),
        agents=list(args.agent),
        eval_config=Path(args.eval_config).expanduser(),
        out_root=Path(args.out_root).expanduser().resolve(),
        prs_per_repo=args.prs_per_repo,
        min_prs=args.min_prs,
        max_candidates=args.max_candidates,
        resume=args.resume,
        keep_runs=args.keep_runs,
        prune_images=args.prune_images,
        harvest_timeout_minutes=args.harvest_timeout,
        run_timeout_minutes=args.run_timeout,
        min_free_gb=args.min_free_gb,
        max_consecutive_failures=args.max_consecutive_failures,
        pricing_json=Path(args.pricing_json).expanduser() if args.pricing_json else None,
    )


def preflight(s: Settings) -> tuple[list[str], list[str]]:
    """Problems that stop the batch before it starts, and warnings worth printing."""
    problems, warnings = [], []
    if not s.targets.is_file():
        problems.append(f"--targets {s.targets} not found")
    if not s.margin_bin.is_file() or not os.access(s.margin_bin, os.X_OK):
        problems.append(f"--margin-bin {s.margin_bin} is not an executable file")
    for agent in s.agents:
        if not agent.config_dir.is_dir():
            problems.append(f"--agent {agent.label}: {agent.config_dir} is not a directory")
    if not s.eval_config.is_file():
        problems.append(f"--eval-config {s.eval_config} not found")
    if s.pricing_json and not s.pricing_json.is_file():
        problems.append(f"--pricing-json {s.pricing_json} not found")
    for script in (HARVEST_SCRIPT, DOSSIER_SCRIPT):
        if not script.is_file():
            problems.append(f"{script} is missing")
    if not (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")) and not shutil.which("gh"):
        warnings.append("no GITHUB_TOKEN and no gh CLI: the harvest will call the GitHub API unauthenticated "
                        "(60 requests an hour), which a batch runs through quickly")
    if not shutil.which("docker"):
        warnings.append("docker is not on PATH; raid_harvest.py needs it to verify cases")
    if not s.prune_images:
        warnings.append("--prune-images is off, so case images built by margin stay on disk; the batch stops "
                        f"once free space under --out-root falls below {s.min_free_gb:g} GB")
    return problems, warnings


def _raise_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    settings = settings_from_args(parse_args(argv))
    problems, warnings = preflight(settings)
    for problem in problems:
        log(f"error: {problem}")
    if problems:
        return 2
    for warning in warnings:
        log(f"warning: {warning}")
    repos = load_targets(settings.targets)
    if not repos:
        log(f"error: no owner/repo targets in {settings.targets}")
        return 2
    signal.signal(signal.SIGTERM, _raise_interrupt)
    log(f"{len(repos)} repos, agents: {', '.join(agent.label for agent in settings.agents)}; "
        f"summary at {settings.out_root / SUMMARY_MD}")
    return Batch(settings).run(repos)


if __name__ == "__main__":
    sys.exit(main())
