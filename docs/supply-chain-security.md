# Supply-Chain Security & CI Scanning

This document describes what security checks run in this repository, when they execute, how they behave on findings, and why each tool is (or is not) used.

## Lifecycle: When Each Check Runs

1. **Release Cooldown (Day 0–3):** `.github/dependabot.yml` enforces `cooldown.default-days: 3`. Dependabot does not open PRs for package or GitHub Action versions younger than 3 days, giving upstream registries and OSV (`MAL-*`) time to yank or flag compromised releases.
2. **Pull Request (`on: pull_request` → `main`):** Before any change reaches `main` (running with `contents: read` and no publish secrets), all workflow, dependency, and malware scanners run automatically on the PR head commit.
3. **Merge to `main` (`on: push` → `main`):** Security scans run again on `main` and refresh GitHub **Security → Code scanning** (SARIF). Only on `main` do container/chart publish workflows build images (`npm ci --ignore-scripts`, `uv sync --frozen`, non-root) and sign image digests keyless via Cosign with SBOM and provenance attestations.

## Active Scanners

| Scanner | Workflow / Source | Trigger | Scope | Fails CI on Findings? | Code Scanning (SARIF) |
| --- | --- | --- | --- | --- | --- |
| **zizmor** | `.github/workflows/security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual (ignoring `**.md`, `docs/**`) | `.github/workflows/**` (SHA pinning, template injection, excessive permissions) | Yes | Yes (public repo) |
| **osv-scanner** | `.github/workflows/security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual (ignoring `**.md`, `docs/**`) | `uv.lock`, `frontend/package-lock.json`, `.github/workflows/*.yml` against OSV.dev + OpenSSF Malicious Packages (`MAL-*`) | Yes (`fail-on-vuln: true`) | Yes (public repo) |
| **GuardDog** | `.github/workflows/security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual (ignoring `**.md`, `docs/**`) | Heuristic malware analysis (obfuscation, install-script exfiltration, credential access) on all PyPI (`uv.lock`) and npm (`frontend/package-lock.json`) dependencies | Yes | Logs |
| **Trivy FS** | `.github/workflows/security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual (ignoring `**.md`, `docs/**`) | Secondary `HIGH`/`CRITICAL` library CVE table on lockfiles | Advisory (`exit-code: "0"`; `osv-scanner` is the blocking gate) | Logs |
| **pip-audit** | `.github/workflows/ci.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual | Python runtime dependencies (`pip-audit --strict`) | Yes | Logs |
| **Socket Security** | GitHub App | Every PR, `push` to `main`, daily `03:17 UTC`, manual | Supply-chain risk signals on dependency diffs | PR status check | Socket Dashboard |
| **GitGuardian** | GitHub App | Every PR, `push` to `main`, daily `03:17 UTC`, manual | Secret leak detection | PR status check | GitGuardian Dashboard |

## Tool Notes

- **Why GuardDog runs under `--python 3.12`:** The `project-bot` application and `pytest` run on Python 3.15, while the `guarddog` CLI itself is executed isolated via `uvx --python 3.12` because its native dependencies (`semgrep`, `yara-python`, `pygit2`) do not yet ship wheels for Python 3.15.
- **Unfixable upstream CVEs:** Because `osv-scanner` uses `fail-on-vuln: true`, any unfixable upstream CVE must be explicitly reviewed and either fixed, replaced, or time-boxed in an `osv-scanner.toml` (`[[IgnoredVulns]]` with reason and expiry date).

## Scheduled Scans

All workflow and dependency security scans also run daily at `03:17 UTC` (`schedule: cron: "17 3 * * *"`) and on manual `workflow_dispatch` so newly disclosed CVEs or malicious packages (`MAL-*`) are caught even without new commits.
