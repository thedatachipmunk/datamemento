# DataMemento security pre-commit checklist

Run the automated checks and review the manual items before committing or publishing changes.

## Automated checks

Run from the repository root:

```bash
sh scripts/install_git_hook.sh
python3 scripts/precommit_check.py --candidates
python3 scripts/precommit_check.py
python3 scripts/precommit_check.py --all
```

The hook checks the entire staged Git index, including unchanged files, type changes and the effect of removed exceptions. Candidate and full-tree modes inspect working files. Full-tree mode includes non-ignored untracked files. Commands fail on detected violations and redact sensitive filenames and suspected values. Staged and CI checks reject assume-unchanged or skip-worktree index flags, tracked unstaged changes and non-ignored untracked files before running quality checks. Stage all intended changes before committing. Use candidate mode during development. Ignored local tooling and the developer environment must still be trusted; CI runs separately in a fresh checkout.

- [ ] No credentials, private keys, access tokens, personal home paths or personal email addresses.
- [ ] Both Git author and committer identities use the GitHub-provided no-reply address.
- [ ] No raw datasets, DuckDB stores, generated reports, local notes, environment files or build artifacts. Use small synthetic fixtures generated in tests instead of committing datasets.
- [ ] No files over 1 MB, binary files, symlinks or submodules without deliberate policy review.
- [ ] No unintended trailing whitespace.
- [ ] Optional local regex denylist passes (`precommit-denylist.local.txt`, one pattern per line; ignored by Git). Keep project-specific confidential terms local.
- [ ] After package setup, Ruff lint/format, pytest and dependency checks pass. When `uv.lock` exists, its consistency is checked. The development environment should be synchronised using `uv sync --locked` as applicable.
- [ ] Security regression tests pass, even before the package is initialised (`python3 -m unittest discover -s tests`).

## Reviewed exceptions

`precommit-exceptions.json` starts empty. A reviewed false-positive exception must name one exact repository-relative path, one check (`forbidden-path`, `binary`, `email` or `credential-assignment`), the SHA-256 digest of that file's exact contents, and a nonempty reason. Example use cases are small synthetic fixtures, a public contact address or a known safe documentation example. Find the digest with `shasum -a 256 path/to/file`. No wildcard paths, and changing any file byte invalidates its exception. Exceptions do not waive checks for other findings in that file. Do not add actual credentials or private information to an exception. Review exceptions and checker changes explicitly in commits and pull requests.

## GitHub Actions

The workflow checks the complete indexed tree on pushes and pull requests and runs the regression suite. It also uses Gitleaks for additional detection in Git history. CI skips local Git identity checks because the runner is not creating the commit. Review author/committer metadata locally before publication. Require the workflow to pass in GitHub branch protection or rulesets when enabling merge protection. Git hooks are local and can be bypassed, so neither the hook nor CI replaces human review. The scanner cannot identify every sensitive value or arbitrary raw dataset.

## Manual review

- [ ] Read the full staged diff and verify its scope, including dependencies, configuration and documentation. Check `git status --short` and `git diff --cached --check`.
- [ ] Review dataset licensing and attribution. Label synthetic observations and benchmark injections. Report measurements only from executed experiments.
- [ ] Ensure snapshots, logs, exceptions and exports do not expose private raw values or identifiers unintentionally.
- [ ] Check file writes, migrations and deletions for safe scope and recovery. Avoid unsafe deserialisation, untrusted code execution and unbounded network downloads.
- [ ] Confirm temporal correctness, provenance and idempotency when changing ingestion, evidence, baseline, replay or reconciliation logic.
- [ ] Review unpushed history for sensitive content before the first push. Deleting a secret in a later commit does not remove it from history.
- [ ] Confirm dependency changes are justified, documented and reproducible. Before release, test clean installation and review distribution contents for secrets or raw data.
- [ ] Use a clear commit message describing the actual change; exclude private context.

## Review record

Record relevant findings as pass, fixed or consciously accepted risk, with brief evidence. Summarise any outstanding issues and the remaining working-tree changes. Keep private review notes outside committed files.

For repository privacy, configure the no-reply address provided by GitHub in the repository's local Git configuration. Use the address shown under GitHub account email settings. Do not copy private details from another project.
