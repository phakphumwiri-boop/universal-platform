# Branch Governance

**Policy target:** `main`  
**Policy workflow:** `.github/workflows/branch-policy.yml`  
**Registry:** [Repository Control Registry](REPOSITORY_CONTROL_REGISTRY.md)

## Branch classes

| Prefix | Purpose | May merge directly to `main`? | Lifecycle |
|---|---|---:|---|
| `main` | Production baseline | N/A | Protected; no direct pushes or history rewrites. |
| `feature/*` | Reviewed, bounded product changes | Yes, after all gates pass | Short-lived; delete only after verified merge and no dependent work. |
| `feat/*` | Existing legacy alias for feature branches | Yes, during migration | Treat exactly as `feature/*`; new branches should use `feature/*`. |
| `fix/*` | Existing legacy bug-fix alias | Yes, during migration | Treat exactly as `feature/*`; new branches should use `feature/*`. |
| `hotfix/*` | Urgent, narrowly scoped production repair | Yes, after expedited full gates | Merge to main, then cherry-pick the fix to each affected supported release branch. |
| `integration/*` | Combined pre-promotion validation | No | Test integration only; create a new promotion/feature branch from main and selectively cherry-pick reviewed commits. |
| `workstream/*` | Long-lived isolated domain development | No | Never merge the whole branch to main. Promote only explicitly selected commits/files through a dedicated `feature/promotion-*` PR. |
| `lab/*` | Experiments and prototypes | Never | No direct or automatic merge. Re-implement or selectively port validated work to a normal feature branch. |
| `release/*` | Frozen release stabilization | Never | Do not merge release branch back to main. Cherry-pick individually reviewed fixes to main and other affected release branches. |
| `archive/*` | Read-only historical work | Never | No new commits or merges. Retain for provenance; do not delete automatically. |

The `feat/*` and `fix/*` aliases exist only because current repository branches already use them. New work should use `feature/*` or `hotfix/*`.

## Main source policy

The branch policy workflow is a required review signal, not a replacement for GitHub branch protection or rulesets.

Allowed source prefixes for PRs targeting `main`:

- `feature/*`
- `feat/*` (legacy)
- `fix/*` (legacy)
- `hotfix/*`

All other prefixes are rejected for a PR whose base is `main`, including `workstream/*`, `lab/*`, `integration/*`, `release/*` and `archive/*`.

A promotion PR must use `feature/promotion-<topic>` and include the following exact sections in its PR description:

```text
Promotion source:
Selected commits:
Selected files:
Promotion rationale:
Acceptance evidence:
```

- `Promotion source` must identify one or more `workstream/*` or `integration/*` branches.
- `Selected commits` must list the exact full commit SHAs intentionally cherry-picked.
- `Selected files` must list every changed repository path, one path per line, and no unselected path.
- The policy workflow compares the declared file set with the PR changed-file set and verifies the declared commit SHAs are present in the PR's commits.
- A promotion PR is still subject to normal tests, security review and merge requirements. The manifest does not grant permission or waive acceptance criteria.

## Integration and release flow

1. Work in a domain branch `workstream/<domain>` or an experiment branch `lab/<topic>`.
2. Combine compatible work in `integration/<milestone>` and run integration/E2E checks. Do not target main from integration.
3. When a coherent slice is accepted, create `feature/promotion-<topic>` from the latest main.
4. Cherry-pick only the selected reviewed commits; resolve conflicts intentionally and record source SHAs.
5. Open a promotion PR with exact commit/file manifest and evidence.
6. Merge only after required checks pass on the exact PR head; verify the exact merge SHA on main.
7. For release stabilization, create `release/<version>` from a verified main baseline and freeze scope. A release fix is cherry-picked into main as a separate feature/hotfix PR; it is not merged back as a release branch.

## Inventory and drift

Every branch must be classified by prefix, purpose, base SHA, head SHA, last update, open PR(s), dependent branches and lifecycle status:

- `ACTIVE`: work in progress with a named acceptance target.
- `READY_FOR_REVIEW`: scope complete; PR opened.
- `BLOCKED`: exact blocker and next action recorded.
- `MERGED_PENDING_VERIFY`: merged but post-merge checks not complete.
- `VERIFIED`: merged and post-merge evidence recorded.
- `FROZEN`: release or archive branch; no routine writes.
- `STALE_REVIEW_REQUIRED`: no recent activity or unclear owner; do not delete automatically.

Detect drift against the latest main using ahead/behind comparison. Rebase/merge updates must not rewrite main. Never delete a branch that contains unmerged work, is referenced by an open PR, is a source for another active branch, or is required for release provenance.

## Enforcement boundary

- The workflow rejects disallowed PR source prefixes and validates promotion manifests.
- GitHub rulesets/branch protection must separately require the policy check and all quality/security checks, block force pushes/deletions, and require PRs.
- If repository administration endpoints are unavailable, enforcement status is `UNKNOWN`; do not claim the policy is mandatory merely because the workflow file exists.
- Workflow bypass, skipped required checks, auto-merge without all gates and direct pushes to main are prohibited by this project policy.
