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
        r"""(?i)\b[a-z0-9_]*(?:password|passwd|secret|api_?key|access_?key|private_?key|(?:access|auth|refresh|session|api)_?token)[a-z0-9_]*["']?\s*[:=]\s*(?:"(?!\$|<)[^"\r\n]{8,}"|'(?!\$|<)[^'\r\n]{8,}'|(?!["'$<])[^\s'"`,}\]]{8,})""",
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


def matches(text: str, patterns) -> set[str]:
    found = {label for pattern, label in patterns if pattern.search(text)}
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
    rules = json.loads(contents(POLICY, mode))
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


def review(mode: str) -> list[str]:
    failures = []
    patterns = [(re.compile(pattern), label) for pattern, label in SECRETS + PERSONAL]
    allowed = exceptions(mode)
    denylist = ROOT / "precommit-denylist.local.txt"
    if mode != "ci" and denylist.exists():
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
    for path in files(mode):
        name_findings = matches(path, patterns)
        label = (
            "[redacted filename]"
            if name_findings or any(ord(c) < 32 for c in path)
            else path
        )
        for finding in name_findings:
            failures.append(f"[redacted filename]: {finding}")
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
        data = contents(path, mode)
        digest = hashlib.sha256(data).hexdigest()

        def record(check, location=label, file_path=path, file_digest=digest):
            if (file_path, check, file_digest) not in allowed:
                failures.append(f"{location}: {check}")

        if FORBIDDEN.search(path):
            record("forbidden-path")
        if len(data) > MAX_BYTES:
            record("file-size")
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            record("binary")
            continue
        if any(
            (ord(c) < 32 and c not in "\r\n\t") or 127 <= ord(c) <= 159 for c in text
        ):
            record("binary")
        for line_no, line in enumerate(text.splitlines(), 1):
            if line.rstrip(" \t") != line and not (
                path.endswith(".md")
                and line.endswith("  ")
                and not line.endswith("   ")
            ):
                record("whitespace", f"{label}:{line_no}")
            for finding in matches(line, patterns):
                record(finding, f"{label}:{line_no}")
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
    args = parser.parse_args()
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
        if "commit identity" not in failures:
            print("PASS  Git author and committer privacy")
    quality_ok = not failures and quality_checks(mode)
    print("Manual review: docs/security-pre-commit-checklist.md")
    return 0 if not failures and quality_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
