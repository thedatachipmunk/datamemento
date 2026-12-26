"""Adversarial regression tests for the DataMemento pre-commit checker."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "precommit_check.py"
NOREPLY = "test@users.noreply.github.com"
SYNTHETIC_VALUE = "SyntheticRegressionValue98765"


class PrecommitRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.repo = Path(self.temp_dir.name)
        self.env = os.environ.copy()
        for key in tuple(self.env):
            if key.startswith("GIT_"):
                self.env.pop(key)
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic Test Author")
        self.git("config", "user.email", NOREPLY)
        (self.repo / "scripts").mkdir()
        shutil.copyfile(CHECKER, self.repo / "scripts" / "precommit_check.py")
        self.write("tracked.txt", b"Safe baseline\n")
        self.git("add", "--all")
        self.git("commit", "-q", "-m", "Synthetic baseline")

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )

    def write(self, path: str, data: bytes) -> None:
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)

    def stage(self, path: str, data: bytes) -> None:
        self.write(path, data)
        self.git("add", "-f", "--", path)

    def run_checker(
        self, *args: str, stdin: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "scripts/precommit_check.py", *args],
            cwd=self.repo,
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def assert_rejected(self, *args: str, stdin: str = "") -> str:
        result = self.run_checker(*args, stdin=stdin)
        report = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, report)
        self.assertNotIn("Traceback (most recent call last)", report)
        return report

    def assert_accepted(self, *args: str, stdin: str = "") -> None:
        result = self.run_checker(*args, stdin=stdin)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_clean_repository_passes(self) -> None:
        self.assert_accepted()
        self.assert_accepted("--all")
        self.assert_accepted("--candidates")
        self.assert_accepted("--ci")

    def test_staged_type_change_to_symlink_rejected(self) -> None:
        tracked = self.repo / "tracked.txt"
        tracked.unlink()
        tracked.symlink_to("scripts/precommit_check.py")
        self.git("add", "tracked.txt")
        self.assertIn(
            "T\ttracked.txt", self.git("diff", "--cached", "--name-status").stdout
        )
        self.assert_rejected()

    def test_staged_project_marker_missing_in_working_tree_rejected(self) -> None:
        self.stage("pyproject.toml", b'[project]\nname = "regression-test"\n')
        (self.repo / "pyproject.toml").unlink()
        self.assert_rejected()

    def test_private_committer_rejected_with_valid_author(self) -> None:
        address = "committer" + "@" + "regression.invalid"
        self.env["GIT_COMMITTER_EMAIL"] = address
        report = self.assert_rejected()
        self.assertNotIn(address, report)

    def test_unquoted_credential_rejected(self) -> None:
        key = "API" + "_KEY"
        self.stage("settings.txt", f"{key}={SYNTHETIC_VALUE}\n".encode())
        report = self.assert_rejected()
        self.assertNotIn(SYNTHETIC_VALUE, report)

    def test_json_credential_rejected(self) -> None:
        data = json.dumps({"pass" + "word": SYNTHETIC_VALUE}).encode()
        self.stage("settings.json", data)
        report = self.assert_rejected()
        self.assertNotIn(SYNTHETIC_VALUE, report)

    def test_quoted_multiword_credential_rejected(self) -> None:
        key = "pass" + "word"
        self.stage("settings.txt", f'{key} = "{SYNTHETIC_VALUE} longer"\n'.encode())
        self.assert_rejected()

    def test_prefixed_credential_names_rejected(self) -> None:
        pw, sec, tok = "PASS" + "WORD", "sec" + "ret", "tok" + "en"
        samples = {
            "db.env.txt": f"DB_{pw}={SYNTHETIC_VALUE}\n",
            "aws.ini": f"aws_{sec}_acc" + f"ess_key = {SYNTHETIC_VALUE}\n",
            "client.json": json.dumps({f"client_{sec}": SYNTHETIC_VALUE}) + "\n",
            "auth.py": f'AUTH_{tok.upper()} = "{SYNTHETIC_VALUE}"\n',
        }
        for path, text in samples.items():
            with self.subTest(path=path):
                self.stage(path, text.encode())
                report = self.assert_rejected()
                self.assertNotIn(SYNTHETIC_VALUE, report)
                self.git("rm", "-q", "--cached", "-f", "--", path)

    def test_token_count_settings_accepted(self) -> None:
        self.stage(
            "settings.py", b"max_tokens = 1000000000\ntoken_limit = 4096000000\n"
        )
        self.assert_accepted()

    def test_utf8_decodable_binary_rejected(self) -> None:
        self.stage("payload.txt", b"\x00\x01\x02\n")
        self.assert_rejected()

    def test_personal_email_in_filename_rejected_and_redacted(self) -> None:
        filename = "person" + "@" + "regression.invalid.txt"
        self.stage(filename, b"Harmless content\n")
        report = self.assert_rejected()
        self.assertNotIn(filename, report)

    def test_pathspec_like_private_filename_redacted(self) -> None:
        filename = ":(bogus)person" + "@" + "regression.invalid.txt"
        self.write(filename, b"Harmless content\n")
        self.git("--literal-pathspecs", "add", "--", filename)
        report = self.assert_rejected()
        self.assertNotIn(filename, report)

    def test_example_email_domain_cannot_be_used_as_suffix_bypass(self) -> None:
        address = "person" + "@" + "example.com.evil.test"
        self.stage("contact.txt", address.encode() + b"\n")
        report = self.assert_rejected()
        self.assertNotIn(address, report)

    def test_example_domain_with_digit_suffix_rejected(self) -> None:
        self.stage("contact.txt", ("person" + "@" + "example." + "com123\n").encode())
        self.assert_rejected()

    def test_hidden_index_flags_rejected(self) -> None:
        for flag in ("--assume-unchanged", "--skip-worktree"):
            self.git("update-index", flag, "tracked.txt")
            self.assert_rejected()
            self.git("update-index", "--no-" + flag[2:], "tracked.txt")

    def test_exact_example_and_noreply_domains_are_accepted(self) -> None:
        for index, domain in enumerate(
            ("example.com", "example.org", "example.net", "users.noreply.github.com")
        ):
            self.stage(f"contact{index}.txt", ("person" + "@" + domain + "\n").encode())
        self.assert_accepted()

    def test_compressed_data_extension_rejected(self) -> None:
        self.stage("records.csv.gz", b"synthetic,row\n")
        self.assert_rejected()

    def test_staged_credential_detected_after_working_tree_cleaned(self) -> None:
        key = "pass" + "word"
        self.stage("tracked.txt", f"{key}={SYNTHETIC_VALUE}\n".encode())
        self.write("tracked.txt", b"Clean working tree\n")
        report = self.assert_rejected()
        self.assertNotIn(SYNTHETIC_VALUE, report)

    def test_full_ci_tree_does_not_require_local_identity(self) -> None:
        self.git("config", "user.email", "ci" + "@" + "regression.invalid")
        self.assert_rejected()
        self.assert_accepted("--ci")

    def test_hash_bound_synthetic_fixture_exception(self) -> None:
        data = b"synthetic_id,status\n1,test\n"
        path = "fixtures/synthetic.csv"
        self.stage(path, data)
        self.assert_rejected()
        exemption = [
            {
                "path": path,
                "check": "forbidden-path",
                "sha256": hashlib.sha256(data).hexdigest(),
                "reason": "Small synthetic regression fixture containing no actual data.",
            }
        ]
        self.stage("precommit-exceptions.json", json.dumps(exemption).encode() + b"\n")
        self.assert_accepted()
        self.git("commit", "-q", "-m", "Approved synthetic fixture")
        self.stage("precommit-exceptions.json", b"[]\n")
        self.assert_rejected()
        self.stage("precommit-exceptions.json", json.dumps(exemption).encode() + b"\n")
        self.stage(path, data + b"2,changed\n")
        self.assert_rejected()

    def test_code_references_are_not_credentials(self) -> None:
        pw, key = "pass" + "word", "api" + "_key"
        lines = [
            f'{pw} = os.getenv("DB_PASS")',
            f'{pw} = os.environ["DB_PASS"]',
            f"conn = connect(user=user, {pw}={pw})",
            f"{key} = settings.{key}",
            f"{pw} = getpass.getpass()",
            f"self.{pw} = self._{pw}",
        ]
        self.stage("app.py", ("\n".join(lines) + "\n").encode())
        self.assert_accepted()

    def test_literal_credentials_rejected_outside_code_references(self) -> None:
        pw, key = "PASS" + "WORD", "api" + "_key"
        samples = {
            "app.py": f'{pw.lower()} = "{SYNTHETIC_VALUE}"\n',
            ".env.example": f"DB_{pw}=MySecretPass2024\n",
            "conf.ini": f"{pw.lower()} = Hunter2.Example99\n",
            "conf.yaml": f"{key}: TokenValue12345678\n",
            "run.sh": f"export DB_{pw}=settings.value99\n",
        }
        for path, text in samples.items():
            with self.subTest(path=path):
                self.stage(path, text.encode())
                self.assert_rejected()
                self.git("rm", "-q", "--cached", "-f", "--", path)

    def test_commit_message_with_private_details_rejected(self) -> None:
        address = "person" + "@" + "regression.invalid"
        for text in (
            f"Fix import\n\nReported by {address}\n",
            "Fix import\n\nSee /" + "Users/someone/project\n",
            "Fix import\n\nAPI" + f"_KEY={SYNTHETIC_VALUE}\n",
        ):
            with self.subTest(text=text[:20]):
                self.write("msg.txt", text.encode())
                report = self.assert_rejected("--message", "msg.txt")
                self.assertNotIn(address, report)
                self.assertNotIn(SYNTHETIC_VALUE, report)

    def test_clean_commit_message_and_comments_accepted(self) -> None:
        address = "person" + "@" + "regression.invalid"
        text = f"Add parser\n\n# Comment {address}\n"
        self.write("msg.txt", text.encode())
        self.assert_accepted("--message", "msg.txt")

    def test_history_catches_file_added_then_removed(self) -> None:
        self.stage("records.csv", b"synthetic,row\n")
        self.git("commit", "-q", "-m", "Add records")
        self.git("rm", "-q", "records.csv")
        self.git("commit", "-q", "-m", "Remove records")
        self.assert_accepted("--ci")
        self.assert_rejected("--history", "HEAD")

    def test_history_rejects_private_author_email(self) -> None:
        address = "author" + "@" + "regression.invalid"
        self.stage("note.txt", b"Harmless\n")
        self.git("commit", "-q", "-m", "Note", f"--author=Person <{address}>")
        report = self.assert_rejected("--history", "HEAD")
        self.assertNotIn(address, report)

    def test_history_rejects_private_details_in_message(self) -> None:
        self.stage("note.txt", b"Harmless\n")
        self.git("commit", "-q", "-m", "Note from /" + "Users/someone/project")
        self.assert_rejected("--history", "HEAD")

    def test_history_accepts_github_web_committer(self) -> None:
        self.stage("note.txt", b"Harmless\n")
        env = dict(self.env, GIT_COMMITTER_EMAIL="noreply" + "@" + "github.com")
        subprocess.run(
            ["git", "commit", "-q", "-m", "Web edit"],
            cwd=self.repo,
            env=env,
            check=True,
        )
        self.assert_accepted("--history", "HEAD")

    def test_pre_push_scans_outgoing_commits_only(self) -> None:
        base = self.head()
        self.stage("records.csv", b"synthetic,row\n")
        self.git("commit", "-q", "-m", "Add records")
        self.git("rm", "-q", "records.csv")
        self.git("commit", "-q", "-m", "Remove records")
        tip = self.head()
        zero = "0" * 40
        self.assert_rejected(
            "--pre-push", stdin=f"refs/heads/main {tip} refs/heads/main {base}\n"
        )
        self.assert_rejected(
            "--pre-push", stdin=f"refs/heads/main {tip} refs/heads/main {zero}\n"
        )
        self.assert_accepted(
            "--pre-push", stdin=f"refs/heads/main {base} refs/heads/main {base}\n"
        )

    def test_pre_push_catches_cherry_picked_commit(self) -> None:
        base = self.head()
        self.git("checkout", "-q", "-b", "side")
        self.stage("records.csv", b"synthetic,row\n")
        self.git("commit", "-q", "-m", "Add records")
        self.git("checkout", "-q", "-")
        self.git("cherry-pick", "side")
        stdin = f"refs/heads/main {self.head()} refs/heads/main {base}\n"
        self.assert_rejected("--pre-push", stdin=stdin)

    def test_history_scans_comment_and_scissors_lines(self) -> None:
        address = "person" + "@" + "regression.invalid"
        scissors = "# " + "-" * 24 + " >8 " + "-" * 24
        for text in (f"Fix\n\n# by {address}\n", f"Fix\n\n{scissors}\n{address}\n"):
            with self.subTest(text=text[:12]):
                self.stage("note.txt", text.encode())
                self.git("commit", "-q", "--cleanup=verbatim", "-m", text)
                report = self.assert_rejected("--history", "HEAD")
                self.assertNotIn(address, report)
                self.git("reset", "-q", "--hard", "HEAD~1")

    def test_denylisted_name_rejected_in_identity_and_history(self) -> None:
        surname = "Regression" + "Surname"
        self.write("precommit-denylist.local.txt", surname.encode() + b"\n")
        self.git("config", "user.name", f"Person {surname}")
        report = self.assert_rejected()
        self.assertNotIn(surname, report)
        self.stage("note.txt", b"Harmless\n")
        self.git("commit", "-q", "-m", "Note")
        stdin = f"refs/heads/main {self.head()} refs/heads/main {'0' * 40}\n"
        report = self.assert_rejected("--pre-push", stdin=stdin)
        self.assertNotIn(surname, report)

    def test_annotated_tag_message_and_tagger_rejected(self) -> None:
        address = "person" + "@" + "regression.invalid"
        self.git("tag", "-a", "v1", "-m", f"Release by {address}")
        tag = self.git("rev-parse", "v1").stdout.strip()
        stdin = f"refs/tags/v1 {tag} refs/tags/v1 {'0' * 40}\n"
        self.assertNotIn(address, self.assert_rejected("--pre-push", stdin=stdin))
        self.assert_rejected("--history", "HEAD")
        self.git("tag", "-d", "v1")
        env = dict(self.env, GIT_COMMITTER_EMAIL=address)
        subprocess.run(
            ["git", "tag", "-a", "v2", "-m", "Release"],
            cwd=self.repo,
            env=env,
            check=True,
        )
        self.assert_rejected("--history", "HEAD")

    def test_clean_annotated_tag_accepted(self) -> None:
        self.git("tag", "-a", "v1", "-m", "Release 1")
        tag = self.git("rev-parse", "v1").stdout.strip()
        stdin = f"refs/tags/v1 {tag} refs/tags/v1 {'0' * 40}\n"
        self.assert_accepted("--pre-push", stdin=stdin)
        self.assert_accepted("--history", "HEAD")


if __name__ == "__main__":
    unittest.main()
