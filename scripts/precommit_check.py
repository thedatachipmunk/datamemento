"""DataMemento's local pre-commit checks. Uses only the Python standard library."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 1_000_000
FORBIDDEN = re.compile(
    r"(^|/)(data|reports|knowledge_store|\.venv|venv|__pycache__|\.pytest_cache|"
    r"\.ruff_cache|build|dist|notes)(/|$)|\.egg-info/|\.local\.|_INTERNAL\.md$|"
    r"(^|/)\.env(?:$|\.(?!example$))|(^|/)(credentials\.json|\.DS_Store|\.pypirc|\.envrc)$|"
    r"\.(duckdb(?:\.wal)?|sqlite3?|db|parquet|arrow|feather|csv|jsonl|npy|npz|"
    r"pkl|pickle|pem|key|p12|whl|pyc|gz|bz2|xz|zip|tar|7z|zst|rar)$",
    re.IGNORECASE,
)
SECRETS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key"),
    (r'"type"\s*:\s*"service_account"|"private_key_id"\s*:', "service account"),
    (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", "AWS access key"),
    (r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})", "GitHub token"),
    (
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|pypi-[A-Za-z0-9_-]{30,}|xox[baprs]-[A-Za-z0-9-]{10,})",
        "API token",
    ),
    (r"\b(?:AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{20,})\b", "Google token"),
    (
        r"""(?i)\b[a-z0-9_]*(?:password|passwd|secret|api_?key|access_?key|private_?key|(?:access|auth|refresh|session|api)_?token)[a-z0-9_]*["']?\s*[:=]\s*(?:"(?!\$|<)[^"\r\n]{8,}"|'(?!\$|<)[^'\r\n]{8,}'|(?!["'$<])(?P<bare>[^\s'"`,}\]]{8,}))""",
        "credential-assignment",
    ),
    (r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._-]{20,}", "bearer token"),
]
PERSONAL = [
    (
        r"(?:/(?:Users|home)/|[A-Za-z]:\\Users\\)[A-Za-z0-9._-]+[/\\]",
        "absolute home path",
    ),
]
IDENTIFIER = re.compile(r"[A-Za-z_]")
CODE_SUFFIXES = {
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".scala",
    ".rb",
    ".php",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".swift",
}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z0-9.-]+)")
ALLOWED_DOMAINS = {
    "users.noreply.github.com",
    "example.com",
    "example.org",
    "example.net",
}
POLICY = "precommit-exceptions.json"
EXCEPTION_CHECKS = {"forbidden-path", "binary", "email", "credential-assignment"}


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--literal-pathspecs", "-C", str(ROOT), *args], stderr=subprocess.PIPE
    )


def paths(*args: str) -> set[str]:
    return {os.fsdecode(p) for p in git(*args, "-z").split(b"\0") if p}


def files(mode: str) -> list[str]:
    staged = paths("diff", "--cached", "--name-only", "--diff-filter=ACMRT")
    if mode == "staged":
        return sorted(paths("ls-files"))
    if mode == "ci":
        return sorted(paths("ls-files"))
    untracked = paths("ls-files", "--others", "--exclude-standard")
    changed = paths("diff", "--name-only", "--diff-filter=ACMRT")
    selected = staged | untracked | changed
    if mode == "all":
        selected |= paths("ls-files")
    return sorted(p for p in selected if (ROOT / p).exists() or (ROOT / p).is_symlink())


def contents(path: str, mode: str) -> bytes:
    if mode in {"staged", "ci"}:
        return git("show", f":{path}")
    return (ROOT / path).read_bytes()


def is_code(path: str) -> bool:
    return Path(path).suffix.lower() in CODE_SUFFIXES


def credential_found(pattern: re.Pattern, text: str, code: bool) -> bool:
    return any(
        not (code and m.group("bare") and IDENTIFIER.match(m.group("bare")))
        for m in pattern.finditer(text)
    )


def matches(text: str, patterns, code: bool = False) -> set[str]:
    found = {
        label
        for pattern, label in patterns
        if (
            credential_found(pattern, text, code)
            if label == "credential-assignment"
            else pattern.search(text)
        )
    }
    if any(
        m.group(1).lower().rstrip(".") not in ALLOWED_DOMAINS
        for m in EMAIL.finditer(text)
    ):
        found.add("email")
    return found


def index_regular(path: str) -> bool:
    records = [
        r for r in git("ls-files", "--stage", "-z", "--", path).split(b"\0") if r
    ]
    return (
        len(records) == 1
        and records[0].split(b"\t", 1)[0].split()[0] in {b"100644", b"100755"}
        and records[0].split(b"\t", 1)[0].split()[-1] == b"0"
    )


def exceptions(mode: str) -> set[tuple[str, str, str]]:
    indexed = mode in {"staged", "ci"}
    present = POLICY in paths("ls-files") if indexed else (ROOT / POLICY).exists()
    if not present:
        return set()
    if (indexed and not index_regular(POLICY)) or (ROOT / POLICY).is_symlink():
        raise ValueError("exception policy must be regular")
    return parse_policy(contents(POLICY, mode))


def parse_policy(data: bytes) -> set[tuple[str, str, str]]:
    rules = json.loads(data)
    if not isinstance(rules, list):
        raise TypeError("exception policy must be an array")
    result = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {
            "path",
            "check",
            "sha256",
            "reason",
        }:
            raise ValueError("invalid exception fields")
        path, check, digest, reason = (
            rule[key] for key in ("path", "check", "sha256", "reason")
        )
        if not all(isinstance(v, str) for v in (path, check, digest, reason)):
            raise ValueError("invalid exception values")
        if (
            check not in EXCEPTION_CHECKS
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not reason.strip()
            or path == POLICY
            or Path(path).is_absolute()
            or ".." in Path(path).parts
            or any(c in path for c in "*?[]")
        ):
            raise ValueError("invalid or broad exception")
        result.add((path, check, digest))
    return result


def build_patterns(use_denylist: bool, failures: list[str]):
    patterns = [(re.compile(pattern), label) for pattern, label in SECRETS + PERSONAL]
    denylist = ROOT / "precommit-denylist.local.txt"
    if use_denylist and denylist.exists():
        for number, line in enumerate(denylist.read_text().splitlines(), 1):
            if line.strip() and not line.lstrip().startswith("#"):
                try:
                    patterns.append(
                        (
                            re.compile(
                                line.partition("  ## ")[0].strip(), re.IGNORECASE
                            ),
                            "local denylist",
                        )
                    )
                except re.error:
                    failures.append(f"Local denylist line {number}: invalid regex")
    return patterns


def path_label(path: str, patterns, failures: list[str], prefix: str = "") -> str:
    name_findings = matches(path, patterns)
    for finding in name_findings:
        failures.append(f"{prefix}[redacted filename]: {finding}")
    if name_findings or any(ord(c) < 32 for c in path):
        return prefix + "[redacted filename]"
    return prefix + path


def scan_content(path, label, data, patterns, allowed, failures) -> None:
    digest = hashlib.sha256(data).hexdigest()

    def record(check, location=label):
        if (path, check, digest) not in allowed:
            failures.append(f"{location}: {check}")

    if FORBIDDEN.search(path):
        record("forbidden-path")
    if len(data) > MAX_BYTES:
        record("file-size")
        return
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        record("binary")
        return
    if any((ord(c) < 32 and c not in "\r\n\t") or 127 <= ord(c) <= 159 for c in text):
        record("binary")
    for line_no, line in enumerate(text.splitlines(), 1):
        if line.rstrip(" \t") != line and not (
            path.endswith(".md") and line.endswith("  ") and not line.endswith("   ")
        ):
            record("whitespace", f"{label}:{line_no}")
        for finding in matches(line, patterns, is_code(path)):
            record(finding, f"{label}:{line_no}")


def review(mode: str) -> list[str]:
    failures = []
    patterns = build_patterns(mode != "ci", failures)
    allowed = exceptions(mode)
    for path in files(mode):
        label = path_label(path, patterns, failures)
        if mode in {"staged", "ci"}:
            if not index_regular(path):
                failures.append(
                    f"{label}: symlink, submodule or nonregular index entry"
                )
                continue
        elif (
            any(
                (ROOT / part).is_symlink() for part in (Path(path), *Path(path).parents)
            )
            or not (ROOT / path).is_file()
        ):
            failures.append(f"{label}: symlink or nonregular file")
            continue
        scan_content(path, label, contents(path, mode), patterns, allowed, failures)
    return failures


def scan_message(
    message: str, patterns, label: str, failures: list[str], draft: bool = False
) -> None:
    for line_no, line in enumerate(message.splitlines(), 1):
        if draft and line.startswith("# ------------------------ >8"):
            break
        if draft and line.startswith("#"):
            continue
        for finding in matches(line, patterns):
            failures.append(f"{label}:{line_no}: {finding}")


def identity_ok(email: str, committer: bool = False) -> bool:
    return bool(
        re.fullmatch(r"[^<>\s]+@users\.noreply\.github\.com", email)
        or (committer and email == "noreply@" + "github.com")
    )


def scan_name(name: str, patterns, label: str, failures: list[str]) -> None:
    for finding in matches(name, patterns):
        failures.append(f"{label}: {finding}")


def review_commit(sha: str, patterns, failures: list[str]) -> None:
    short = sha[:10]
    author_name, author, committer_name, committer, message = (
        git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", sha)
        .decode("utf-8", "replace")
        .split("\0", 4)
    )
    if not identity_ok(author):
        failures.append(f"{short}: author must use the GitHub no-reply email")
    if not identity_ok(committer, committer=True):
        failures.append(f"{short}: committer must use the GitHub no-reply email")
    scan_name(author_name, patterns, f"{short} author name", failures)
    scan_name(committer_name, patterns, f"{short} committer name", failures)
    scan_message(message, patterns, f"{short} message", failures)
    tree = {
        os.fsdecode(entry.split(b"\t", 1)[1]): entry.split(b"\t", 1)[0].split()
        for entry in git("ls-tree", "-r", "-z", sha).split(b"\0")
        if entry
    }
    allowed = set()
    if POLICY in tree:
        if tree[POLICY][0] not in {b"100644", b"100755"}:
            raise ValueError("exception policy must be regular")
        allowed = parse_policy(git("cat-file", "blob", tree[POLICY][2].decode()))
    raw = git(
        "diff-tree",
        "-r",
        "-z",
        "--root",
        "--no-commit-id",
        "--no-renames",
        "--diff-merges=first-parent",
        "--diff-filter=ACMT",
        sha,
    ).split(b"\0")
    for meta, name in zip(raw[0::2], raw[1::2]):
        if not meta:
            continue
        new_mode, new_sha = meta.split()[1], meta.split()[3]
        path = os.fsdecode(name)
        label = path_label(path, patterns, failures, f"{short} ")
        if new_mode not in {b"100644", b"100755"}:
            failures.append(f"{label}: symlink, submodule or nonregular entry")
            continue
        data = git("cat-file", "blob", new_sha.decode())
        scan_content(path, label, data, patterns, allowed, failures)


def commit_range(args: list[str]) -> list[str]:
    output = git("rev-list", *args).decode()
    return output.split()


def review_tag(sha: str, patterns, failures: list[str]) -> None:
    while git("cat-file", "-t", sha).strip() == b"tag":
        raw = git("cat-file", "tag", sha).decode("utf-8", "replace")
        header, _, message = raw.partition("\n\n")
        label = f"tag {sha[:10]}"
        target = ""
        for line in header.splitlines():
            key, _, value = line.partition(" ")
            if key == "object":
                target = value.strip()
            elif key == "tagger":
                name, _, rest = value.partition(" <")
                if not identity_ok(rest.partition(">")[0], committer=True):
                    failures.append(
                        f"{label}: tagger must use the GitHub no-reply email"
                    )
                scan_name(name, patterns, f"{label} tagger name", failures)
        scan_message(message, patterns, f"{label} message", failures)
        if not target:
            raise ValueError("tag without target")
        sha = target


def annotated_tags() -> list[str]:
    output = git("for-each-ref", "--format=%(objectname) %(objecttype)", "refs/tags")
    return [
        line.split()[0]
        for line in output.decode().splitlines()
        if line.endswith(" tag")
    ]


def push_commits(stdin_text: str) -> tuple[list[str], list[str]]:
    commits: list[str] = []
    tags: list[str] = []
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) != 4 or set(parts[1]) == {"0"}:
            continue
        local, remote = parts[1], parts[3]
        if git("cat-file", "-t", local).strip() == b"tag" and local not in tags:
            tags.append(local)
        try:
            if set(remote) == {"0"}:
                raise subprocess.CalledProcessError(1, "new ref")
            found = commit_range([f"{remote}..{local}"])
        except subprocess.CalledProcessError:
            found = commit_range([local, "--not", "--remotes"])
        commits.extend(c for c in found if c not in commits)
    return commits, tags


def review_commits(
    commits: list[str], tags: list[str], use_denylist: bool
) -> list[str]:
    failures: list[str] = []
    patterns = build_patterns(use_denylist, failures)
    for sha in tags:
        review_tag(sha, patterns, failures)
    for sha in commits:
        review_commit(sha, patterns, failures)
    return failures


def quality_checks(mode: str) -> bool:
    if mode in {"staged", "ci"}:
        flags = git("ls-files", "-v", "-z").split(b"\0")
        if any(
            entry and (entry[:1].islower() or entry.startswith(b"S "))
            for entry in flags
        ):
            print("FAIL  index contains assume-unchanged or skip-worktree entries")
            return False
        if paths("diff", "--name-only") or paths(
            "ls-files", "--others", "--exclude-standard"
        ):
            print(
                "FAIL  index/working-tree mismatch: stage or remove remaining changes before checks"
            )
            return False
    commands = []
    if (ROOT / "tests" / "test_precommit_check.py").is_file():
        commands.append(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_precommit_check.py",
            ]
        )
    if not (ROOT / "pyproject.toml").exists():
        print("SKIP  package checks: pyproject.toml not present yet")
        return all(
            subprocess.run(command, cwd=ROOT, check=False).returncode == 0
            for command in commands
        )
    python = (
        ROOT
        / ".venv"
        / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    )
    if not python.exists():
        print(
            "FAIL  development environment missing: initialise .venv before committing"
        )
        return False
    commands.extend(
        [
            [str(python), "-m", "ruff", "check", "."],
            [str(python), "-m", "ruff", "format", "--check", "."],
        ]
    )
    if (ROOT / "tests").is_dir():
        commands.append([str(python), "-m", "pytest", "-q"])
    else:
        print("SKIP  pytest: tests directory not present yet")
    if (ROOT / "uv.lock").exists():
        commands.extend(
            [
                ["uv", "lock", "--check", "--offline"],
                ["uv", "sync", "--locked", "--check", "--offline"],
                ["uv", "pip", "check", "--python", str(python)],
            ]
        )
    else:
        commands.append([str(python), "-m", "pip", "check"])
    passed = True
    for command in commands:
        try:
            result = subprocess.run(command, cwd=ROOT, check=False)
            passed &= result.returncode == 0
        except FileNotFoundError:
            print(f"FAIL  required tool not installed: {Path(command[0]).name}")
            passed = False
    return passed


def commit_main(args) -> int:
    kind = "message" if args.message else "pre-push" if args.pre_push else "history"
    print(f"DataMemento pre-commit check ({kind})")
    try:
        if args.message:
            failures: list[str] = []
            patterns = build_patterns(True, failures)
            text = Path(args.message).read_bytes().decode("utf-8", "replace")
            scan_message(text, patterns, "commit message", failures, draft=True)
        elif args.pre_push:
            failures = review_commits(*push_commits(sys.stdin.read()), True)
        else:
            tags = annotated_tags()
            commits = commit_range([args.history, *tags])
            failures = review_commits(commits, tags, False)
    except (ValueError, TypeError, OSError, subprocess.CalledProcessError):
        print("FAIL  unable to safely read Git history, file or exception policy")
        return 1
    for failure in failures:
        print(f"FAIL  {failure}")
    if not failures:
        print("PASS  commit content, messages and identities")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--candidates",
        action="store_true",
        help="review working-tree changes before staging",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="review all tracked and non-ignored files before publication",
    )
    group.add_argument(
        "--ci", action="store_true", help="review all files in a clean CI checkout"
    )
    group.add_argument("--message", metavar="FILE", help="review a commit message file")
    group.add_argument(
        "--pre-push",
        action="store_true",
        help="review commits about to be pushed (Git pre-push input on stdin)",
    )
    group.add_argument(
        "--history",
        metavar="REV",
        help="review every commit reachable from REV in a clean CI checkout",
    )
    args = parser.parse_args()
    if args.message or args.pre_push or args.history:
        return commit_main(args)
    mode = (
        "ci"
        if args.ci
        else "all"
        if args.all
        else "candidates"
        if args.candidates
        else "staged"
    )
    print(f"DataMemento pre-commit check ({mode})")
    try:
        failures = review(mode)
    except (ValueError, TypeError, OSError, subprocess.CalledProcessError):
        print("FAIL  unable to safely read Git index, file or exception policy")
        return 1
    for failure in failures:
        print(f"FAIL  {failure}")
    if not failures:
        print("PASS  file content, privacy, size, paths and whitespace")
    if mode != "ci":
        for role in ("AUTHOR", "COMMITTER"):
            email = subprocess.run(
                ["git", "-C", str(ROOT), "var", f"GIT_{role}_IDENT"],
                capture_output=True,
                text=True,
                check=False,
            )
            if email.returncode or not re.search(
                r"<[^<>\s]+@users\.noreply\.github\.com>", email.stdout
            ):
                print(f"FAIL  Git {role.lower()} must use the GitHub no-reply email")
                failures.append("commit identity")
            name_failures: list[str] = []
            scan_name(
                email.stdout.partition(" <")[0],
                build_patterns(True, name_failures),
                f"Git {role.lower()} name",
                name_failures,
            )
            for failure in name_failures:
                print(f"FAIL  {failure}")
                failures.append("commit identity")
        if "commit identity" not in failures:
            print("PASS  Git author and committer privacy")
    quality_ok = not failures and quality_checks(mode)
    print("Manual review: docs/security-pre-commit-checklist.md")
    return 0 if not failures and quality_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
