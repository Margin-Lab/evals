#!/usr/bin/env python3
"""Harvest merged TypeScript/Node pull requests into a MarginLab suite.

raid_harvest.py reads recent merged PRs from a public GitHub repository, keeps
the ones that change both source and test files, splits each PR into a fix
patch and a test patch, and writes cases that `margin run --sealed` can grade
offline. Unless --skip-docker-verify is passed, a case is kept only if its
tests fail on the base commit and pass once the fix patch is applied
(Fail-on-Base / Pass-on-Merge), both checked with `docker run --network none`.

Python 3.10+ standard library only. git, docker and gh are called as
subprocesses; the GitHub REST API is read with urllib.
"""

from __future__ import annotations

import argparse
import codecs
import dataclasses
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API_ROOT = "https://api.github.com"
USER_AGENT = "marginlab-raid-harvest"
REQUEST_PAUSE_SECONDS = 0.25  # minimum gap between GitHub API calls
API_TIMEOUT_SECONDS = 60
MAX_LIST_PAGES = 10

SOURCE_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs")
LOCKFILE_NAMES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
LOCKFILE_PREFIXES = ("bun.lock",)  # bun.lock and bun.lockb
TEST_DIR_NAMES = ("__tests__", "test", "tests", "__snapshots__")
TEST_NAME_PATTERN = re.compile(r"\.(?:test|spec)\.[^/]+$")
DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".rst")
DEPENDENCY_KEYS = ("dependencies", "devDependencies")

MAX_SOURCE_FILES = 8
MAX_TEST_FILES = 6
MAX_CHANGED_LINES = 400

REPO_DIR = "/app"
TEST_TIMEOUT_SECONDS = 1200
BUILD_TIMEOUT_SECONDS = 3600
RUN_TIMEOUT_SECONDS = TEST_TIMEOUT_SECONDS + 120
PROMPT_SECTION_LIMIT = 8000

AGENT_INSTRUCTION = (
    "Fix the issue described above in this repository. Do not modify unrelated "
    "code. The tests run offline, with no network access."
)


# ---------------------------------------------------------------------------
# Unified diff parsing and splitting
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class FileDiff:
    """One `diff --git` section of a unified diff."""

    old_path: str | None  # None for a new file
    new_path: str | None  # None for a deleted file
    text: str
    binary: bool = False
    additions: int = 0
    deletions: int = 0

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def paths(self) -> list[str]:
        return [p for p in dict.fromkeys([self.old_path, self.new_path]) if p]


def _unquote_git_path(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return codecs.escape_decode(raw[1:-1].encode("utf-8"))[0].decode("utf-8")
    return raw


def _strip_prefix(raw: str, prefix: str) -> str | None:
    path = _unquote_git_path(raw.split("\t", 1)[0])
    if path == "/dev/null":
        return None
    return path[len(prefix):] if path.startswith(prefix) else path


def parse_unified_diff(diff_text: str) -> list[FileDiff]:
    """Split a git-style unified diff into one FileDiff per file."""
    files: list[FileDiff] = []
    for section in re.split(r"(?m)^(?=diff --git )", diff_text):
        if not section.startswith("diff --git "):
            continue
        if not section.endswith("\n"):
            section += "\n"
        lines = section.split("\n")
        old_path: str | None = None
        new_path: str | None = None
        saw_old = saw_new = False
        binary = False
        additions = deletions = 0
        in_hunks = False
        for line in lines[1:]:
            if line.startswith("@@"):
                in_hunks = True
                continue
            if in_hunks:
                if line.startswith("+"):
                    additions += 1
                elif line.startswith("-"):
                    deletions += 1
                continue
            if line.startswith("--- "):
                old_path, saw_old = _strip_prefix(line[4:], "a/"), True
            elif line.startswith("+++ "):
                new_path, saw_new = _strip_prefix(line[4:], "b/"), True
            elif line.startswith("rename from "):
                old_path, saw_old = _unquote_git_path(line[len("rename from "):]), True
            elif line.startswith("rename to "):
                new_path, saw_new = _unquote_git_path(line[len("rename to "):]), True
            elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
                binary = True
        header = lines[0][len("diff --git "):]
        if not (saw_old and saw_new):
            # Mode-only and binary sections have no ---/+++ lines.
            match = re.match(r'^(?:"?a/(.+?)"?) (?:"?b/(.+?)"?)$', header)
            if match:
                if not saw_old:
                    old_path = _unquote_git_path(match.group(1))
                if not saw_new:
                    new_path = _unquote_git_path(match.group(2))
            if "new file mode" in section and not saw_old:
                old_path = None
            if "deleted file mode" in section and not saw_new:
                new_path = None
        files.append(
            FileDiff(
                old_path=old_path,
                new_path=new_path,
                text=section,
                binary=binary,
                additions=additions,
                deletions=deletions,
            )
        )
    return files


def is_lockfile(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in LOCKFILE_NAMES or name.startswith(LOCKFILE_PREFIXES)


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    if any(part in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1]
    return bool(TEST_NAME_PATTERN.search(name)) or name.endswith(".snap")


def is_doc_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1].lower()
    if name.startswith("changelog") or ".changeset" in parts[:-1]:
        return True
    if any(part.lower() in ("docs", "doc") for part in parts[:-1]):
        return True
    return name.endswith(DOC_EXTENSIONS)


def is_source_path(path: str) -> bool:
    return path.endswith(SOURCE_EXTENSIONS) and not is_test_path(path)


def classify_file(diff: FileDiff) -> str:
    """Return lockfile, test, source, doc or other for one changed file."""
    paths = diff.paths
    if any(is_lockfile(p) for p in paths):
        return "lockfile"
    if any(is_test_path(p) for p in paths):
        return "test"
    if any(is_source_path(p) for p in paths):
        return "source"
    if all(is_doc_path(p) for p in paths):
        return "doc"
    return "other"


@dataclasses.dataclass
class SplitResult:
    fix_files: list[FileDiff]
    test_files: list[FileDiff]
    source_files: list[str]
    lockfiles: list[str]
    excluded_docs: list[str]
    binary_files: list[str]
    changed_lines: int

    @property
    def fix_patch(self) -> str:
        return "".join(f.text for f in self.fix_files)

    @property
    def test_patch(self) -> str:
        return "".join(f.text for f in self.test_files)

    @property
    def test_paths(self) -> list[str]:
        return [p for f in self.test_files for p in f.paths]


def split_pr_diff(files: list[FileDiff]) -> SplitResult:
    """Split a PR into test.patch (test files) and fix.patch (everything else).

    Lockfiles go in neither patch; docs and changelogs are left out of fix.patch.
    """
    result = SplitResult([], [], [], [], [], [], 0)
    for diff in files:
        kind = classify_file(diff)
        if diff.binary:
            result.binary_files.append(diff.path)
        if kind == "lockfile":
            result.lockfiles.append(diff.path)
            continue
        result.changed_lines += diff.additions + diff.deletions
        if kind == "test":
            result.test_files.append(diff)
        elif kind == "doc":
            result.excluded_docs.append(diff.path)
        else:
            result.fix_files.append(diff)
            if kind == "source":
                result.source_files.append(diff.path)
    return result


def check_bounds(split: SplitResult) -> tuple[str, str] | None:
    """Return (reason, detail) when a split PR falls outside the case bounds."""
    if split.binary_files:
        return "binary_diff", ", ".join(split.binary_files)
    if not split.source_files:
        return "no_source_change", "no non-test source file changed"
    if not split.test_files:
        return "no_test_change", "no test file changed"
    if len(split.source_files) > MAX_SOURCE_FILES:
        return "too_many_source_files", f"{len(split.source_files)} > {MAX_SOURCE_FILES}"
    if len(split.test_files) > MAX_TEST_FILES:
        return "too_many_test_files", f"{len(split.test_files)} > {MAX_TEST_FILES}"
    if split.changed_lines > MAX_CHANGED_LINES:
        return "too_many_changed_lines", f"{split.changed_lines} > {MAX_CHANGED_LINES}"
    if not split.fix_patch.strip():
        return "empty_fix_patch", ""
    if not split.test_patch.strip():
        return "empty_test_patch", ""
    return None


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _parse_hunks(diff: FileDiff) -> list[tuple[int, int, list[str]]] | None:
    """(old_start, old_count, lines) per hunk, read by the counts in each header."""
    hunks: list[tuple[int, int, list[str]]] = []
    lines = diff.text.split("\n")
    index = 0
    while index < len(lines):
        header = _HUNK_HEADER.match(lines[index])
        index += 1
        if not header:
            continue
        old_start, old_count = int(header.group(1)), int(header.group(2) or "1")
        old_left, new_left = old_count, int(header.group(4) or "1")
        body: list[str] = []
        while (old_left > 0 or new_left > 0) and index < len(lines):
            line = lines[index]
            index += 1
            if line.startswith("\\"):
                continue  # "\ No newline at end of file"
            tag = line[:1] or " "  # a blank context line whose space was trimmed
            if tag == " ":
                old_left -= 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            elif tag == "+":
                new_left -= 1
            else:
                return None
            body.append(tag + line[1:])
        if old_left > 0 or new_left > 0:
            return None
        hunks.append((old_start, old_count, body))
    return hunks


def apply_file_diff(old_text: str, diff: FileDiff) -> str | None:
    """Apply one file's hunks to its old content; None if they do not match."""
    hunks = _parse_hunks(diff)
    if hunks is None:
        return None
    old_lines = old_text.splitlines()
    out: list[str] = []
    cursor = 0
    for old_start, old_count, lines in hunks:
        start = old_start - 1 if old_count > 0 else old_start
        if start < cursor or start > len(old_lines):
            return None
        out.extend(old_lines[cursor:start])
        cursor = start
        for line in lines:
            tag, body = line[:1], line[1:]
            if tag == "+":
                out.append(body)
                continue
            if cursor >= len(old_lines) or old_lines[cursor] != body:
                return None
            if tag == " ":
                out.append(body)
            cursor += 1
    out.extend(old_lines[cursor:])
    return "\n".join(out) + "\n"


def package_json_dependency_change(old_text: str, diff: FileDiff) -> bool:
    """True when a package.json diff changes dependencies or devDependencies."""
    new_text = "" if diff.new_path is None else apply_file_diff(old_text, diff)
    if new_text is None:
        return True  # cannot tell, so treat it as unsafe
    try:
        old = json.loads(old_text) if old_text.strip() else {}
        new = json.loads(new_text) if new_text.strip() else {}
    except ValueError:
        return True
    if not isinstance(old, dict) or not isinstance(new, dict):
        return True
    return any(old.get(key) != new.get(key) for key in DEPENDENCY_KEYS)


# ---------------------------------------------------------------------------
# Prompt synthesis
# ---------------------------------------------------------------------------

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_FENCED_BLOCK = re.compile(r"(?ms)^[ \t]*(```|~~~)([^\n]*)\n(.*?)^[ \t]*\1[ \t]*$\n?")
_DIFF_MARKER = re.compile(r"(?m)^(?:diff --git |@@ -\d|--- a/|\+\+\+ b/|index [0-9a-f]{7,})")
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_URL = re.compile(r"https?://[^\s)>\]]+")
_SHA = re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b")
_CLOSING_REF = re.compile(
    r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s*"
    r"(?:https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+|(?:[\w.-]+/[\w.-]+)?#\d+)",
    re.I,
)
_ISSUE_REF = re.compile(r"(?:\b[\w.-]+/[\w.-]+)?#\d+\b|\bGH-\d+\b")
_TRAILER_LINE = re.compile(
    r"(?im)^[ \t]*(?:merge (?:pull request|branch|remote-tracking branch)\b.*"
    r"|(?:co-authored-by|signed-off-by|reviewed-by|merged via)\b.*)$"
)
_CHECKBOX_LINE = re.compile(r"(?m)^[ \t]*[-*+][ \t]+\[[ xX]\].*$")
_LEAKY_GITHUB_PATH = re.compile(
    r"/(?:pull|pulls|commit|commits|compare)(?:/|$)|/(?:tree|blob)/[0-9a-fA-F]{7,40}"
)


def _is_leaky_url(url: str, owner: str, repo: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return bool(_SHA.search(url))
    path = parsed.path
    if path.lower().startswith(f"/{owner}/{repo}/".lower()):
        return True  # any link into the harvested repo can lead to the fix
    return bool(_LEAKY_GITHUB_PATH.search(path))


def sanitize_text(text: str | None, owner: str, repo: str) -> str:
    """Remove solution leaks (diffs, SHAs, PR/commit URLs, merge refs) from text."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _HTML_COMMENT.sub("", cleaned)

    def drop_diff_blocks(match: re.Match[str]) -> str:
        info = match.group(2).strip().lower()
        if info in ("diff", "patch", "udiff") or _DIFF_MARKER.search(match.group(3)):
            return ""
        return match.group(0)

    cleaned = _FENCED_BLOCK.sub(drop_diff_blocks, cleaned)
    cleaned = _TRAILER_LINE.sub("", cleaned)
    cleaned = _CHECKBOX_LINE.sub("", cleaned)
    cleaned = _CLOSING_REF.sub("", cleaned)
    cleaned = _MARKDOWN_IMAGE.sub("", cleaned)
    cleaned = _MARKDOWN_LINK.sub(
        lambda m: m.group(1) if _is_leaky_url(m.group(2), owner, repo) else m.group(0),
        cleaned,
    )
    cleaned = _URL.sub(lambda m: "" if _is_leaky_url(m.group(0), owner, repo) else m.group(0), cleaned)
    cleaned = _ISSUE_REF.sub("", cleaned)
    cleaned = _SHA.sub("", cleaned)

    def tidy(segment: str) -> str:
        # Close the gaps the removals left, outside code blocks only.
        segment = re.sub(r"\(\s*\)", "", segment)
        segment = re.sub(r"(?m)^([ \t]*)[.,;:]+[ \t]*", r"\1", segment)
        return re.sub(r"(?<=\S)[ \t]{2,}(?=\S)", " ", segment)

    pieces: list[str] = []
    last = 0
    for block in _FENCED_BLOCK.finditer(cleaned):
        pieces.append(tidy(cleaned[last:block.start()]))
        pieces.append(block.group(0))
        last = block.end()
    pieces.append(tidy(cleaned[last:]))
    cleaned = "".join(pieces)
    cleaned = re.sub(r"[ \t]+$", "", cleaned, flags=re.M)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _truncate(text: str, limit: int = PROMPT_SECTION_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "\n\n[truncated]"


def build_prompt(
    title: str,
    body: str | None,
    owner: str,
    repo: str,
    issue: dict | None = None,
) -> str:
    """Compose the case prompt from the PR title, its description and a linked issue."""
    clean_title = re.sub(r"\s{2,}", " ", sanitize_text(title, owner, repo)).strip() or "Fix the reported issue"
    parts = [f"# {clean_title}"]
    description = sanitize_text(body, owner, repo)
    if description:
        parts.append(_truncate(description))
    if issue:
        issue_title = re.sub(r"\s{2,}", " ", sanitize_text(issue.get("title"), owner, repo)).strip()
        issue_body = sanitize_text(issue.get("body"), owner, repo)
        if issue_title or issue_body:
            parts.append(f"## Related issue: {issue_title}".rstrip(": ").rstrip())
            if issue_body:
                parts.append(_truncate(issue_body))
    parts.append("---")
    parts.append(AGENT_INSTRUCTION)
    return "\n\n".join(parts) + "\n"


def linked_issue_numbers(body: str | None, owner: str, repo: str) -> list[int]:
    """Issues in the same repository that the PR closes (Fixes #N, Closes #N, ...)."""
    if not body:
        return []
    numbers: list[int] = []
    pattern = re.compile(
        r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s*"
        r"(?:https?://github\.com/([\w.-]+)/([\w.-]+)/issues/(\d+)|(?:([\w.-]+)/([\w.-]+))?#(\d+))",
        re.I,
    )
    for match in pattern.finditer(body):
        ref_owner = match.group(1) or match.group(4) or owner
        ref_repo = match.group(2) or match.group(5) or repo
        number = match.group(3) or match.group(6)
        if ref_owner.lower() == owner.lower() and ref_repo.lower() == repo.lower():
            value = int(number)
            if value not in numbers:
                numbers.append(value)
    return numbers


# ---------------------------------------------------------------------------
# Package manager and test runner detection
# ---------------------------------------------------------------------------


def detect_package_manager(root_files: set[str], yarn_lock_head: str = "") -> tuple[str, str]:
    """Return (package manager, install command) from the lockfiles at the repo root."""
    if "pnpm-lock.yaml" in root_files:
        return "pnpm", "corepack enable && pnpm install --frozen-lockfile"
    if "yarn.lock" in root_files:
        berry = "__metadata:" in yarn_lock_head or ".yarnrc.yml" in root_files
        flag = "--immutable" if berry else "--frozen-lockfile"
        return "yarn", f"corepack enable && yarn install {flag}"
    if "package-lock.json" in root_files:
        return "npm", "npm ci"
    return "npm", "npm install"


EXEC_PREFIX = {"pnpm": "pnpm exec", "yarn": "yarn", "npm": "npx --no-install"}


def runnable_test_files(test_paths: list[str], runner: str) -> list[str]:
    """Test files the runner can execute directly (no fixtures or snapshots)."""
    code = [p for p in dict.fromkeys(test_paths) if p.endswith(SOURCE_EXTENSIONS)]
    named = [
        p for p in code
        if TEST_NAME_PATTERN.search(p.rsplit("/", 1)[-1]) or "__tests__" in p.split("/")[:-1]
    ]
    if runner == "node":
        return named or [p for p in code if "__snapshots__" not in p.split("/")]
    return named


def detect_test_runner(package_json: dict) -> str:
    """vitest, jest or node (node --test) from package.json; '' when unknown."""
    scripts = package_json.get("scripts") or {}
    test_script = scripts.get("test", "") if isinstance(scripts, dict) else ""
    deps: dict = {}
    for key in DEPENDENCY_KEYS:
        value = package_json.get(key)
        if isinstance(value, dict):
            deps.update(value)
    if re.search(r"\bvitest\b", test_script):
        return "vitest"
    if re.search(r"\bjest\b", test_script):
        return "jest"
    if re.search(r"\bnode\b[^&|;]*\s--test\b", test_script):
        return "node"
    if "vitest" in deps:
        return "vitest"
    if "jest" in deps:
        return "jest"
    return ""


def detect_test_command(package_manager: str, package_json: dict, test_paths: list[str]) -> str:
    """Targeted test command for the PR's test files, falling back to `npm test`."""
    runner = detect_test_runner(package_json)
    files = runnable_test_files(test_paths, runner)
    if runner and files:
        quoted = " ".join(shlex.quote(p) for p in files)
        prefix = EXEC_PREFIX.get(package_manager, EXEC_PREFIX["npm"])
        if runner == "vitest":
            return f"{prefix} vitest run {quoted}"
        if runner == "jest":
            return f"{prefix} jest {quoted}"
        return f"node --test {quoted}"
    return "npm test"


# ---------------------------------------------------------------------------
# Case generation
# ---------------------------------------------------------------------------


def toml_string(value: str) -> str:
    out = ['"']
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def case_id_for(owner: str, repo: str, number: int) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{owner}__{repo}-{number}")


@dataclasses.dataclass
class HarvestCase:
    case_id: str
    owner: str
    repo: str
    number: int
    title: str
    url: str
    merged_at: str
    base_commit: str
    merge_commit: str
    prompt: str
    fix_patch: str
    test_patch: str
    test_paths: list[str]
    source_files: list[str]
    changed_lines: int
    install_cmd: str
    test_cmd: str
    node_image: str

    def report(self) -> dict:
        return {
            "case": self.case_id,
            "pr": self.number,
            "title": self.title,
            "url": self.url,
            "merged_at": self.merged_at,
            "base_commit": self.base_commit,
            "merge_commit": self.merge_commit,
            "source_files": self.source_files,
            "test_files": self.test_paths,
            "changed_lines": self.changed_lines,
            "install_cmd": self.install_cmd,
            "test_cmd": self.test_cmd,
        }


def render_dockerfile(case: HarvestCase) -> str:
    remote = f"https://github.com/{case.owner}/{case.repo}.git"
    return f"""# Generated by tools/raid/raid_harvest.py.
FROM {case.node_image}
ENV CI=true COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN apt-get update \\
 && apt-get install -y --no-install-recommends git ca-certificates curl \\
 && rm -rf /var/lib/apt/lists/*
# Fetch only base_commit and its ancestors: no later commits, tags or remotes.
RUN git init -q {REPO_DIR} \\
 && cd {REPO_DIR} \\
 && git remote add origin {remote} \\
 && git fetch -q --no-tags origin {case.base_commit} \\
 && git checkout -q --detach {case.base_commit} \\
 && git remote remove origin \\
 && rm -f .git/FETCH_HEAD \\
 && git reflog expire --expire=now --all \\
 && git gc -q --prune=now
WORKDIR {REPO_DIR}
RUN {case.install_cmd}
"""


def render_test_script(case: HarvestCase) -> str:
    files = "\n".join(f"  {shlex.quote(p)}" for p in dict.fromkeys(case.test_paths))
    return f"""#!/usr/bin/env bash
# Generated by tools/raid/raid_harvest.py.
# Exit 0: tests pass. Exit 1: tests fail. Exit 2: tests/test.patch did not apply.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
BASE_COMMIT={case.base_commit}
TEST_FILES=(
{files}
)

cd {REPO_DIR}
export CI=true

# Undo any agent edits to the graded test files, then add the PR's tests.
for f in "${{TEST_FILES[@]}}"; do
  if git cat-file -e "$BASE_COMMIT:$f" 2>/dev/null; then
    git checkout -q "$BASE_COMMIT" -- "$f" 2>/dev/null || true
  else
    rm -rf -- "$f"
  fi
done

if ! git apply --whitespace=nowarn "$TESTS_DIR/test.patch"; then
  echo "tests/test.patch did not apply" >&2
  exit 2
fi

{case.test_cmd}
status=$?
if [ "$status" -eq 0 ]; then
  exit 0
fi
exit 1
"""


def render_solve_script() -> str:
    return f"""#!/usr/bin/env bash
# Generated by tools/raid/raid_harvest.py: applies the PR's source changes.
set -euo pipefail

ORACLE_DIR="${{MARGIN_ORACLE_DIR:-$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)}}"
cd {REPO_DIR}
git apply --whitespace=nowarn "$ORACLE_DIR/fix.patch"
"""


def render_case_toml(case: HarvestCase) -> str:
    description = f"{case.owner}/{case.repo} PR #{case.number}: {case.title}"
    return "\n".join(
        [
            'kind = "test_case"',
            f"name = {toml_string(case.case_id)}",
            f"description = {toml_string(description)}",
            f"agent_cwd = {toml_string(REPO_DIR)}",
            'test_cwd = "/"',
            f"test_timeout_seconds = {TEST_TIMEOUT_SECONDS}",
            "",
        ]
    )


def write_case(cases_root: Path, case: HarvestCase) -> Path:
    """Write one case in the layout cli/internal/compiler expects."""
    case_dir = cases_root / case.case_id
    if case_dir.exists():
        shutil.rmtree(case_dir)
    (case_dir / "env").mkdir(parents=True)
    (case_dir / "tests").mkdir()
    (case_dir / "oracle").mkdir()
    (case_dir / "case.toml").write_text(render_case_toml(case), encoding="utf-8")
    (case_dir / "prompt.md").write_text(case.prompt, encoding="utf-8")
    (case_dir / "env" / "Dockerfile").write_text(render_dockerfile(case), encoding="utf-8")
    (case_dir / "tests" / "test.patch").write_text(case.test_patch, encoding="utf-8")
    test_script = case_dir / "tests" / "test.sh"
    test_script.write_text(render_test_script(case), encoding="utf-8")
    test_script.chmod(0o755)
    (case_dir / "oracle" / "fix.patch").write_text(case.fix_patch, encoding="utf-8")
    solve_script = case_dir / "oracle" / "solve.sh"
    solve_script.write_text(render_solve_script(), encoding="utf-8")
    solve_script.chmod(0o755)
    return case_dir


def render_suite_toml(name: str, description: str, case_ids: list[str]) -> str:
    lines = [
        'kind = "test_suite"',
        f"name = {toml_string(name)}",
        f"description = {toml_string(description)}",
        "cases = [",
    ]
    lines.extend(f"  {toml_string(case_id)}," for case_id in case_ids)
    lines.append("]")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# GitHub API and local git
# ---------------------------------------------------------------------------


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class RateLimitError(GitHubError):
    pass


def resolve_token() -> tuple[str | None, str]:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token, "GITHUB_TOKEN"
    if shutil.which("gh"):
        try:
            result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip(), "gh auth token"
    return None, "unauthenticated"


class GitHub:
    def __init__(self, token: str | None):
        self.token = token
        self._last_request = 0.0

    def _request(self, path: str, params: dict | None = None, accept: str = "application/vnd.github+json") -> bytes:
        url = path if path.startswith("http") else API_ROOT + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        for attempt in range(2):
            wait = self._last_request + REQUEST_PAUSE_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(url, headers=headers), timeout=API_TIMEOUT_SECONDS
                ) as response:
                    return response.read()
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", "replace")
                try:
                    message = json.loads(body).get("message", body)
                except ValueError:
                    message = body
                remaining = err.headers.get("X-RateLimit-Remaining")
                if err.code in (403, 429) and (remaining == "0" or "rate limit" in message.lower()):
                    raise RateLimitError(err.code, message) from None
                if err.code >= 500 and attempt == 0:
                    time.sleep(2)
                    continue
                raise GitHubError(err.code, message[:300]) from None
            except urllib.error.URLError as err:
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise GitHubError(0, str(err.reason)) from None
        raise GitHubError(0, f"request failed: {url}")

    def json(self, path: str, params: dict | None = None):
        return json.loads(self._request(path, params))

    def text(self, path: str, accept: str) -> str:
        return self._request(path, accept=accept).decode("utf-8", "replace")


def parse_timestamp(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def list_merged_prs(gh: GitHub, owner: str, repo: str, days: int, max_candidates: int) -> list[dict]:
    """Merged PRs within the window, newest merge first."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    merged: list[dict] = []
    for page in range(1, MAX_LIST_PAGES + 1):
        batch = gh.json(
            f"/repos/{owner}/{repo}/pulls",
            {"state": "closed", "sort": "updated", "direction": "desc", "per_page": 100, "page": page},
        )
        if not batch:
            break
        for pr in batch:
            merged_at = pr.get("merged_at")
            if merged_at and parse_timestamp(merged_at) >= cutoff:
                merged.append(pr)
        if parse_timestamp(batch[-1]["updated_at"]) < cutoff or len(merged) >= max_candidates * 2:
            break
    merged.sort(key=lambda pr: pr["merged_at"], reverse=True)
    return merged[:max_candidates]


class LocalRepo:
    """A blobless bare clone used to check patches and read files at a commit."""

    def __init__(self, owner: str, repo: str, workdir: Path):
        self.url = f"https://github.com/{owner}/{repo}.git"
        self.path = workdir / "repo.git"

    def _git(self, *args: str, env: dict | None = None, check: bool = True, timeout: int = 600) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()[:300]}")
        return result

    def clone(self) -> None:
        result = subprocess.run(
            ["git", "clone", "--quiet", "--bare", "--filter=blob:none", self.url, str(self.path)],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if result.returncode != 0:
            raise RuntimeError(f"git clone {self.url} failed: {result.stderr.strip()[:300]}")

    def has_commit(self, sha: str) -> bool:
        return self._git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def ensure_commits(self, *shas: str) -> bool:
        missing = [sha for sha in shas if sha and not self.has_commit(sha)]
        if missing:
            self._git("fetch", "--quiet", "--filter=blob:none", "origin", *missing, check=False)
        return all(self.has_commit(sha) for sha in shas if sha)

    def first_parent(self, sha: str) -> str | None:
        result = self._git("rev-parse", "--verify", "--quiet", f"{sha}^1", check=False)
        return result.stdout.strip() or None

    def root_files(self, sha: str) -> set[str]:
        return set(self._git("ls-tree", "--name-only", sha).stdout.split("\n")) - {""}

    def show(self, sha: str, path: str) -> str | None:
        result = self._git("show", f"{sha}:{path}", check=False)
        return result.stdout if result.returncode == 0 else None

    def patches_apply(self, sha: str, patches: list[str]) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(prefix="raid-index-") as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
            self._git("read-tree", sha, env=env)
            for index, patch in enumerate(patches):
                patch_file = Path(tmp) / f"{index}.patch"
                patch_file.write_text(patch, encoding="utf-8")
                result = self._git("apply", "--cached", "--check", str(patch_file), env=env, check=False)
                if result.returncode != 0:
                    return False, result.stderr.strip()[:300]
        return True, ""


# ---------------------------------------------------------------------------
# Fail-on-Base / Pass-on-Merge gate
# ---------------------------------------------------------------------------


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def docker_run(image: str, mounts: list[tuple[Path, str]], command: list[str], env: dict | None = None) -> tuple[int | None, str]:
    name = f"raid-verify-{uuid.uuid4().hex[:12]}"
    args = ["docker", "run", "--rm", "--name", name, "--network", "none"]
    for host_path, target in mounts:
        args += ["-v", f"{host_path}:{target}:ro"]
    for key, value in (env or {}).items():
        args += ["-e", f"{key}={value}"]
    args += [image, *command]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True)
        return None, "timed out"
    return result.returncode, result.stdout + result.stderr


def verify_case(case_dir: Path) -> tuple[bool, str, str]:
    """Build the case image, then require Fail-on-Base and Pass-on-Merge."""
    tag = f"raid-verify-{case_dir.name.lower()}:{uuid.uuid4().hex[:8]}"
    tag = re.sub(r"[^a-z0-9_.:-]+", "-", tag)
    try:
        try:
            build = subprocess.run(
                ["docker", "build", "-t", tag, str(case_dir / "env")],
                capture_output=True,
                text=True,
                timeout=BUILD_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return False, "docker_build_failed", "docker build timed out"
        if build.returncode != 0:
            return False, "docker_build_failed", _tail(build.stdout + build.stderr)

        tests = (case_dir / "tests", "/tests")
        status, output = docker_run(tag, [tests], ["bash", "/tests/test.sh"])
        if status is None:
            return False, "verify_timeout", "base run timed out"
        if status == 0:
            return False, "passed_on_base", _tail(output)
        if status == 2:
            return False, "test_patch_did_not_apply", _tail(output)

        oracle = (case_dir / "oracle", "/oracle")
        status, output = docker_run(
            tag,
            [tests, oracle],
            ["bash", "-c", "bash /oracle/solve.sh && bash /tests/test.sh"],
            env={"MARGIN_ORACLE_DIR": "/oracle"},
        )
        if status is None:
            return False, "verify_timeout", "oracle run timed out"
        if status != 0:
            return False, "failed_on_oracle", _tail(output)
        return True, "", ""
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Harvest
# ---------------------------------------------------------------------------


class Discard(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def log(message: str) -> None:
    print(f"[raid] {message}", file=sys.stderr, flush=True)


def fetch_linked_issue(gh: GitHub, owner: str, repo: str, body: str | None) -> dict | None:
    for number in linked_issue_numbers(body, owner, repo):
        try:
            issue = gh.json(f"/repos/{owner}/{repo}/issues/{number}")
        except RateLimitError:
            raise
        except GitHubError:
            continue
        if "pull_request" not in issue:
            return issue
    return None


def inspect_pr(gh: GitHub, local: LocalRepo, args: argparse.Namespace, owner: str, repo: str, pr: dict) -> HarvestCase:
    number = pr["number"]
    base_sha = (pr.get("base") or {}).get("sha")
    merge_sha = pr.get("merge_commit_sha")
    if not base_sha or not merge_sha:
        raise Discard("missing_commits", "base.sha or merge_commit_sha is missing")
    try:
        diff_text = gh.text(f"/repos/{owner}/{repo}/pulls/{number}", "application/vnd.github.v3.diff")
    except RateLimitError:
        raise
    except GitHubError as err:
        raise Discard("diff_unavailable", str(err)) from None

    split = split_pr_diff(parse_unified_diff(diff_text))
    bounds = check_bounds(split)
    if bounds:
        raise Discard(*bounds)

    if not local.ensure_commits(base_sha, merge_sha):
        raise Discard("missing_commits", "could not fetch base or merge commit")
    patches = [split.test_patch, split.fix_patch]
    base_commit = None
    apply_error = ""
    for candidate in dict.fromkeys([local.first_parent(merge_sha), base_sha]):
        if not candidate:
            continue
        ok, apply_error = local.patches_apply(candidate, patches)
        if ok:
            base_commit = candidate
            break
    if base_commit is None:
        raise Discard("patch_does_not_apply", apply_error)

    for diff in split.fix_files + split.test_files:
        if diff.path.rsplit("/", 1)[-1] != "package.json":
            continue
        old_text = local.show(base_commit, diff.old_path) if diff.old_path else ""
        if old_text is None or package_json_dependency_change(old_text, diff):
            raise Discard("package_json_dependency_change", diff.path)

    root_files = local.root_files(base_commit)
    package_text = local.show(base_commit, "package.json") if "package.json" in root_files else None
    if package_text is None:
        raise Discard("no_root_package_json", "package.json is missing at the repo root")
    try:
        package_json = json.loads(package_text)
    except ValueError:
        raise Discard("no_root_package_json", "package.json is not valid JSON") from None
    if not isinstance(package_json, dict):
        raise Discard("no_root_package_json", "package.json is not an object")
    yarn_head = (local.show(base_commit, "yarn.lock") or "")[:4096] if "yarn.lock" in root_files else ""
    package_manager, detected_install = detect_package_manager(root_files, yarn_head)
    install_cmd = args.install_cmd or detected_install
    test_cmd = args.test_cmd or detect_test_command(package_manager, package_json, split.test_paths)

    issue = fetch_linked_issue(gh, owner, repo, pr.get("body"))
    return HarvestCase(
        case_id=case_id_for(owner, repo, number),
        owner=owner,
        repo=repo,
        number=number,
        title=pr.get("title") or "",
        url=pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{number}",
        merged_at=pr.get("merged_at") or "",
        base_commit=base_commit,
        merge_commit=merge_sha,
        prompt=build_prompt(pr.get("title") or "", pr.get("body"), owner, repo, issue),
        fix_patch=split.fix_patch,
        test_patch=split.test_patch,
        test_paths=list(dict.fromkeys(split.test_paths)),
        source_files=split.source_files,
        changed_lines=split.changed_lines,
        install_cmd=install_cmd,
        test_cmd=test_cmd,
        node_image=args.node_image,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Harvest merged TypeScript/Node PRs into a MarginLab suite for `margin run --sealed`.",
    )
    parser.add_argument("--repo", required=True, help="public GitHub repository as owner/repo")
    parser.add_argument("--out", required=True, help="suite directory to create")
    parser.add_argument("--limit", type=int, default=8, help="cases to keep (default 8)")
    parser.add_argument("--days", type=int, default=90, help="only PRs merged in the last N days (default 90)")
    parser.add_argument("--max-candidates", type=int, default=40, help="merged PRs to inspect at most (default 40)")
    parser.add_argument("--node-image", default="node:22-bookworm", help="case base image (default node:22-bookworm)")
    parser.add_argument("--install-cmd", default="", help="install command run at image build time (default: detected)")
    parser.add_argument("--test-cmd", default="", help="test command run by tests/test.sh (default: detected)")
    parser.add_argument("--skip-docker-verify", action="store_true", help="keep cases without the Docker oracle gate")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        parser.error("--repo must look like owner/repo")
    for name in ("limit", "days", "max_candidates"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    owner, repo = args.repo.split("/", 1)
    out = Path(args.out).expanduser().resolve()
    if (out / "suite.toml").exists() or (out / "cases").exists():
        log(f"{out} already holds a suite; choose an empty --out directory")
        return 2
    if not shutil.which("git"):
        log("git is required")
        return 2
    verify = not args.skip_docker_verify
    if verify:
        if not shutil.which("docker"):
            log("docker is required unless --skip-docker-verify is passed")
            return 2
        if subprocess.run(["docker", "version"], capture_output=True, text=True).returncode != 0:
            log("the Docker daemon is not reachable; start it or pass --skip-docker-verify")
            return 2

    token, token_source = resolve_token()
    log(f"GitHub auth: {token_source}")
    gh = GitHub(token)
    report: dict = {
        "tool": "tools/raid/raid_harvest.py",
        "repo": f"{owner}/{repo}",
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "parameters": {
            "limit": args.limit,
            "days": args.days,
            "max_candidates": args.max_candidates,
            "node_image": args.node_image,
            "install_cmd": args.install_cmd or None,
            "test_cmd": args.test_cmd or None,
        },
        "docker_verified": verify,
        "candidates_inspected": 0,
        "kept": [],
        "discarded": [],
        "discard_counts": {},
        "error": None,
    }
    out.mkdir(parents=True, exist_ok=True)
    cases_root = out / "cases"
    kept: list[HarvestCase] = []
    workdir = Path(tempfile.mkdtemp(prefix="raid-harvest-"))
    exit_code = 0
    try:
        prs = list_merged_prs(gh, owner, repo, args.days, args.max_candidates)
        log(f"{len(prs)} merged PRs in the last {args.days} days to inspect")
        local = LocalRepo(owner, repo, workdir)
        if prs:
            log(f"cloning {local.url} (blobless)")
            local.clone()
        for pr in prs:
            if len(kept) >= args.limit:
                break
            report["candidates_inspected"] += 1
            number = pr["number"]
            entry = {"pr": number, "title": pr.get("title") or "", "url": pr.get("html_url") or ""}
            try:
                case = inspect_pr(gh, local, args, owner, repo, pr)
                case_dir = write_case(cases_root, case)
                if verify:
                    log(f"PR #{number}: verifying in Docker")
                    ok, reason, detail = verify_case(case_dir)
                    if not ok:
                        shutil.rmtree(case_dir, ignore_errors=True)
                        raise Discard(reason, detail)
            except Discard as discard:
                entry.update(reason=discard.reason, detail=discard.detail)
                report["discarded"].append(entry)
                counts = report["discard_counts"]
                counts[discard.reason] = counts.get(discard.reason, 0) + 1
                log(f"PR #{number}: discarded ({discard.reason})")
                continue
            kept.append(case)
            report["kept"].append(dict(case.report(), docker_verified=verify))
            log(f"PR #{number}: kept as {case.case_id}")
    except RateLimitError as err:
        report["error"] = str(err)
        log(f"stopped: {err}")
        exit_code = 1
    except (GitHubError, RuntimeError, subprocess.SubprocessError) as err:
        report["error"] = str(err)
        log(f"stopped: {err}")
        exit_code = 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if kept:
        state = "Fail-on-Base / Pass-on-Merge verified" if verify else "NOT Docker-verified (--skip-docker-verify)"
        description = (
            f"{len(kept)} merged PRs from {owner}/{repo} harvested by tools/raid on "
            f"{report['generated_at'][:10]}; {state}."
        )
        (out / "suite.toml").write_text(
            render_suite_toml(f"{repo}-raid", description, [c.case_id for c in kept]),
            encoding="utf-8",
        )
    else:
        exit_code = exit_code or 1
        if cases_root.is_dir() and not any(cases_root.iterdir()):
            cases_root.rmdir()
        log("no case was kept, so suite.toml was not written")
    (out / "harvest_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    log(
        f"kept {len(kept)} of {report['candidates_inspected']} inspected; "
        f"report at {out / 'harvest_report.json'}"
    )
    print(out)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
