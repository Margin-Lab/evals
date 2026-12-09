#!/usr/bin/env python3
"""Build an executive dossier from a raid-harvested suite and margin run outputs.

raid_dossier.py reads a suite written by raid_harvest.py (its
harvest_report.json) and one or more `margin run --sealed` output
directories, then writes dossier.md and a print-ready dossier.html that
compare the agents on pass rate, cost per solved PR, latency and
sealed-sandbox egress.

Usage:
  python3 tools/raid/raid_dossier.py --repo owner/repo --suite <suite_dir> \
      --run "Claude Code Opus 5.5=<run_dir>" --run "Codex=<run_dir>" \
      --out <output_dir> [--pricing-json prices.json]

What it reads from each run directory (the layout margin run writes):
  results.json                                 instances, final states, usage
  instances/<id>/result.json                   agent timestamps, test output paths
  instances/<id>/egress_audit.jsonl            sealed mode: one line per egress request
  instances/<id>/run/agent_server_control.log  sealed mode: the sealed.git.strip step
  instances/<id>/test/test_stdout.txt, test_stderr.txt
  internal/bundle.json                         the agent config, for the model name

--pricing-json holds {"<model id or run label>": {"input_per_mtok": 3, "output_per_mtok": 15}}
in USD per million tokens. Its entries replace or add to DEFAULT_PRICING, and
an entry keyed by a run label prices that run whatever its model.

Python 3.10+ standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import html
import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

PRICING_AS_OF = "2026-12-09"
# USD list prices per million tokens, standard tier, checked on PRICING_AS_OF.
# Anthropic: platform.claude.com/docs/en/about-claude/pricing. OpenAI:
# developers.openai.com/api/docs/pricing. Gemini 4 Neon comes from third-party
# price trackers because Google's pricing page did not list it.
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "claude-fable-5-2": {"input_per_mtok": 8.00, "output_per_mtok": 40.00},
    "claude-opus-5-5": {"input_per_mtok": 4.00, "output_per_mtok": 20.00},
    "claude-sonnet-5-5": {"input_per_mtok": 2.00, "output_per_mtok": 10.00},
    "claude-haiku-5-5": {"input_per_mtok": 0.10, "output_per_mtok": 0.50},
    "gpt-6.2-sol": {"input_per_mtok": 2.00, "output_per_mtok": 10.00},
    "gpt-6.1-sol": {"input_per_mtok": 2.00, "output_per_mtok": 10.00},
    "gemini-4-neon": {"input_per_mtok": 3.00, "output_per_mtok": 15.00},
}
MODEL_ALIASES = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}
EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low", "-minimal")

BADGE_TEXT = "Allowlist-only egress, stripped .git, offline verification"
TRACE_MAX_LINES = 25
TRACE_CONTEXT_LINES = 3
TRACE_LINE_WIDTH = 160
TITLE_WIDTH = 64

PASS, FAIL, INFRA, CANCELED, MISSING = "succeeded", "test_failed", "infra_failed", "canceled", "missing"
RAN = (PASS, FAIL)  # the agent ran and the tests gave a verdict
STATUS_LABEL = {PASS: "Pass", FAIL: "Fail", INFRA: "Infra", CANCELED: "Canceled", MISSING: "—"}
STATUS_ICON = {PASS: "✅", FAIL: "❌", INFRA: "⚠️", CANCELED: "⏹"}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
# Where a failure excerpt starts: the first line matching the earliest tier that matches at all.
_FAILURE_TIERS = (
    # Failure headers: jest "● Suite › test" (not "● Console"), jest/vitest "✕"/"×" lists,
    # TAP and node:test "not ok", assertion errors, Python tracebacks.
    re.compile(
        r"^\s*●\s+(?!Console\b)\S|^\s*[✕×✗]\s+\S|^\s*not ok\b|AssertionError|Traceback \(most recent call last\)"
    ),
    re.compile(r"\bFAIL(?:ED)?\b|\b\w*Error:|\bExpected\b|\bReceived\b"),
    re.compile(r"\bfail(?:ed|ing|ure|ures)?\b", re.IGNORECASE),
)
_MODEL_IN_TEXT = re.compile(r'"model"\s*:\s*"([^"]+)"|^\s*model\s*=\s*"([^"]+)"', re.MULTILINE)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class SuiteCase:
    case_id: str
    pr: int | None
    title: str
    url: str
    merged_at: str


@dataclasses.dataclass
class Suite:
    repo: str
    cases: list[SuiteCase]
    docker_verified: bool | None

    @property
    def merged_window(self) -> tuple[dt.date, dt.date] | None:
        days = []
        for case in self.cases:
            try:
                days.append(dt.date.fromisoformat(case.merged_at[:10]))
            except ValueError:
                continue
        return (min(days), max(days)) if days else None


@dataclasses.dataclass
class Instance:
    instance_id: str
    case_id: str
    state: str
    runtime_ms: float | None
    agent_seconds: float | None
    input_tokens: int
    output_tokens: int
    tool_calls: int
    has_usage: bool
    audit_present: bool
    git_stripped: bool
    allowed_hosts: Counter
    blocked_hosts: Counter
    directory: Path
    run_dir: Path
    result: dict

    @property
    def ran(self) -> bool:
        return self.state in RAN


@dataclasses.dataclass
class EgressSummary:
    allowed: int
    blocked: int
    allowed_hosts: Counter
    blocked_hosts: Counter


@dataclasses.dataclass
class AgentRun:
    label: str
    run_dir: Path
    model: str | None
    instances: list[Instance]
    price: dict | None = None
    price_source: str = ""

    def for_case(self, case_id: str) -> list[Instance]:
        return [inst for inst in self.instances if inst.case_id == case_id]

    @property
    def any_audit(self) -> bool:
        return any(inst.audit_present for inst in self.instances)

    @property
    def egress(self) -> EgressSummary:
        allowed, blocked = Counter(), Counter()
        for inst in self.instances:
            allowed.update(inst.allowed_hosts)
            blocked.update(inst.blocked_hosts)
        return EgressSummary(sum(allowed.values()), sum(blocked.values()), allowed, blocked)

    @property
    def seal_counts(self) -> tuple[int, int, int]:
        """Cases that ran, how many of them have an egress log, how many had .git stripped."""
        ran = [inst for inst in self.instances if inst.ran]
        return len(ran), sum(inst.audit_present for inst in ran), sum(inst.git_stripped for inst in ran)

    @property
    def sealed(self) -> bool:
        ran, logged, stripped = self.seal_counts
        return ran > 0 and logged == ran and stripped == ran


def _read_json(path: Path, hint: str):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"error: {path} not found; {hint}") from None
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: could not read {path}: {exc}") from None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _int(value) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def load_suite(suite_dir: Path) -> Suite:
    report = _read_json(suite_dir / "harvest_report.json", "--suite must be a directory written by raid_harvest.py")
    cases = []
    for item in report.get("kept") or []:
        if not isinstance(item, dict) or not item.get("case"):
            continue
        pr = item.get("pr")
        cases.append(
            SuiteCase(
                case_id=str(item["case"]),
                pr=pr if isinstance(pr, int) else None,
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                merged_at=str(item.get("merged_at") or ""),
            )
        )
    verified = report.get("docker_verified")
    return Suite(
        repo=str(report.get("repo") or ""),
        cases=cases,
        docker_verified=verified if isinstance(verified, bool) else None,
    )


def parse_time(value) -> dt.datetime | None:
    """An RFC 3339 timestamp as margin writes it (Go, up to nanoseconds)."""
    if not isinstance(value, str):
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", value.strip())
    if not match:
        return None
    fraction = "." + (match.group(2) + "000000")[:6] if match.group(2) else ""
    zone = match.group(3) or "Z"
    try:
        return dt.datetime.fromisoformat(match.group(1) + fraction + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return None


def agent_seconds(result: dict) -> float | None:
    start, end = parse_time(result.get("agent_started_at")), parse_time(result.get("agent_ended_at"))
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def read_egress(path: Path) -> tuple[Counter, Counter]:
    """Allowed and blocked request counts per host from an egress_audit.jsonl file."""
    allowed, blocked = Counter(), Counter()
    for line in _read_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        host = str(entry.get("host") or "?").lower()
        (allowed if entry.get("allowed") is True else blocked)[host] += 1
    return allowed, blocked


def git_strip_recorded(control_log: Path) -> bool:
    """True when the control log shows the sealed.git.strip step completed."""
    for line in _read_text(control_log).splitlines():
        if '"sealed.git.strip"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("step") == "sealed.git.strip" and entry.get("status") == "completed":
            return True
    return False


def model_from_bundle(run_dir: Path) -> str | None:
    """The model named in the run's agent config (internal/bundle.json)."""
    try:
        bundle = json.loads((run_dir / "internal" / "bundle.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    snapshot = bundle.get("resolved_snapshot") if isinstance(bundle, dict) else None
    config = ((snapshot or {}).get("agent") or {}).get("config") or {}
    data = config.get("input") or {}
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("model"), str) and data["model"].strip():
        return data["model"].strip()
    for key in ("startup_args", "run_args"):
        args = data.get(key)
        if isinstance(args, list):
            for index, arg in enumerate(args[:-1]):
                if arg in ("--model", "-m") and isinstance(args[index + 1], str):
                    return args[index + 1]
    for value in data.values():
        if isinstance(value, str):
            match = _MODEL_IN_TEXT.search(value)
            if match:
                return match.group(1) or match.group(2)
    return None


def load_run(label: str, run_dir: Path) -> AgentRun:
    results = _read_json(run_dir / "results.json", "--run must point at a margin run output directory")
    instances = []
    for summary in results.get("instances") or []:
        if not isinstance(summary, dict):
            continue
        instance_id = str(summary.get("instance_id") or "")
        directory = run_dir / "instances" / instance_id
        result = {}
        if instance_id and (directory / "result.json").is_file():
            try:
                loaded = json.loads((directory / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = {}
            result = loaded if isinstance(loaded, dict) else {}
        usage = summary.get("usage") or result.get("usage") or {}
        audit = directory / "egress_audit.jsonl"
        allowed, blocked = read_egress(audit) if audit.is_file() else (Counter(), Counter())
        runtime = summary.get("runtime_ms")
        instances.append(
            Instance(
                instance_id=instance_id,
                case_id=str(summary.get("case_id") or result.get("case_id") or ""),
                state=str(summary.get("final_state") or result.get("final_state") or "unknown"),
                runtime_ms=float(runtime) if isinstance(runtime, (int, float)) else None,
                agent_seconds=agent_seconds(result),
                input_tokens=_int(usage.get("input_tokens")),
                output_tokens=_int(usage.get("output_tokens")),
                tool_calls=_int(usage.get("tool_calls")),
                has_usage=bool(usage),
                audit_present=audit.is_file(),
                git_stripped=git_strip_recorded(directory / "run" / "agent_server_control.log"),
                allowed_hosts=allowed,
                blocked_hosts=blocked,
                directory=directory,
                run_dir=run_dir,
                result=result,
            )
        )
    return AgentRun(label=label, run_dir=run_dir, model=model_from_bundle(run_dir), instances=instances)


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def load_pricing(path: Path | None) -> dict[str, dict[str, float]]:
    pricing = {key: dict(value) for key, value in DEFAULT_PRICING.items()}
    if path is None:
        return pricing
    overrides = _read_json(path, "check the --pricing-json path")
    if not isinstance(overrides, dict):
        raise SystemExit("error: --pricing-json must hold an object of {model id or run label: prices}")
    for key, value in overrides.items():
        try:
            pricing[str(key)] = {
                "input_per_mtok": float(value["input_per_mtok"]),
                "output_per_mtok": float(value["output_per_mtok"]),
            }
        except (KeyError, TypeError, ValueError):
            raise SystemExit(
                f"error: --pricing-json entry {key!r} needs numeric input_per_mtok and output_per_mtok"
            ) from None
    return pricing


def normalize_model(model: str, pricing: dict) -> str | None:
    """The pricing key for a model id, or None when the table has no price for it."""
    by_lower = {key.lower(): key for key in pricing}
    name = re.sub(r"^(?:anthropic|openai|google|models)/", "", model.strip().lower())
    candidates = [name, MODEL_ALIASES.get(name, name)]
    candidates += [name[: -len(suffix)] for suffix in EFFORT_SUFFIXES if name.endswith(suffix)]
    for candidate in candidates:
        if candidate in by_lower:
            return by_lower[candidate]
    return None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def resolve_price(run: AgentRun, pricing: dict) -> tuple[dict | None, str]:
    """Prices for a run: by run label, then by the configured model, then by a model named in the label."""
    if run.label in pricing:
        return pricing[run.label], f"--pricing-json entry for {run.label!r}"
    if run.model:
        key = normalize_model(run.model, pricing)
        if key is not None:
            return pricing[key], key
    padded = f"-{_slug(run.label)}-"
    for key in sorted(pricing, key=len, reverse=True):
        if not re.search(r"\d", key):  # model ids carry a version; plain words are run labels
            continue
        key_slug = _slug(key)
        short = re.sub(r"^(?:claude|gpt|gemini)-", "", key_slug)
        if f"-{key_slug}-" in padded or (short != key_slug and f"-{short}-" in padded):
            return pricing[key], f"{key}, matched from the run label"
    words = set(padded.strip("-").split("-"))
    for alias, target in MODEL_ALIASES.items():
        if alias in words and target in pricing:
            return pricing[target], f"{target}, matched from the run label"
    if run.model:
        return None, f"no list price for {run.model}"
    return None, "no model found in the run's agent config"


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class RunMetrics:
    passed: int
    valid: int
    total: int
    infra: int
    not_run: int
    input_tokens: int
    output_tokens: int
    tool_calls: int
    without_usage: int
    cost: float | None
    agent_median: float | None
    agent_mean: float | None
    wall_median: float | None
    wall_mean: float | None

    @property
    def cost_per_solved(self) -> float | None:
        if self.cost is None or not self.passed:
            return None
        return self.cost / self.passed

    @property
    def latency_text(self) -> str:
        if self.agent_median is not None:
            return fmt_duration(self.agent_median)
        if self.wall_median is not None:
            return f"{fmt_duration(self.wall_median)} (wall-clock)"
        return "—"


def compute_metrics(run: AgentRun, case_ids: list[str]) -> RunMetrics:
    instances = run.instances
    missing = len(set(case_ids) - {inst.case_id for inst in instances})
    passed = sum(inst.state == PASS for inst in instances)
    failed = sum(inst.state == FAIL for inst in instances)
    infra = sum(inst.state == INFRA for inst in instances)
    total = len(instances) + missing
    input_tokens = sum(inst.input_tokens for inst in instances)
    output_tokens = sum(inst.output_tokens for inst in instances)
    cost = None
    if run.price is not None:
        cost = (input_tokens * run.price["input_per_mtok"] + output_tokens * run.price["output_per_mtok"]) / 1e6
    ran = [inst for inst in instances if inst.ran]
    agent_times = [inst.agent_seconds for inst in ran if inst.agent_seconds is not None]
    wall_times = [inst.runtime_ms / 1000 for inst in ran if inst.runtime_ms is not None]
    return RunMetrics(
        passed=passed,
        valid=passed + failed,
        total=total,
        infra=infra,
        not_run=total - passed - failed - infra,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        tool_calls=sum(inst.tool_calls for inst in instances),
        without_usage=sum(not inst.has_usage for inst in instances),
        cost=cost,
        agent_median=statistics.median(agent_times) if agent_times else None,
        agent_mean=statistics.fmean(agent_times) if agent_times else None,
        wall_median=statistics.median(wall_times) if wall_times else None,
        wall_mean=statistics.fmean(wall_times) if wall_times else None,
    )


@dataclasses.dataclass
class CaseCell:
    state: str
    label: str
    agent_seconds: float | None
    tokens: int | None


def case_cell(run: AgentRun, case_id: str) -> CaseCell:
    instances = run.for_case(case_id)
    if not instances:
        return CaseCell(MISSING, STATUS_LABEL[MISSING], None, None)
    passes = sum(inst.state == PASS for inst in instances)
    if len(instances) == 1:
        state = instances[0].state
        label = STATUS_LABEL.get(state, state.replace("_", " ").title())
    else:
        states = [inst.state for inst in instances]
        if passes == len(instances):
            state = PASS
        elif FAIL in states:
            state = FAIL
        elif INFRA in states:
            state = INFRA
        else:
            state = states[0]
        label = f"{passes}/{len(instances)} Pass"
    times = [inst.agent_seconds for inst in instances if inst.agent_seconds is not None]
    return CaseCell(
        state=state,
        label=label,
        agent_seconds=statistics.fmean(times) if times else None,
        tokens=sum(inst.input_tokens + inst.output_tokens for inst in instances)
        if any(inst.has_usage for inst in instances)
        else None,
    )


# ---------------------------------------------------------------------------
# Failure traces
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Trace:
    case: SuiteCase
    agent: str
    summary: str
    excerpt: list[str]

    @property
    def heading(self) -> str:
        name = f"PR #{self.case.pr}" if self.case.pr else self.case.case_id
        return f"{name} — {short_title(self.case.title)}" if self.case.title else name


def read_test_output(instance: Instance) -> str:
    """The instance's test stdout followed by its stderr."""
    files = (instance.result.get("files") or {}).get("test") or {}
    root = instance.run_dir.resolve()
    chunks = []
    for key, name in (("test_stdout", "test_stdout.txt"), ("test_stderr", "test_stderr.txt")):
        path = instance.directory / "test" / name
        relative = files.get(key) if isinstance(files, dict) else None
        if isinstance(relative, str) and relative:
            candidate = (instance.run_dir / relative).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                path = candidate
        text = _read_text(path)
        if text.strip():
            chunks.append(text.rstrip("\n"))
    return "\n".join(chunks)


def failure_excerpt(text: str, max_lines: int = TRACE_MAX_LINES) -> list[str]:
    """At most max_lines lines from the first failure marker on, without ANSI codes or blank runs."""
    lines = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _ANSI.sub("", raw).rstrip()
        if line or (lines and lines[-1]):
            lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        return ["(no test output was captured)"]
    start = None
    for tier in _FAILURE_TIERS:
        start = next((index for index, line in enumerate(lines) if tier.search(line)), None)
        if start is not None:
            start = max(0, start - TRACE_CONTEXT_LINES)
            break
    if start is None:
        start = max(0, len(lines) - max_lines)
    window = lines[start:]
    if len(window) > max_lines:
        hidden = len(window) - (max_lines - 1)
        window = window[: max_lines - 1] + [f"… {hidden} more line{'s' if hidden != 1 else ''}"]
    return [line if len(line) <= TRACE_LINE_WIDTH else line[: TRACE_LINE_WIDTH - 1] + "…" for line in window]


def pick_traces(suite: Suite, runs: list[AgentRun], limit: int = 2) -> list[Trace]:
    """Up to `limit` failed PRs: first ones another agent solved, then ones every agent failed."""
    ranked = []
    for order, case in enumerate(suite.cases):
        per_run = {run.label: run.for_case(case.case_id) for run in runs}
        failed = [run for run in runs if any(inst.state == FAIL for inst in per_run[run.label])]
        if not failed:
            continue
        solved = [run.label for run in runs if any(inst.state == PASS for inst in per_run[run.label])]
        attempted = [run for run in runs if any(inst.ran for inst in per_run[run.label])]
        pick = next((run for run in failed if run.label not in solved), failed[0])
        others_solved = [label for label in solved if label != pick.label]
        if others_solved:
            rank, summary = 0, f"{pick.label} failed; {', '.join(others_solved)} passed."
        elif not solved and len(attempted) > 1 and len(failed) == len(attempted):
            rank, summary = 1, "Every agent failed this PR."
        else:
            rank, summary = 2, f"{pick.label} failed."
        instance = next(inst for inst in per_run[pick.label] if inst.state == FAIL)
        excerpt = failure_excerpt(read_test_output(instance))
        trace = Trace(case=case, agent=pick.label, summary=summary, excerpt=excerpt)
        ranked.append((rank, order, trace))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [trace for _, _, trace in ranked[:limit]]


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def fmt_tokens(count: int | None) -> str:
    if count is None:
        return "—"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 10_000:
        return f"{count / 1_000:.0f}K"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def fmt_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    if 0 < value < 0.01:
        return "<$0.01"
    return f"${value:,.2f}"


def fmt_rate(numerator: int, denominator: int) -> str:
    if not denominator:
        return f"{numerator}/0 (—)"
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})"


def fmt_hosts(counter: Counter, limit: int = 6) -> str:
    if not counter:
        return "none"
    items = [f"{host} ×{count}" for host, count in counter.most_common(limit)]
    if len(counter) > limit:
        items.append(f"+{len(counter) - limit} more")
    return ", ".join(items)


def fmt_day(day: dt.date, month: str = "%b") -> str:
    return f"{day.strftime(month)} {day.day}, {day.year}"


def short_title(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= TITLE_WIDTH else title[: TITLE_WIDTH - 1].rstrip() + "…"


def safe_url(url: str) -> str | None:
    return url if url.startswith(("https://", "http://")) else None


@dataclasses.dataclass
class Dossier:
    repo: str
    date: dt.date
    suite: Suite
    runs: list[AgentRun]
    metrics: dict[str, RunMetrics]
    traces: list[Trace]
    warnings: list[str]

    @property
    def metric_list(self) -> list[RunMetrics]:
        return [self.metrics[run.label] for run in self.runs]

    @property
    def all_sealed(self) -> bool:
        return bool(self.runs) and all(run.sealed for run in self.runs)

    @property
    def date_text(self) -> str:
        return fmt_day(self.date, "%B")

    @property
    def window_text(self) -> str:
        count = len(self.suite.cases)
        noun = "PR" if count == 1 else "PRs"
        window = self.suite.merged_window
        if window is None:
            return f"{count} merged {noun}"
        start, end = window
        if start == end:
            span = fmt_day(end)
        elif start.year == end.year:
            span = f"{start.strftime('%b')} {start.day} – {fmt_day(end)}"
        else:
            span = f"{fmt_day(start)} – {fmt_day(end)}"
        return f"{count} {noun} merged {span}"

    def blocked_cell(self, run: AgentRun) -> str:
        if not run.any_audit:
            return "n/a (not sealed)"
        egress = run.egress
        hosts = len(egress.blocked_hosts)
        return f"{egress.blocked} ({hosts} host{'s' if hosts != 1 else ''})"

    def kpi_rows(self) -> list[tuple[str, list[str]]]:
        metrics = self.metric_list
        return [
            ("Pass rate (valid cases)", [fmt_rate(m.passed, m.valid) for m in metrics]),
            ("Pass rate (all cases)", [fmt_rate(m.passed, m.total) for m in metrics]),
            ("Infra failures (not in valid cases)", [str(m.infra) for m in metrics]),
            ("Cost per solved PR", [fmt_usd(m.cost_per_solved) for m in metrics]),
            ("Median latency (agent time)", [m.latency_text for m in metrics]),
            ("Blocked egress attempts", [self.blocked_cell(run) for run in self.runs]),
        ]

    def detail_rows(self) -> list[tuple[str, list[str]]]:
        metrics = self.metric_list
        tokens = []
        for m in metrics:
            text = f"{fmt_tokens(m.input_tokens)} / {fmt_tokens(m.output_tokens)}"
            if m.without_usage:
                text += f" (no usage recorded for {m.without_usage} case{'s' if m.without_usage != 1 else ''})"
            tokens.append(text)
        allowed, blocked, seals = [], [], []
        for run in self.runs:
            ran, logged, stripped = run.seal_counts
            seals.append(f"{logged}/{ran} egress-logged · {stripped}/{ran} .git stripped")
            if run.any_audit:
                egress = run.egress
                allowed.append(f"{egress.allowed} ({fmt_hosts(egress.allowed_hosts)})")
                blocked.append(fmt_hosts(egress.blocked_hosts))
            else:
                allowed.append("n/a (not sealed)")
                blocked.append("n/a (not sealed)")
        rows = [
            ("Model", [run.model or "unknown" for run in self.runs]),
            ("Est. cost at list price", [fmt_usd(m.cost) for m in metrics]),
            ("Input / output tokens", tokens),
            ("Tool calls", [f"{m.tool_calls:,}" for m in metrics]),
            ("Agent time per case (median / mean)", [
                f"{fmt_duration(m.agent_median)} / {fmt_duration(m.agent_mean)}" for m in metrics
            ]),
            ("Wall-clock per case (median / mean)", [
                f"{fmt_duration(m.wall_median)} / {fmt_duration(m.wall_mean)}" for m in metrics
            ]),
            ("Allowed egress", allowed),
            ("Blocked egress hosts", blocked),
            ("Sealed checks (cases that ran)", seals),
        ]
        if any(m.not_run for m in metrics):
            rows.append(("Canceled or not run", [str(m.not_run) for m in metrics]))
        return rows

    def pr_rows(self) -> list[tuple[SuiteCase, list[CaseCell]]]:
        return [(case, [case_cell(run, case.case_id) for run in self.runs]) for case in self.suite.cases]

    def method_notes(self) -> list[str]:
        verified = {
            True: "Each PR's tests were checked to fail before its fix and pass after it, in Docker with no network.",
            False: "The harvest skipped the Docker fail-before/pass-after check.",
            None: "The harvest report does not say whether the fail-before/pass-after check ran.",
        }[self.suite.docker_verified]
        if self.all_sealed:
            sandbox = (
                "Sandbox: margin run --sealed. The agent's container has no route out; it reaches only its "
                "model API through an allowlisting proxy that logs every request. Its .git history is "
                "replaced with a one-commit repo while it works, and tests run after the agent finishes."
            )
        else:
            sandbox = "Sandbox: not every case ran sealed; see Sealed checks under Run details."
        prices = []
        for run in self.runs:
            if run.price is None:
                prices.append(f"{run.label}: none ({run.price_source})")
            else:
                prices.append(
                    f"{run.label}: ${run.price['input_per_mtok']:g} in / ${run.price['output_per_mtok']:g} out "
                    f"per 1M tokens ({run.price_source})"
                )
        return [
            f"Cases: {self.window_text} in {self.repo}, harvested with tools/raid. {verified}",
            sandbox,
            "Pass rate (valid cases) leaves infra failures out; pass rate (all cases) counts them, and any "
            "case missing from a run, as unsolved.",
            f"Cost is an estimate at API list prices as of {PRICING_AS_OF}: {'; '.join(prices)}. margin "
            "records each case's largest prompt as its input tokens, not the sum over every model call, so "
            "this understates API spend. Runs on subscription logins are not billed per token.",
            "Latency is agent time, from agent start to agent finish, over cases that ran. Wall-clock adds "
            "image build, setup and tests.",
        ]


def build_dossier(
    repo: str, suite: Suite, runs: list[AgentRun], pricing: dict, date: dt.date | None = None
) -> Dossier:
    warnings = []
    if suite.repo and suite.repo.lower() != repo.lower():
        warnings.append(f"--repo {repo} differs from the suite's repo {suite.repo}")
    case_ids = [case.case_id for case in suite.cases]
    known = set(case_ids)
    kept_runs = []
    for run in runs:
        if known:
            instances = [inst for inst in run.instances if inst.case_id in known]
            extra = len(run.instances) - len(instances)
            if extra:
                warnings.append(f"{run.label}: left out {extra} instance(s) for cases not in the suite")
            if not instances:
                warnings.append(f"{run.label}: the run has no instances for this suite's cases")
            run = dataclasses.replace(run, instances=instances)
        run.price, run.price_source = resolve_price(run, pricing)
        if run.price is None:
            warnings.append(f"{run.label}: {run.price_source}; cost shows N/A (add a price with --pricing-json)")
        kept_runs.append(run)
    dossier = Dossier(
        repo=repo,
        date=date or dt.date.today(),
        suite=suite,
        runs=kept_runs,
        metrics={run.label: compute_metrics(run, case_ids) for run in kept_runs},
        traces=pick_traces(suite, kept_runs),
        warnings=warnings,
    )
    if not dossier.all_sealed:
        warnings.append("not every case ran sealed, so the dossier shows a warning instead of the sealed badge")
    return dossier


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _md(text: str) -> str:
    """Table-cell text: escape pipes and anything a Markdown renderer could read as an HTML tag."""
    return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", text.replace("|", "\\|").replace("\n", " "))


def _md_table(header: list[str], rows: list[list[str]], align: list[str] | None = None) -> list[str]:
    align = align or ["---"] * len(header)
    lines = ["| " + " | ".join(_md(cell) for cell in header) + " |", "|" + "|".join(align) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _pr_link_md(case: SuiteCase) -> str:
    if case.pr is None:
        return _md(case.case_id)
    url = safe_url(case.url)
    return f"[#{case.pr}]({url})" if url else f"#{case.pr}"


def render_markdown(dossier: Dossier) -> str:
    labels = [run.label for run in dossier.runs]
    out = [f"# MarginLab Sealed Agent Audit — `{dossier.repo}`", ""]
    out += [f"**Date:** {dossier.date_text} · **PR window:** {dossier.window_text}", ""]
    if dossier.all_sealed:
        out += ["🔒 **Sealed sandbox:** " + BADGE_TEXT.replace(".git", "`.git`"), ""]
    else:
        out += ["⚠️ **Not every case ran sealed:** see Sealed checks under Run details.", ""]

    out += ["## Top-line results", ""]
    out += _md_table(["Metric", *labels], [[_md(name), *map(_md, values)] for name, values in dossier.kpi_rows()])
    out.append("")

    out += ["## Per-PR breakdown", ""]
    header = ["PR", "Title"]
    for label in labels:
        header += [f"{label}: result", "time", "tokens"]
    rows = []
    for case, cells in dossier.pr_rows():
        row = [_pr_link_md(case), _md(short_title(case.title))]
        for cell in cells:
            icon = STATUS_ICON.get(cell.state)
            result = f"{icon} {cell.label}" if icon else cell.label
            row += [_md(result), fmt_duration(cell.agent_seconds), fmt_tokens(cell.tokens)]
        rows.append(row)
    out += _md_table(header, rows, ["---", "---"] + ["---", "---:", "---:"] * len(labels))
    out.append("")

    out += ["## Failure traces", ""]
    if not dossier.traces:
        out += ["No test failures to show.", ""]
    for trace in dossier.traces:
        longest = max((len(run) for line in trace.excerpt for run in re.findall(r"`+", line)), default=0)
        fence = "`" * max(3, longest + 1)
        out += [f"### {trace.heading}", "", f"{trace.summary} Test output from {trace.agent}:", ""]
        out += [fence + "text", *trace.excerpt, fence, ""]

    out += ["## Run details", ""]
    out += _md_table(["", *labels], [[_md(name), *map(_md, values)] for name, values in dossier.detail_rows()])
    out.append("")

    out += ["## Method", ""]
    out += [f"- {_md(note)}" for note in dossier.method_notes()]
    out.append("")
    return "\n".join(out)


_CSS = """
@page { margin: 12mm; }
* { box-sizing: border-box; }
html { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
body { margin: 0; background: #ffffff; color: #0f172a;
  font: 10.5px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
@media screen { body { max-width: 880px; margin: 24px auto; padding: 0 16px; } }
code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; }
.masthead { background: #0f172a; color: #f8fafc; padding: 14px 18px 13px; border-radius: 6px; }
.masthead h1 { margin: 0 0 4px; font-size: 18px; line-height: 1.25; font-weight: 650; }
.masthead h1 code { font-size: 0.92em; color: #bfdbfe; }
.meta { color: #cbd5e1; }
.badge { display: inline-flex; align-items: center; gap: 6px; margin-top: 8px; padding: 3px 10px;
  border-radius: 999px; border: 1px solid #34d399; background: #064e3b; color: #d1fae5;
  font-size: 10px; font-weight: 600; }
.badge.warn { border-color: #fbbf24; background: #78350f; color: #fef3c7; }
h2 { margin: 14px 0 6px; padding-bottom: 3px; border-bottom: 2px solid #0f172a; font-size: 12.5px;
  break-after: avoid; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { border: 1px solid #cbd5e1; padding: 3px 6px; text-align: left; vertical-align: top; }
thead th { background: #e2e8f0; font-weight: 650; }
tr { break-inside: avoid; }
.num { text-align: right; white-space: nowrap; }
.kpi td { font-size: 11.5px; }
.kpi td:first-child, .details td:first-child { width: 30%; font-weight: 600; background: #f8fafc; }
.prs, .details { font-size: 9.5px; }
.prs a { color: #1d4ed8; text-decoration: none; }
.chip { display: inline-block; min-width: 34px; padding: 0 5px; border-radius: 3px; font-size: 9px;
  font-weight: 700; text-align: center; white-space: nowrap; }
.chip.succeeded { background: #dcfce7; color: #14532d; }
.chip.test_failed { background: #fee2e2; color: #7f1d1d; }
.chip.infra_failed { background: #fef3c7; color: #78350f; }
.chip.canceled, .chip.missing, .chip.unknown { background: #f1f5f9; color: #334155; }
.trace { margin: 8px 0 10px; break-inside: avoid; }
.trace h3 { margin: 0 0 2px; font-size: 11px; }
.trace p { margin: 0 0 4px; color: #334155; }
pre { margin: 0; padding: 6px 8px; background: #f8fafc; border: 1px solid #e2e8f0; border-left: 3px solid #0f172a;
  font: 9px/1.35 ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  white-space: pre-wrap; overflow-wrap: anywhere; }
ul.method { margin: 4px 0 0; padding-left: 16px; color: #334155; font-size: 9.5px; }
ul.method li { margin-bottom: 2px; }
"""

_LOCK_SVG = (
    '<svg width="10" height="11" viewBox="0 0 10 11" aria-hidden="true">'
    '<rect x="1" y="5" width="8" height="6" rx="1.2" fill="currentColor"/>'
    '<path d="M3 5V3.6a2 2 0 0 1 4 0V5" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>'
)


def render_html(dossier: Dossier) -> str:
    esc = html.escape
    labels = [run.label for run in dossier.runs]
    agents = f"{len(labels)} agent{'s' if len(labels) != 1 else ''}"
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Sealed Agent Audit — {esc(dossier.repo)}</title>",
        f"<style>{_CSS}</style></head><body>",
        '<header class="masthead">',
        f"<h1>MarginLab Sealed Agent Audit — <code>{esc(dossier.repo)}</code></h1>",
        f'<div class="meta">{esc(dossier.date_text)} · PR window: {esc(dossier.window_text)} · {agents}</div>',
    ]
    if dossier.all_sealed:
        badge = esc(BADGE_TEXT).replace(".git", "<code>.git</code>")
        parts.append(f'<div class="badge">{_LOCK_SVG}<span>Sealed sandbox: {badge}</span></div>')
    else:
        parts.append('<div class="badge warn">Not every case ran sealed: see Sealed checks under Run details</div>')
    parts.append("</header>")

    def simple_table(css: str, first: str, rows: list[tuple[str, list[str]]]) -> None:
        parts.append(f'<table class="{css}"><thead><tr><th>{esc(first)}</th>')
        parts.extend(f"<th>{esc(label)}</th>" for label in labels)
        parts.append("</tr></thead><tbody>")
        for name, values in rows:
            cells = "".join(f"<td>{esc(value)}</td>" for value in values)
            parts.append(f"<tr><td>{esc(name)}</td>{cells}</tr>")
        parts.append("</tbody></table>")

    parts.append("<h2>Top-line results</h2>")
    simple_table("kpi", "Metric", dossier.kpi_rows())

    parts.append("<h2>Per-PR breakdown</h2>")
    parts.append('<table class="prs"><thead><tr><th rowspan="2">PR</th><th rowspan="2">Title</th>')
    parts.extend(f'<th colspan="3">{esc(label)}</th>' for label in labels)
    parts.append("</tr><tr>")
    parts.extend('<th>Result</th><th class="num">Time</th><th class="num">Tokens</th>' for _ in labels)
    parts.append("</tr></thead><tbody>")
    for case, cells in dossier.pr_rows():
        url = safe_url(case.url)
        if case.pr is None:
            pr = esc(case.case_id)
        elif url:
            pr = f'<a href="{esc(url)}">#{case.pr}</a>'
        else:
            pr = f"#{case.pr}"
        parts.append(f"<tr><td>{pr}</td><td>{esc(short_title(case.title))}</td>")
        for cell in cells:
            parts.append(
                f'<td><span class="chip {esc(cell.state)}">{esc(cell.label)}</span></td>'
                f'<td class="num">{esc(fmt_duration(cell.agent_seconds))}</td>'
                f'<td class="num">{esc(fmt_tokens(cell.tokens))}</td>'
            )
        parts.append("</tr>")
    parts.append("</tbody></table>")

    parts.append("<h2>Failure traces</h2>")
    if not dossier.traces:
        parts.append("<p>No test failures to show.</p>")
    for trace in dossier.traces:
        excerpt = "\n".join(trace.excerpt)
        parts.append(
            f'<div class="trace"><h3>{esc(trace.heading)}</h3>'
            f"<p>{esc(trace.summary)} Test output from {esc(trace.agent)}:</p>"
            f"<pre>{esc(excerpt)}</pre></div>"
        )

    parts.append("<h2>Run details</h2>")
    simple_table("details", "", dossier.detail_rows())

    parts.append('<h2>Method</h2><ul class="method">')
    parts.extend(f"<li>{esc(note)}</li>" for note in dossier.method_notes())
    parts.append("</ul></body></html>")
    return "\n".join(parts) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_run_spec(value: str) -> tuple[str, Path]:
    label, sep, path = value.partition("=")
    label, path = label.strip(), path.strip()
    if not sep or not label or not path:
        raise argparse.ArgumentTypeError(f'expected "<label>=<run_dir>", got {value!r}')
    return label, Path(path).expanduser()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Write dossier.md and dossier.html comparing agents on a raid-harvested suite."
    )
    parser.add_argument("--repo", required=True, help="repository as owner/repo, shown in the header")
    parser.add_argument("--suite", required=True, help="suite directory written by raid_harvest.py")
    parser.add_argument(
        "--run",
        action="append",
        required=True,
        type=parse_run_spec,
        help='"<label>=<run_dir>" for one margin run output directory; repeat once per agent',
    )
    parser.add_argument("--out", required=True, help="directory to write dossier.md and dossier.html into")
    parser.add_argument(
        "--pricing-json",
        help="JSON object mapping a model id or run label to {input_per_mtok, output_per_mtok} in USD",
    )
    args = parser.parse_args(argv)
    labels = [label for label, _ in args.run]
    if len(set(labels)) != len(labels):
        parser.error("each --run needs its own label")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    suite = load_suite(Path(args.suite).expanduser())
    runs = [load_run(label, path) for label, path in args.run]
    pricing = load_pricing(Path(args.pricing_json).expanduser() if args.pricing_json else None)
    dossier = build_dossier(args.repo, suite, runs, pricing)
    for warning in dossier.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "dossier.md").write_text(render_markdown(dossier), encoding="utf-8")
    (out / "dossier.html").write_text(render_html(dossier), encoding="utf-8")
    print(out / "dossier.md")
    print(out / "dossier.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
