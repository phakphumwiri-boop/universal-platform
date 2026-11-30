# Repository Control Registry

**Repository:** `phakphumwiri-boop/universal-platform`  
**Registry revision:** 1  
**Baseline main SHA:** `84ac40a2c9cb3ef067fe2ee0ad6876780204dabc`  
**Audit date:** 2026-11-30  
**Overall repository status:** `INCOMPLETE`

This registry is the operational source of truth for repository-wide completion tracking. Update it in the same change as material implementation evidence. Historical documents remain historical and must not override a newer exact-SHA audit.

## Status vocabulary

- `NOT_STARTED`: no verified implementation exists for the acceptance scope.
- `IN_PROGRESS`: implementation or verification is actively underway.
- `PARTIAL`: some bounded capabilities exist, but acceptance criteria remain open.
- `BLOCKED`: a named external dependency, permission, runner, or unresolved defect prevents progress.
- `IMPLEMENTED`: source implementation and focused tests exist; required integration and exact-head CI may still be outstanding.
- `VERIFIED`: all acceptance criteria for this specific item have passing evidence on an exact commit.
- `RELEASED`: verified item is merged to the production baseline and post-merge verification/release evidence is recorded.

Only `VERIFIED` or `RELEASED` closes an item. `PARTIAL` and `IMPLEMENTED` are never completion.

## Current repository snapshot

| Area | Observed state | Evidence / limitation |
|---|---|---|
| Default branch | `main` | Repository metadata reports default branch `main`. |
| Baseline SHA | `84ac40a2c9cb3ef067fe2ee0ad6876780204dabc` | PR #9 base SHA; use a fresh main-head check before every merge. |
| Open PRs | #9 diagnostics/activity; #10 branch governance | PR #9 fix head `d147d6b145bf3fe7cb2945d131f6b271a76d80da`; Engineering Core passed after correction, Cross-Shell remains in progress. PR #10 current head `0674444b381002aebf7176c446032a842534e923`; policy check passed on an earlier head and reruns after the latest registry update. |
| Merged PRs | #1–#8 | PR #7 settings persistence and PR #8 settings UI are merged; verify their current main presence by exact SHA before relying on them. |
| Branch inventory | 12 branches | Complete first-page result returned 12 names with no continuation cursor; point-in-time inventory below. |
| Repository rulesets | NONE FOUND | The repository rulesets endpoint returned an empty list. No repository-level rulesets were visible at audit time. |
| Branch protection | UNKNOWN | The branch-protection endpoint returned HTTP 403 (resource not accessible by integration). Do not assume required checks or force-push protections are enforced. |
| GitHub releases | NONE FOUND | The repository releases endpoint returned an empty list at audit time. Tags inventory remains NOT VERIFIED. |
| Release tags / releases | NOT VERIFIED | A complete tags/releases inventory has not yet been established. |
| Local checkout state | UNKNOWN | GitHub-side inspection cannot establish local working-tree state. |

## Branch inventory and drift snapshot

Compared each branch against `main` at baseline `84ac40a2c9cb3ef067fe2ee0ad6876780204dabc` using GitHub compare. Ahead/behind counts are commit-graph differences, not proof that all ahead commits contain unique unmerged code. Inspect per-file changes and downstream references before archiving or deleting anything.

| Branch | Ahead | Behind | Known lifecycle / PR | Next action |
|---|---:|---:|---|---|
| `main` | 0 | 0 | PRODUCTION | Protected baseline; no direct writes. |
| `feat/durable-journal-checkpoint-rotation` | 11 | 6 | PR #3 merged | Compare unique file delta; retain until provenance/dependencies reconciled. |
| `feat/journal-segment-rotation` | 32 | 5 | PR #4 merged | Reconcile merge-strategy drift and any unique commits before lifecycle change. |
| `feat/production-runtime-recovery-hardening` | 1 | 7 | PR #2 merged | Inspect remaining delta; retain evidence. |
| `feat/runtime-startup-recovery-evidence-freshness` | 4 | 3 | PR #6 merged | Reconcile unique commits and references. |
| `feat/shared-error-envelope-contract` | 125 | 8 | PR #1 merged | High drift; do not delete. Audit unique code and dependent branches. |
| `feat/wp15f-local-settings-foundation` | 3 | 2 | PR #7 merged | Reconcile history and retain until dependent work verified. |
| `feat/wp15f-settings-control-center-ui` | 3 | 1 | PR #8 merged | Reconcile history and retain until dependent work verified. |
| `feat/wp15g-diagnostics-activity-feed` | 5 | 0 | PR #9 open | Fix CI; merge only after all exact-head checks pass. |
| `feature/repository-governance-control` | 6 | 0 | PR #10 open | Await exact-head CI and review. |
| `feature/shared-error-envelope-contract` | 11 | 8 | No matching PR established in this audit | Identify purpose, unique delta and dependent branches; do not delete. |
| `fix/secure-log-source-file-opening` | 1 | 5 | PR #5 merged | Reconcile remaining delta; retain provenance. |

## Completion matrix

| ID | Workstream | Status | Dependencies | Acceptance criteria / required evidence |
|---|---|---|---|---|
| GOV-01 | Branch lifecycle and source-to-main policy | IN_PROGRESS | GitHub Actions, repository ruleset access | Policy workflow passes allowed PRs and rejects forbidden source prefixes; promotion PR manifest is checked against actual commits/files; ruleset/required-check enforcement is verified separately. |
| GOV-02 | Repository registry and branch inventory | IN_PROGRESS | GitHub refs/PR API | Exact main SHA, complete branch/tag/PR inventory, lifecycle owner/state, drift and stale-work report. |
| APP-01 | Unified App Control Center and lifecycle | PARTIAL | Registry, runtime adapter, auth | Discover registered apps; start/stop/restart only through authorized adapters; per-app configuration, health, logs, lifecycle state and audit; browser E2E. Current Control Center is not yet a complete app lifecycle manager. |
| CAD-01 | CAD / geometry kernel and workbench | PARTIAL | Geometry kernel, revision service, UI | Complete supported geometry operations, constraints/recompute, assemblies, selection/measurement, robust degeneracy handling, neutral-format fidelity and E2E. Existing CAD is substantial but bounded; general CAD acceptance remains open. |
| ELEC-01 | Electronics / EDA / schematic / PCB | PARTIAL | Schematic model, library, ERC/DRC, PCB model | End-to-end project creation, symbol/footprint libraries, schematic editing, ERC, PCB layout/routing, DRC, manufacturing outputs and browser E2E. Existing schematic/layout/ERC foundations do not close PCB/EDA. |
| HW-01 | Circuit simulation, drivers and devices | PARTIAL | Device capability registry, simulator, safety boundary | Validated circuit solver/reference corpus, explicit model limitations, safe driver lifecycle, hardware-in-loop adapters and fail-closed device tests. Metadata-only driver contracts are not physical I/O. |
| RUN-01 | Runtime / worker / modules / tools / functions | PARTIAL | Worker protocol, process containment, host grants | Host-owned identity/permissions, supervised worker integration, cancellation/timeouts, termination-confirmed lease release, durable recovery and OS-enforced resource/isolation tests. Runtime foundations are not a sandbox. |
| DATA-01 | Projects / workspaces / jobs / artifacts | PARTIAL | Persistence, job control plane, artifact provenance | Durable project lifecycle, job queue/state/retry/cancel, artifact storage/checksum/retention, authorization, recovery and cross-service E2E. Workspace foundations alone are insufficient. |
| API-01 | API / auth / security | PARTIAL | Threat model, identity provider, secret provider | Stable versioned API, compatibility tests, least privilege, secret storage, migration/rollback, audit and security review. Existing loopback bearer boundary is not multi-user authorization. |
| BUILD-01 | Build / test / packaging / release | PARTIAL | Reproducible build, CI matrix, signing/provenance | Supported OS build matrix, package install/upgrade/uninstall, SBOM/dependency policy, artifact provenance, deployment verification and rollback rehearsal. |
| UX-01 | UX/UI/accessibility | PARTIAL | Product IA, APIs, browser tests | Consistent Control Center across all apps/workbenches, responsive and keyboard accessible workflows, real API-backed actions, browser E2E and owner acceptance. |
| REL-01 | Release readiness and recovery | NOT_STARTED | Verified workstreams, packaging | Versioned release, immutable artifacts, provenance, deployment smoke tests, rollback/recovery evidence and isolated release lifecycle. |
| ACC-01 | Repository-wide final acceptance | NOT_STARTED | All in-scope rows | Every requirement VERIFIED/RELEASED on exact main SHA; required checks enforced and green; branch lifecycle resolved; release and rollback tested. |

## Execution rules

1. Work the dependency graph; do not select work merely because it is easy to document.
2. Inspect existing source and public APIs before adding code. Extend canonical implementations; do not create duplicate registries, stores, runtimes or UI shells.
3. Every item must name source paths, tests, acceptance criteria, dependency links and exact-SHA evidence.
4. For each implementation slice: branch from current main → implement → focused tests → review diff/security/compatibility → PR → exact-head CI → merge only when green → post-merge main SHA and CI verification.
5. A failed or skipped check is not a pass. Pending checks remain pending. A test change must preserve or strengthen the behavior contract, never mask a defect.
6. Do not force-push, rewrite main, delete branches with unfinished work, bypass checks or merge blocked work.
7. If a workstream is blocked, record the exact blocker and continue independent dependency-ready work.
8. Update this matrix after each verified implementation; never close a domain because a document, schema, mockup, or PR exists.

## Immediate next actions

1. Resolve PR #9 CI after the audit-event assertion correction; do not merge until every required exact-head check passes.
2. Land branch source policy and registry in a dedicated feature PR.
3. Verify actual GitHub branch protection/ruleset state and configure required checks only after confirming the correct check names and safe administrative scope.
4. Reconcile the WP-01–WP-15 matrix with current main, open branches and source code.
5. Continue dependency-ready implementation across App Control Center, runtime, Electronics/EDA, CAD, data plane, security and release gates.
