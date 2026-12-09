"""Unit tests for raid_harvest.py. Standard library only; no network or Docker.

Run with: python3 -m unittest discover -s tools/raid -v
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import raid_harvest as rh  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILER_GO = REPO_ROOT / "cli" / "internal" / "compiler" / "compiler.go"
VALIDATE_GO = REPO_ROOT / "runner" / "runner-core" / "runbundle" / "validate.go"
EXECUTOR_GO = REPO_ROOT / "runner" / "runner-local" / "localexecutor" / "executor.go"

SHA_PATTERN = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")

PR_DIFF = """\
diff --git a/src/client.ts b/src/client.ts
index 1111111..2222222 100644
--- a/src/client.ts
+++ b/src/client.ts
@@ -1,3 +1,3 @@
 export class Client {
-  timeout = 1000;
+  timeout = 5000;
 }
diff --git a/src/__tests__/client.test.ts b/src/__tests__/client.test.ts
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/__tests__/client.test.ts
@@ -0,0 +1,2 @@
+import { Client } from "../client";
+test("timeout", () => expect(new Client().timeout).toBe(5000));
diff --git a/src/__tests__/__snapshots__/client.test.ts.snap b/src/__tests__/__snapshots__/client.test.ts.snap
index 4444444..5555555 100644
--- a/src/__tests__/__snapshots__/client.test.ts.snap
+++ b/src/__tests__/__snapshots__/client.test.ts.snap
@@ -1 +1 @@
-exports[`timeout 1`] = `1000`;
+exports[`timeout 1`] = `5000`;
diff --git a/test/fixtures/user.json b/test/fixtures/user.json
index 6666666..7777777 100644
--- a/test/fixtures/user.json
+++ b/test/fixtures/user.json
@@ -1 +1 @@
-{"id": 1}
+{"id": 2}
diff --git a/package-lock.json b/package-lock.json
index 8888888..9999999 100644
--- a/package-lock.json
+++ b/package-lock.json
@@ -1,3 +1,3 @@
 {
-  "version": "1.0.0"
+  "version": "1.0.1"
 }
diff --git a/CHANGELOG.md b/CHANGELOG.md
index aaaaaaa..bbbbbbb 100644
--- a/CHANGELOG.md
+++ b/CHANGELOG.md
@@ -1 +1,2 @@
+## 1.0.1
 # Changelog
diff --git a/docs/guide.md b/docs/guide.md
index ccccccc..ddddddd 100644
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -1 +1 @@
-Timeout is 1s.
+Timeout is 5s.
diff --git a/package.json b/package.json
index eeeeeee..fffffff 100644
--- a/package.json
+++ b/package.json
@@ -2,6 +2,6 @@
   "name": "client",
   "scripts": {
-    "test": "jest"
+    "test": "jest --ci"
   },
   "devDependencies": {
     "jest": "^29.0.0"
"""

BASE_PACKAGE_JSON = """\
{
  "name": "client",
  "scripts": {
    "test": "jest"
  },
  "devDependencies": {
    "jest": "^29.0.0"
  }
}
"""

DEPENDENCY_DIFF = """\
diff --git a/package.json b/package.json
--- a/package.json
+++ b/package.json
@@ -6,4 +6,5 @@
   "devDependencies": {
-    "jest": "^29.0.0"
+    "jest": "^29.0.0",
+    "nock": "^13.0.0"
   }
 }
"""

PR_BODY = """\
<!-- Thanks for contributing! Describe your change below. -->
Requests to the SSO endpoint time out after one second. Fixes #123.
Follow-up to workos/workos-node#45 and https://github.com/workos/workos-node/pull/99.
The fix landed in abc1234def and [this commit](https://github.com/workos/workos-node/commit/0123456789abcdef0123456789abcdef01234567).
See https://github.com/other/project/compare/main...dev for context.
Docs: https://workos.com/docs/sso

```diff
-  timeout = 1000;
+  timeout = 5000;
```

```ts
const client = new Client(); // reproduction
```

- [x] I added tests
Merge pull request #12 from someone/fix-timeout
Co-authored-by: Someone <someone@example.com>
"""


def split_fixture() -> rh.SplitResult:
    return rh.split_pr_diff(rh.parse_unified_diff(PR_DIFF))


def make_diff(path: str, old_path: str | None = None, adds: int = 1, binary: bool = False) -> rh.FileDiff:
    old = path if old_path is None else old_path
    text = f"diff --git a/{old} b/{path}\n--- a/{old}\n+++ b/{path}\n@@ -1 +1,{adds} @@\n"
    text += "".join(f"+line {i}\n" for i in range(adds))
    return rh.FileDiff(old_path=old, new_path=path, text=text, binary=binary, additions=adds)


class DiffSplittingTest(unittest.TestCase):
    def test_splits_source_and_test_hunks(self):
        split = split_fixture()
        self.assertEqual([f.path for f in split.fix_files], ["src/client.ts", "package.json"])
        self.assertEqual(
            split.test_paths,
            [
                "src/__tests__/client.test.ts",
                "src/__tests__/__snapshots__/client.test.ts.snap",
                "test/fixtures/user.json",
            ],
        )
        self.assertEqual(split.source_files, ["src/client.ts"])
        self.assertIn("timeout = 5000", split.fix_patch)
        self.assertNotIn("client.test.ts", split.fix_patch)
        self.assertIn("toBe(5000)", split.test_patch)
        self.assertNotIn("src/client.ts b/src/client.ts", split.test_patch)
        self.assertIsNone(rh.check_bounds(split))

    def test_excludes_lockfiles_docs_and_changelogs(self):
        split = split_fixture()
        self.assertEqual(split.lockfiles, ["package-lock.json"])
        self.assertEqual(split.excluded_docs, ["CHANGELOG.md", "docs/guide.md"])
        for patch in (split.fix_patch, split.test_patch):
            self.assertNotIn("package-lock.json", patch)
            self.assertNotIn("CHANGELOG.md", patch)
            self.assertNotIn("docs/guide.md", patch)
        # 13 changed lines: the lockfile's 2 do not count toward the 400-line bound.
        self.assertEqual(split.changed_lines, 13)
        for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "a/b/yarn.lock"):
            self.assertTrue(rh.is_lockfile(name), name)
        self.assertFalse(rh.is_lockfile("src/lock.ts"))

    def test_classifies_test_paths(self):
        for path in (
            "src/a.test.ts",
            "src/a.spec.tsx",
            "lib/__tests__/helper.js",
            "test/unit/a.mjs",
            "packages/x/tests/fixtures/data.json",
            "src/__snapshots__/a.test.ts.snap",
        ):
            self.assertTrue(rh.is_test_path(path), path)
        for path in ("src/test-utils.ts", "src/latest.ts", "testing.md", "src/contest/a.ts"):
            self.assertFalse(rh.is_test_path(path), path)
        self.assertTrue(rh.is_source_path("src/index.cts"))
        self.assertFalse(rh.is_source_path("src/index.test.ts"))

    def test_rejects_package_json_dependency_changes(self):
        dependency_diff = rh.parse_unified_diff(DEPENDENCY_DIFF)[0]
        self.assertTrue(rh.package_json_dependency_change(BASE_PACKAGE_JSON, dependency_diff))
        scripts_diff = next(f for f in split_fixture().fix_files if f.path == "package.json")
        self.assertFalse(rh.package_json_dependency_change(BASE_PACKAGE_JSON, scripts_diff))
        new_package = rh.parse_unified_diff(
            "diff --git a/pkg/package.json b/pkg/package.json\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/pkg/package.json\n@@ -0,0 +1,3 @@\n"
            '+{\n+  "dependencies": {"left-pad": "1.0.0"}\n+}\n'
        )[0]
        self.assertIsNone(new_package.old_path)
        self.assertTrue(rh.package_json_dependency_change("", new_package))
        self.assertEqual(
            rh.apply_file_diff(BASE_PACKAGE_JSON, dependency_diff).count('"nock"'),
            1,
        )

    def test_bounds(self):
        source = [make_diff(f"src/f{i}.ts") for i in range(9)]
        tests = [make_diff(f"src/f{i}.test.ts") for i in range(7)]
        cases = [
            (source[:1], "no_test_change"),
            (tests[:1], "no_source_change"),
            (source + tests[:1], "too_many_source_files"),
            (source[:1] + tests, "too_many_test_files"),
            ([make_diff("src/big.ts", adds=401), tests[0]], "too_many_changed_lines"),
            ([source[0], make_diff("test/logo.png", binary=True)], "binary_diff"),
        ]
        for files, reason in cases:
            bounds = rh.check_bounds(rh.split_pr_diff(files))
            self.assertIsNotNone(bounds, reason)
            self.assertEqual(bounds[0], reason)
        self.assertIsNone(rh.check_bounds(rh.split_pr_diff(source[:8] + tests[:6])))

    def test_parses_renames_and_deletions(self):
        diff = (
            "diff --git a/src/old.ts b/src/new.ts\nsimilarity index 100%\n"
            "rename from src/old.ts\nrename to src/new.ts\n"
            "diff --git a/test/gone.test.ts b/test/gone.test.ts\ndeleted file mode 100644\n"
            "--- a/test/gone.test.ts\n+++ /dev/null\n@@ -1 +0,0 @@\n-test('x')\n"
        )
        renamed, deleted = rh.parse_unified_diff(diff)
        self.assertEqual((renamed.old_path, renamed.new_path), ("src/old.ts", "src/new.ts"))
        self.assertEqual((deleted.old_path, deleted.new_path), ("test/gone.test.ts", None))
        self.assertEqual(deleted.deletions, 1)


class PromptSanitizationTest(unittest.TestCase):
    def test_strips_shas_and_pr_urls(self):
        cleaned = rh.sanitize_text(PR_BODY, "workos", "workos-node")
        self.assertIsNone(SHA_PATTERN.search(cleaned), cleaned)
        for leak in ("/pull/", "/commit/", "/compare/", "#123", "#45", "#12", "abc1234def"):
            self.assertNotIn(leak, cleaned)
        self.assertIn("https://workos.com/docs/sso", cleaned)
        self.assertIn("time out after one second", cleaned)

    def test_strips_diff_blocks_and_merge_references(self):
        cleaned = rh.sanitize_text(PR_BODY, "workos", "workos-node")
        self.assertNotIn("timeout = 5000", cleaned)
        self.assertNotIn("```diff", cleaned)
        self.assertIn("const client = new Client(); // reproduction", cleaned)
        for leak in ("Merge pull request", "Co-authored-by", "Thanks for contributing", "[x]", "Fixes"):
            self.assertNotIn(leak, cleaned)

    def test_build_prompt_adds_issue_and_neutral_instruction(self):
        issue = {"title": "SSO requests time out (#7)", "body": "Closes #7. Seen on deadbeef1234."}
        prompt = rh.build_prompt("Raise the SSO timeout (#99)", PR_BODY, "workos", "workos-node", issue)
        self.assertTrue(prompt.startswith("# Raise the SSO timeout\n"))
        self.assertIn("## Related issue: SSO requests time out", prompt)
        self.assertNotIn("#99", prompt)
        self.assertNotIn("deadbeef1234", prompt)
        self.assertTrue(prompt.rstrip().endswith(rh.AGENT_INSTRUCTION))
        self.assertIn("offline", rh.AGENT_INSTRUCTION)

    def test_linked_issue_numbers_stay_in_repo(self):
        body = (
            "Fixes #12, closes workos/workos-node#13 and resolves "
            "https://github.com/workos/workos-node/issues/14; fixes other/repo#15"
        )
        self.assertEqual(rh.linked_issue_numbers(body, "workos", "workos-node"), [12, 13, 14])


class DetectionTest(unittest.TestCase):
    def test_package_manager_from_lockfile(self):
        self.assertEqual(
            rh.detect_package_manager({"pnpm-lock.yaml", "package.json"}),
            ("pnpm", "corepack enable && pnpm install --frozen-lockfile"),
        )
        self.assertEqual(
            rh.detect_package_manager({"yarn.lock"}, "__metadata:\n  version: 8\n"),
            ("yarn", "corepack enable && yarn install --immutable"),
        )
        self.assertEqual(
            rh.detect_package_manager({"yarn.lock"}, "# THIS IS AN AUTOGENERATED FILE.\n# yarn lockfile v1\n"),
            ("yarn", "corepack enable && yarn install --frozen-lockfile"),
        )
        self.assertEqual(rh.detect_package_manager({"package-lock.json"}), ("npm", "npm ci"))
        self.assertEqual(rh.detect_package_manager({"package.json"}), ("npm", "npm install"))

    def test_test_runner_and_targeted_command(self):
        tests = ["src/a.test.ts", "test/fixtures/x.json", "src/__snapshots__/a.test.ts.snap"]
        vitest = {"scripts": {"test": "vitest"}, "devDependencies": {"vitest": "^2.0.0"}}
        self.assertEqual(rh.detect_test_command("pnpm", vitest, tests), "pnpm exec vitest run src/a.test.ts")
        self.assertEqual(rh.detect_test_command("npm", vitest, tests), "npx --no-install vitest run src/a.test.ts")
        jest = {"devDependencies": {"jest": "^29.0.0"}}
        self.assertEqual(
            rh.detect_test_command("yarn", jest, ["src/__tests__/a b.ts"]),
            "yarn jest 'src/__tests__/a b.ts'",
        )
        node = {"scripts": {"test": "node --test test/"}}
        self.assertEqual(rh.detect_test_command("npm", node, ["test/client.js"]), "node --test test/client.js")
        self.assertEqual(rh.detect_test_command("npm", {"scripts": {"test": "mocha"}}, tests), "npm test")
        self.assertEqual(rh.detect_test_command("npm", vitest, ["test/fixtures/x.json"]), "npm test")

    def test_script_runner_wins_over_dependencies(self):
        package_json = {"scripts": {"test": "jest --coverage"}, "devDependencies": {"vitest": "1", "jest": "29"}}
        self.assertEqual(rh.detect_test_runner(package_json), "jest")
        self.assertEqual(rh.detect_test_runner({"devDependencies": {"vitest": "1"}}), "vitest")
        self.assertEqual(rh.detect_test_runner({}), "")


class SuiteSchemaTest(unittest.TestCase):
    """Check generated suites against the contract in cli/internal/compiler."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="raid-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_case(self, **overrides) -> rh.HarvestCase:
        split = split_fixture()
        fields = dict(
            case_id=rh.case_id_for("workos", "workos-node", 101),
            owner="workos",
            repo="workos-node",
            number=101,
            title='Raise the "SSO" timeout',
            url="https://github.com/workos/workos-node/pull/101",
            merged_at="2026-12-01T00:00:00Z",
            base_commit="a" * 40,
            merge_commit="b" * 40,
            prompt=rh.build_prompt("Raise the SSO timeout", PR_BODY, "workos", "workos-node"),
            fix_patch=split.fix_patch,
            test_patch=split.test_patch,
            test_paths=split.test_paths,
            source_files=split.source_files,
            changed_lines=split.changed_lines,
            install_cmd="npm ci",
            test_cmd="npx --no-install jest src/__tests__/client.test.ts",
            node_image="node:22-bookworm",
        )
        fields.update(overrides)
        return rh.HarvestCase(**fields)

    def write_suite(self, cases: list[rh.HarvestCase]) -> Path:
        suite = self.tmp / "suite"
        for case in cases:
            rh.write_case(suite / "cases", case)
        (suite / "suite.toml").write_text(
            rh.render_suite_toml("workos-node-raid", "test suite", [c.case_id for c in cases]),
            encoding="utf-8",
        )
        return suite

    def test_compiler_contract_is_unchanged(self):
        """The layout below is what compiler.go, validate.go and executor.go expect."""
        if not COMPILER_GO.exists():
            self.skipTest("cli/internal/compiler is not next to tools/raid")
        compiler = COMPILER_GO.read_text(encoding="utf-8")
        for pattern in (
            r'casePromptFile\s*=\s*"prompt\.md"',
            r'caseOracleDir\s*=\s*"oracle"',
            r'caseOracleSolveScript\s*=\s*"solve\.sh"',
            r'filepath\.Join\(caseDir, "tests"\)',
            r'filepath\.Join\(testsDir, "test\.sh"\)',
            r'filepath\.Join\(caseDir, "env"\)',
            r'filepath\.Join\(envDir, "Dockerfile"\)',
            r'TestCommand:\s*\[\]string\{"bash", "-c", "tests/test\.sh"\}',
            r'kind must be %q", suiteTomlPath, "test_suite"',
            r'kind must be %q", caseTomlPath, "test_case"',
            r'name %q must match directory name %q',
        ):
            self.assertRegex(compiler, pattern)
        validate = VALIDATE_GO.read_text(encoding="utf-8")
        self.assertIn("image must be pinned by digest", validate)
        self.assertIn("test_timeout_seconds must be > 0", validate)
        executor = EXECUTOR_GO.read_text(encoding="utf-8")
        self.assertRegex(executor, r'defaultTestAssetsDirName\s*=\s*"tests"')
        self.assertRegex(executor, r'oracleEnvOracleDir\s*=\s*"MARGIN_ORACLE_DIR"')
        self.assertRegex(executor, r"testExitCodePass\s*=\s*0")
        self.assertRegex(executor, r"testExitCodeFail\s*=\s*1")
        self.assertRegex(executor, r"testExitCodeInfra\s*=\s*2")

    def test_generated_suite_matches_compiler_schema(self):
        case = self.make_case()
        suite = self.write_suite([case])
        suite_cfg = load_toml(suite / "suite.toml")
        self.assertEqual(suite_cfg["kind"], "test_suite")
        self.assertEqual(suite_cfg["cases"], [case.case_id])
        self.assertNotIn("version", suite_cfg)
        self.assertNotIn("base_version", suite_cfg)

        case_dir = suite / "cases" / case.case_id
        cfg = load_toml(case_dir / "case.toml")
        self.assertEqual(cfg["kind"], "test_case")
        self.assertEqual(cfg["name"], case_dir.name)
        self.assertEqual(cfg["description"], 'workos/workos-node PR #101: Raise the "SSO" timeout')
        self.assertNotIn("image", cfg)  # env/Dockerfile is used; a bare image must be digest-pinned
        self.assertNotIn("version", cfg)
        self.assertEqual(cfg["agent_cwd"], "/app")
        # Test assets land in <test_cwd>/tests, which must stay outside the repo.
        self.assertEqual(cfg["test_cwd"], "/")
        self.assertGreater(cfg["test_timeout_seconds"], 0)

        self.assertTrue((case_dir / "prompt.md").read_text(encoding="utf-8").strip())
        self.assertTrue((case_dir / "env" / "Dockerfile").is_file())
        self.assertEqual(sorted(p.name for p in (case_dir / "env").iterdir()), ["Dockerfile"])
        for script in (case_dir / "tests" / "test.sh", case_dir / "oracle" / "solve.sh"):
            self.assertTrue(script.is_file())
            self.assertTrue(os.access(script, os.X_OK), script)
            if shutil.which("bash"):
                subprocess.run(["bash", "-n", str(script)], check=True)
        self.assertEqual((case_dir / "tests" / "test.patch").read_text(encoding="utf-8"), case.test_patch)
        self.assertEqual((case_dir / "oracle" / "fix.patch").read_text(encoding="utf-8"), case.fix_patch)

    def test_generated_files_do_not_leak_the_fix(self):
        case = self.make_case()
        case_dir = self.write_suite([case]) / "cases" / case.case_id
        prompt = (case_dir / "prompt.md").read_text(encoding="utf-8")
        self.assertNotIn("timeout = 5000", prompt)
        self.assertIsNone(SHA_PATTERN.search(prompt))
        self.assertNotIn("/pull/", prompt)
        dockerfile = (case_dir / "env" / "Dockerfile").read_text(encoding="utf-8")
        self.assertTrue(dockerfile.startswith("# Generated") and "\nFROM node:22-bookworm\n" in dockerfile)
        self.assertIn(f"git fetch -q --no-tags origin {case.base_commit}", dockerfile)
        self.assertIn("git remote remove origin", dockerfile)
        self.assertNotIn(case.merge_commit, dockerfile)
        self.assertNotRegex(dockerfile, r"(?m)^\s*(COPY|ADD)\b")
        self.assertIn("RUN npm ci", dockerfile)
        test_script = (case_dir / "tests" / "test.sh").read_text(encoding="utf-8")
        self.assertIn('git apply --whitespace=nowarn "$TESTS_DIR/test.patch"', test_script)
        self.assertEqual(test_script.count("exit 2"), 1)

    def test_generated_test_script_grades_base_and_fix(self):
        """Run the generated test.sh and solve.sh against a local repository."""
        if not shutil.which("git") or not shutil.which("bash"):
            self.skipTest("git and bash are required")
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        git = lambda *args: subprocess.run(  # noqa: E731
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout
        git("init", "-q")
        git("config", "user.email", "raid@example.invalid")
        git("config", "user.name", "raid")
        (repo / "src" / "client.ts").write_text("export const timeout = 1000;\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD").strip()

        (repo / "src" / "client.ts").write_text("export const timeout = 5000;\n", encoding="utf-8")
        fix_patch = git("diff")
        git("checkout", "-q", "--", ".")
        (repo / "src" / "__tests__").mkdir()
        (repo / "src" / "__tests__" / "client.test.ts").write_text("expect(timeout).toBe(5000);\n", encoding="utf-8")
        git("add", "-A")
        test_patch = git("diff", "--cached")
        git("reset", "-q", "--hard", base)

        original_repo_dir = rh.REPO_DIR
        rh.REPO_DIR = str(repo)
        self.addCleanup(setattr, rh, "REPO_DIR", original_repo_dir)
        case = self.make_case(
            base_commit=base,
            fix_patch=fix_patch,
            test_patch=test_patch,
            test_paths=["src/__tests__/client.test.ts"],
            test_cmd="grep -q 'timeout = 5000' src/client.ts && test -f src/__tests__/client.test.ts",
        )
        case_dir = self.write_suite([case]) / "cases" / case.case_id
        test_sh = case_dir / "tests" / "test.sh"
        run_tests = lambda: subprocess.run(["bash", str(test_sh)], capture_output=True, text=True).returncode  # noqa: E731

        self.assertEqual(run_tests(), 1)  # Fail-on-Base
        # An agent edit to the graded test file is undone before the tests run.
        (repo / "src" / "__tests__" / "client.test.ts").write_text("tampered\n", encoding="utf-8")
        solve = subprocess.run(
            ["bash", str(case_dir / "oracle" / "solve.sh")],
            capture_output=True,
            text=True,
            env=dict(os.environ, MARGIN_ORACLE_DIR=str(case_dir / "oracle")),
        )
        self.assertEqual(solve.returncode, 0, solve.stderr)
        self.assertEqual(run_tests(), 0)  # Pass-on-Merge
        self.assertEqual(
            (repo / "src" / "__tests__" / "client.test.ts").read_text(encoding="utf-8"),
            "expect(timeout).toBe(5000);\n",
        )
        (case_dir / "tests" / "test.patch").write_text("not a patch\n", encoding="utf-8")
        self.assertEqual(run_tests(), 2)  # only a test.patch that will not apply exits 2


def load_toml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)
    # Python 3.10 fallback for the flat files raid_harvest.py writes.
    data: dict = {}
    for key, value in re.findall(r'(?m)^(\w+) = ("(?:[^"\\]|\\.)*"|\d+)$', text):
        data[key] = int(value) if value.isdigit() else value[1:-1].encode().decode("unicode_escape")
    array = re.search(r"(?ms)^cases = \[(.*?)^\]", text)
    if array:
        data["cases"] = re.findall(r'"((?:[^"\\]|\\.)*)"', array.group(1))
    return data


if __name__ == "__main__":
    unittest.main()
