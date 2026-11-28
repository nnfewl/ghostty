"""Exercise the release scripts without network access or GitHub mutations."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "repos/ghostty-org/ghostty"
MAIN_SHA = "a" * 40
STABLE_SHA = "b" * 40

FAKE_GH = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
fixture_path = Path(os.environ["PIPELINE_FIXTURE"])
fixture = json.loads(fixture_path.read_text())
with Path(os.environ["PIPELINE_CALLS"]).open("a") as log:
    log.write(json.dumps(args) + "\n")

if args[0] == "api":
    endpoint = next(a for a in args[1:] if a.startswith("repos/"))
    key = "api " + endpoint
else:
    key = " ".join(args[:2])

if key in fixture.get("errors", []):
    print("simulated GitHub API failure", file=sys.stderr)
    sys.exit(1)
if key in fixture.get("responses", {}):
    print(fixture["responses"][key])
elif key == "issue list":
    print(fixture.get("issue_number", ""))
elif key == "issue create":
    fixture["issue_number"] = "5"
    fixture_path.write_text(json.dumps(fixture))
    print("https://example.test/issues/5")
elif key == "label create":
    pass
else:
    print("unexpected gh call: " + repr(args), file=sys.stderr)
    sys.exit(2)
'''


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        binary_dir = self.directory / "bin"
        binary_dir.mkdir()
        gh = binary_dir / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.fixture_path = self.directory / "fixture.json"
        self.calls_path = self.directory / "calls.jsonl"
        self.output_path = self.directory / "output"
        self.summary_path = self.directory / "summary"
        self.env = {
            **os.environ,
            "PATH": f"{binary_dir}:{os.environ['PATH']}",
            "PIPELINE_FIXTURE": str(self.fixture_path),
            "PIPELINE_CALLS": str(self.calls_path),
            "GITHUB_OUTPUT": str(self.output_path),
            "GITHUB_STEP_SUMMARY": str(self.summary_path),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.fixture = {"responses": {}, "errors": []}

    def save_fixture(self):
        self.fixture_path.write_text(json.dumps(self.fixture))

    def run_script(self, name, *args, cwd=None, env=None):
        self.output_path.write_text("")
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / name), *args],
            cwd=cwd or ROOT,
            env={**self.env, **(env or {})},
            text=True,
            capture_output=True,
            timeout=30,
        )

    def outputs(self):
        return dict(line.split("=", 1) for line in self.output_path.read_text().splitlines())

    def calls(self):
        return [json.loads(line) for line in self.calls_path.read_text().splitlines()]


class DetectTests(ScriptTest):
    def setUp(self):
        super().setUp()
        # No branch-list endpoint exists here: v1.4.0 has no 1.4.x branch.
        self.fixture["responses"] = {
            f"api {UPSTREAM}/commits/main": MAIN_SHA,
            f"api {UPSTREAM}/tags": "v1.3.1\nv1.4.0",
            f"api {UPSTREAM}/commits/v1.4.0": STABLE_SHA,
            "release list": "stable-1.3.1-2026-05-21-332b2ae",
        }

    def detect(self):
        self.save_fixture()
        return self.run_script("detect-upstream.sh")

    def test_new_stable_uses_tag_commit_without_release_branch(self):
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.outputs()
        self.assertEqual(output["stable_tag"], "v1.4.0")
        self.assertEqual(output["stable_version"], "1.4.0")
        self.assertEqual(output["stable_full_sha"], STABLE_SHA)
        self.assertEqual(output["build_stable"], "true")
        self.assertEqual(output["build_main"], "true")

    def test_existing_stable_version_and_commit_are_skipped(self):
        self.fixture["responses"]["release list"] += "\nstable-1.4.0-2026-11-01-bbbbbbb"
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["build_stable"], "false")

    def test_new_version_is_built_even_if_another_version_has_same_commit(self):
        self.fixture["responses"]["release list"] = "stable-1.3.1-2026-11-01-bbbbbbb"
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["build_stable"], "true")

    def test_version_sort_is_numeric(self):
        self.fixture["responses"][f"api {UPSTREAM}/tags"] = "v1.9.0\nv1.10.0\nv1.4.0"
        self.fixture["responses"][f"api {UPSTREAM}/commits/v1.10.0"] = STABLE_SHA
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["stable_tag"], "v1.10.0")

    def test_main_docs_only_change_does_not_suppress_new_stable(self):
        self.fixture["responses"]["release list"] += "\nmain-2026-11-01-ccccccc"
        self.fixture["responses"][f"api {UPSTREAM}/compare/ccccccc...{MAIN_SHA}"] = "README.md\ndocs/a.md"
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["build_main"], "false")
        self.assertEqual(self.outputs()["build_stable"], "true")

    def test_failed_comparison_does_not_silently_skip_main(self):
        self.fixture["responses"]["release list"] += "\nmain-2026-11-01-ccccccc"
        self.fixture["errors"] = [f"api {UPSTREAM}/compare/ccccccc...{MAIN_SHA}"]
        result = self.detect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["build_main"], "true")
        self.assertIn("::warning::", result.stderr)

    def test_release_list_or_tag_lookup_failure_stops_detection(self):
        for endpoint in ["release list", f"api {UPSTREAM}/commits/v1.4.0"]:
            with self.subTest(endpoint=endpoint):
                self.fixture["errors"] = [endpoint]
                result = self.detect()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.outputs(), {})

    def test_missing_release_tags_stops_detection(self):
        self.fixture["responses"][f"api {UPSTREAM}/tags"] = ""
        result = self.detect()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no vX.Y.Z tag", result.stderr)


class RebaseTests(ScriptTest):
    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.work, env=self.env,
            check=True, text=True, capture_output=True,
        ).stdout.strip()

    def setUp(self):
        super().setUp()
        self.work = self.directory / "work"
        self.work.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.test")
        (self.work / ".gitignore").write_text("shared\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        self.git("tag", "v1.3.1")
        (self.work / ".gitignore").write_text("shared\n/sprite_face_test*\n")
        self.git("commit", "-am", "upstream ignore")
        self.git("tag", "-a", "v1.4.0", "-m", "annotated release")
        self.target_sha = self.git("rev-parse", "HEAD")
        for branch in ["twemoji-emoji-main", "twemoji-sbix-main", "twemoji-emoji-stable"]:
            self.git("branch", branch)
        self.git("checkout", "-b", "twemoji-sbix-stable", "v1.3.1")
        (self.work / ".gitignore").write_text("shared\nApple Color TwEmoji.ttc\n")
        self.git("commit", "-am", "sbix ignore")
        self.git("checkout", "main")
        self.remote = self.directory / "remote.git"
        self.git("init", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "--all", "origin")
        self.git("push", "--tags", "origin")
        self.save_fixture()

    def rebase(self, **flags):
        return self.run_script("rebase-dev-branches.sh", "1.4.0", cwd=self.work,
                               env={"BUILD_MAIN": "true", "BUILD_STABLE": "true", **flags})

    def test_conflict_is_reported_once_and_healthy_channel_continues(self):
        for attempt in range(2):
            result = self.rebase()
            self.assertEqual(result.returncode, 0, result.stderr)
            output = self.outputs()
            self.assertEqual(output["has_failures"], "true")
            self.assertEqual(output["sbix_stable_ok"], "false")
            self.assertEqual(output["emoji_stable_ok"], "true")
            self.assertEqual(output["emoji_main_ok"], "true")
            self.assertEqual(output["sbix_main_ok"], "true")
            self.assertIn("::error::", result.stdout)
            self.assertEqual(self.git("status", "--porcelain"), "")
        creations = [c for c in self.calls() if c[:2] == ["issue", "create"]]
        self.assertEqual(len(creations), 1)
        body = creations[0][creations[0].index("--body") + 1]
        self.assertIn("CONFLICT (content): Merge conflict in .gitignore", body)
        self.assertNotIn(["issue", "comment"], [c[:2] for c in self.calls()])
        self.assertIn("Failed (see log", self.summary_path.read_text())

    def test_unrequested_stable_channel_does_not_rebase_or_notify(self):
        self.git("update-ref", "-d", "refs/remotes/origin/twemoji-sbix-stable")
        result = self.rebase(BUILD_STABLE="false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["has_failures"], "false")
        self.assertEqual(self.outputs()["emoji_main_ok"], "true")
        self.assertFalse(self.calls_path.exists())

    def test_annotated_release_tag_is_recognized_as_current(self):
        # Both requested main branches point at the same commit as the tag;
        # the stable emoji branch checks the annotated tag directly.
        self.git("update-ref", "refs/remotes/origin/twemoji-sbix-stable", self.target_sha)
        result = self.rebase(BUILD_MAIN="false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("twemoji-emoji-stable is already based on v1.4.0", result.stdout)
        self.assertEqual(self.outputs()["has_failures"], "false")
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_clean_rebase_is_pushed_onto_release_commit(self):
        self.git("checkout", "-B", "twemoji-sbix-stable", "v1.3.1")
        (self.work / "sbix.txt").write_text("font patch\n")
        self.git("add", ".")
        self.git("commit", "-m", "nonconflicting sbix patch")
        self.git("push", "--force", "origin", "twemoji-sbix-stable")
        result = self.rebase(BUILD_MAIN="false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["has_failures"], "false")
        self.assertEqual(self.outputs()["sbix_stable_ok"], "true")
        self.assertEqual(self.git("merge-base", "v1.4.0", "origin/twemoji-sbix-stable"), self.target_sha)
        self.assertEqual(self.git("show", "origin/twemoji-sbix-stable:sbix.txt"), "font patch")

    def test_missing_branch_is_reported_as_a_failure(self):
        self.git("update-ref", "-d", "refs/remotes/origin/twemoji-sbix-stable")
        result = self.rebase(BUILD_MAIN="false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["has_failures"], "true")
        self.assertIn("No common ancestor", result.stdout)


if __name__ == "__main__":
    unittest.main()
