# WP-15F — Local typed settings foundation

**Status:** implementation slice on `feat/wp15f-local-settings-foundation`; not accepted as a complete WP-15F delivery.

## Implemented in this slice

The local CAD Generator host can create a SQLite-backed settings store at
`settings.sqlite3` and expose it through its existing authenticated,
IPv4-loopback-only API.

Initial host-defined settings:

| Key | Type | Default | Bounds |
|---|---|---|---|
| `control_center.theme` | enum | `dark` | `dark`, `light` |
| `control_center.workspace_page_size` | integer | `50` | 10–200 |

The API exposes:

- `GET /v1/settings` — typed definitions, effective values and revisions.
- `GET /v1/settings/{key}` — one setting.
- `PUT /v1/settings/{key}` — compare-and-swap update using `expected_revision`.
- `GET /v1/settings/{key}/history` — append-only revision history.
- `POST /v1/settings/{key}/restore` — restore an earlier value as a new revision.

The SQLite store uses a schema version, a transactionally updated current-value
table, immutable revision history and a SHA-256 hash chain. Writes fail on stale
revisions. Restore never rewrites or deletes earlier history. Startup verifies
the history chain and the current-value projection.

## Explicit security boundary

- Settings are stored locally in the per-user data directory; no cloud service
  or external database is introduced.
- The API inherits the existing loopback and bearer-token boundary.
- Only host-defined, typed, non-secret values are accepted.
- Secret definitions are rejected. The API explicitly reports that no
  OS-backed secret provider is configured; it does not store tokens/passwords
  in plaintext or pretend that redaction is secret management.
- Audit events record request metadata and setting paths, not submitted values.
- The hash chain detects accidental or unsophisticated modification. It is not
  an authenticated trust anchor against a privileged actor who can rewrite the
  database and recompute the chain.

## Remaining WP-15F acceptance

- Control Center settings UI and browser E2E.
- OS-backed secret-provider integration and secret lifecycle.
- Typed setting migrations across future schema versions, rollback policy and
  owner acceptance.
- Settings ownership/authorization beyond the current single local bearer
  boundary, where required by a multi-user host.

This slice does not close WP-15F or claim full Control Center completion.
