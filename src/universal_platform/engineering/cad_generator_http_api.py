"""Loopback-only, bearer-authenticated HTTP adapter for the CAD generator.

Importing this module never opens a socket. Call create_cad_generator_http_server
and explicitly invoke serve_forever() to start the local service.
"""
from __future__ import annotations

import hmac
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from math import isfinite
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from universal_platform.hardware import check_electrical_rules
from universal_platform.hardware.schematic import SchematicModel
from universal_platform.hardware.schematic_layout import (
    SchematicLayout,
    render_schematic_svg,
)
from universal_platform.hardware.schematic_layout_store import (
    SchematicLayoutRevisionConflict,
    SQLiteSchematicLayoutStore,
)
from universal_platform.hardware.schematic_store import (
    SchematicRevisionConflict,
    SchematicStoreIntegrityError,
    SQLiteSchematicStore,
)

from .app_registry import AppRegistry, create_builtin_app_registry
from .cad_generator_service import CADGeneratorService
from .cad_generator_templates import build_polygon_extrusion_history
from .errors import InvalidModelError
from .feature_artifact_store import FeatureArtifactCacheIntegrityError
from .feature_history import FeatureKind, FeatureNode
from .feature_history_store import (
    FeatureHistoryMergeConflictError,
    FeatureHistoryNavigationUnavailable,
    FeatureHistoryRevisionConflict,
    FeatureHistoryStoreIntegrityError,
)
from .module_registry import ModuleRegistry
from .settings_store import (
    SettingNotFoundError,
    SettingsRevisionConflict,
    SettingsStoreIntegrityError,
    SQLiteSettingsStore,
)
from .shared_request_id import REQUEST_ID_PATTERN, resolve_request_id
from .workspace_store import (
    SQLiteWorkspaceStore,
    WorkspaceNotFoundError,
    WorkspaceRevisionConflict,
    WorkspaceStoreIntegrityError,
)

_HISTORY_ID = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_REQUEST_ID = REQUEST_ID_PATTERN
_MAX_BODY_DEFAULT = 1_048_576
_AUDIT_SCHEMA_VERSION = 1


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number is not allowed: {value}")


def _parse_feature_node(value: object) -> FeatureNode:
    required = {"feature_id", "kind", "input_feature_ids", "parameters"}
    if not isinstance(value, dict) or set(value) != required:
        raise _HTTPError(
            400, "INVALID_FEATURE",
            "feature must contain exactly feature_id, kind, input_feature_ids and parameters",
        )
    if not isinstance(value["input_feature_ids"], list) or not isinstance(value["parameters"], dict):
        raise _HTTPError(400, "INVALID_FEATURE", "feature inputs must be an array and parameters must be an object")
    try:
        kind = FeatureKind(value["kind"])
    except (TypeError, ValueError) as exc:
        raise _HTTPError(400, "INVALID_FEATURE", "feature kind is unsupported") from exc
    return FeatureNode.create(
        value["feature_id"], kind, tuple(value["input_feature_ids"]), value["parameters"]
    )


class CADAPIAuditIntegrityError(RuntimeError):
    """Raised when the append-only local API audit chain is invalid."""


class SQLiteCADAPIAuditLog:
    """Explicit local SQLite audit log with a SHA-256 append-only hash chain.

    Request bodies, bearer tokens and other credentials are never accepted by
    this API. Audit rows contain only method, normalized path, request ID,
    peer address, event kind, status and outcome.
    """

    def __init__(self, database_path: str | Path):
        raw = str(database_path)
        if not raw.strip() or raw in {":memory:", ""} or raw.startswith("file:"):
            raise ValueError("audit database_path must be an explicit filesystem path")
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=5.0, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _AUDIT_SCHEMA_VERSION:
                raise CADAPIAuditIntegrityError("audit database schema is newer than this implementation")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS cad_api_audit (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_json TEXT NOT NULL,
                    previous_sha256 TEXT,
                    event_sha256 TEXT NOT NULL UNIQUE
                )"""
            )
            connection.execute(f"PRAGMA user_version = {_AUDIT_SCHEMA_VERSION}")

    def append(
        self, *, request_id: str, event: str, method: str, path: str,
        peer: str, status: int | None = None, outcome: str | None = None,
    ) -> str:
        record = {
            "timestamp": datetime.now(UTC).isoformat(),
            "request_id": request_id,
            "event": event,
            "method": method,
            "path": path,
            "peer": peer,
            "status": status,
            "outcome": outcome,
        }
        encoded = _canonical_json(record)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT event_sha256 FROM cad_api_audit ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            previous = row[0] if row else None
            digest = sha256(((previous or "") + encoded).encode("utf-8")).hexdigest()
            connection.execute(
                "INSERT INTO cad_api_audit(event_json, previous_sha256, event_sha256) VALUES (?, ?, ?)",
                (encoded, previous, digest),
            )
            connection.execute("COMMIT")
        return digest

    def verify(self) -> bool:
        previous: str | None = None
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT event_json, previous_sha256, event_sha256 "
                "FROM cad_api_audit ORDER BY sequence"
            ).fetchall()
        for encoded, stored_previous, stored_digest in rows:
            if stored_previous != previous:
                return False
            expected = sha256(((previous or "") + encoded).encode("utf-8")).hexdigest()
            if not hmac.compare_digest(expected, stored_digest):
                return False
            try:
                parsed = json.loads(encoded)
                if _canonical_json(parsed) != encoded:
                    return False
            except (TypeError, ValueError):
                return False
            previous = stored_digest
        return True

    def count(self) -> int:
        with closing(self._connect()) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM cad_api_audit").fetchone()[0])

    def recent(self, limit: int = 50) -> tuple[dict[str, Any], ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("audit event limit must be an integer between 1 and 200")
        with self._lock:
            if not self.verify():
                raise CADAPIAuditIntegrityError("audit history failed hash-chain verification")
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    "SELECT sequence, event_json, event_sha256 "
                    "FROM cad_api_audit ORDER BY sequence DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return tuple(
            {"sequence": sequence, **json.loads(encoded), "event_sha256": digest}
            for sequence, encoded, digest in rows
        )


class _CADGeneratorRequestHandler(BaseHTTPRequestHandler):
    server_version = "UniversalPlatformCADAPI/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(self.server.request_timeout_seconds)

    def log_message(self, format: str, *args: object) -> None:
        # Do not emit request headers, paths with query strings, or credentials.
        return

    def do_GET(self) -> None:
        self._handle_request()

    def do_POST(self) -> None:
        self._handle_request()

    def do_PUT(self) -> None:
        self._handle_request()

    def do_PATCH(self) -> None:
        self._handle_request()

    def do_DELETE(self) -> None:
        self._handle_request()

    def _send_static(self, status: int, asset: tuple[str, bytes], request_id: str) -> None:
        content_type, content = asset
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        self.send_header("X-Request-ID", request_id)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(content)
        self.close_connection = True

    def _send_json(
        self, status: int, payload: dict[str, Any], *, request_id: str
    ) -> None:
        encoded = _canonical_json(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Request-ID", request_id)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True

    def _authorized(self) -> bool:
        supplied = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if not supplied.startswith(prefix):
            return False
        return hmac.compare_digest(
            supplied[len(prefix):], self.server.bearer_token
        )

    def _check_local_request(self) -> bool:
        if self.client_address[0] != "127.0.0.1":
            return False
        expected_host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host", "").lower() != expected_host:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{expected_host}":
            return False
        return self.headers.get("Transfer-Encoding") is None

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise _HTTPError(415, "UNSUPPORTED_MEDIA_TYPE", "Content-Type must be application/json")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise _HTTPError(411, "LENGTH_REQUIRED", "Content-Length is required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise _HTTPError(400, "INVALID_CONTENT_LENGTH", "Content-Length must be an integer") from exc
        if length < 0:
            raise _HTTPError(400, "INVALID_CONTENT_LENGTH", "Content-Length must be non-negative")
        if length > self.server.max_request_bytes:
            raise _HTTPError(413, "REQUEST_TOO_LARGE", "Request body exceeds the configured limit")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _HTTPError(400, "INCOMPLETE_BODY", "Request body is incomplete")
        try:
            value = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise _HTTPError(400, "INVALID_JSON", "Request body must be strict UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise _HTTPError(400, "INVALID_JSON_SHAPE", "Request body must be a JSON object")
        return value

    def _platform_status_payload(self) -> dict[str, Any]:
        workspace_component = {
            "id": "workspaces",
            "status": "UNKNOWN",
            "reason": "No platform workspace service is configured on this host.",
        }
        if self.server.workspace_store is not None:
            self.server.workspace_store.list(limit=1)
            workspace_component = {
                "id": "workspaces",
                "status": "READY",
                "evidence": "The configured durable workspace metadata store completed an authenticated read.",
            }
        settings_component = {
            "id": "settings",
            "status": "UNKNOWN",
            "reason": "No local settings store is configured on this host.",
        }
        if self.server.settings_store is not None:
            self.server.settings_store.list()
            settings_component = {
                "id": "settings",
                "status": "READY",
                "evidence": "The typed local settings store completed an authenticated read and integrity verification at startup.",
            }
        audit_verified = self.server.audit_log.verify()
        audit_component = {
            "id": "audit-browser",
            "status": "READY" if audit_verified else "FAIL",
        }
        if audit_verified:
            audit_component["evidence"] = (
                "The append-only local API audit history passed hash-chain verification and is queryable."
            )
        else:
            audit_component["reason"] = (
                "The local API audit history failed hash-chain verification."
            )
        return {
            "status": "PARTIAL",
            "api_version": "1.0",
            "components": [
                {
                    "id": "cad-generator",
                    "status": "READY",
                    "evidence": "The authenticated platform status request reached the CAD Generator API host.",
                },
                {
                    "id": "module-runtime",
                    "status": "UNKNOWN",
                    "reason": "ModuleRuntime is not wired into this CAD Generator server host.",
                },
                workspace_component,
                settings_component,
                {
                    "id": "jobs",
                    "status": "UNKNOWN",
                    "reason": "No platform job service is configured on this host.",
                },
                {
                    "id": "diagnostics",
                    "status": "READY",
                    "evidence": "A local diagnostic snapshot can be generated; unconfigured sources remain explicitly UNKNOWN.",
                },
                audit_component,
                {
                    "id": "physical-device-io",
                    "status": "UNSUPPORTED",
                    "reason": "This host does not expose physical device control.",
                },
            ],
            "limitations": [
                "This is a truthful integration inventory, not a platform-wide health guarantee.",
                "UNKNOWN components were not probed and must not be treated as READY.",
                "CAD Generator READY describes only this authenticated API host.",
            ],
        }

    def _diagnostics_payload(self) -> dict[str, Any]:
        platform = self._platform_status_payload()
        components = platform["components"]
        audit_component = next(item for item in components if item["id"] == "audit-browser")
        audit_verified = audit_component["status"] == "READY"
        unknown_components = [
            item["id"] for item in components if item["status"] in {"UNKNOWN", "UNSUPPORTED"}
        ]
        return {
            "schema_version": "1.0",
            "generated_at": datetime.now(UTC).isoformat(),
            "status": "PARTIAL" if audit_verified else "DEGRADED",
            "components": components,
            "audit_log": {
                "status": "VERIFIED" if audit_verified else "FAILED",
                "event_count": self.server.audit_log.count(),
            },
            "host_resources": {
                "status": "UNKNOWN",
                "reason": "No OS-backed CPU, memory or disk metrics collector is configured on this host.",
            },
            "runtime_health": {
                "status": "UNKNOWN",
                "reason": "No runtime resource registry or health provider is attached to this API host.",
            },
            "log_analysis": {
                "status": "UNKNOWN",
                "reason": "No approved runtime log source is configured for analysis.",
            },
            "unknown_components": unknown_components,
            "limitations": [
                "This report covers only components registered with the local CAD Generator host.",
                "Host resource metrics, runtime health and log analysis are UNKNOWN until their providers are configured.",
                "A VERIFIED audit chain establishes integrity of recorded events, not the truth of external system state.",
            ],
        }

    def _dispatch(self) -> tuple[int, dict[str, Any]]:
        if self.command not in {"GET", "POST", "PUT"}:
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Only GET, POST and PUT are supported")
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        if parsed.query and self.command != "GET":
            raise _HTTPError(400, "UNEXPECTED_QUERY", "Query parameters are only accepted on GET")
        if self.command == "GET" and path == "/health":
            return 200, {"status": "READY", "service": "cad-generator", "api_version": "1.0"}

        if path == "/v1/schematics" or path.startswith("/v1/schematics/"):
            store = self.server.schematic_store
            if store is None:
                raise _HTTPError(503, "SCHEMATIC_STORE_UNAVAILABLE", "No durable schematic store is configured on this host")
            if parsed.query and self.command != "GET":
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Schematic writes do not accept query parameters")
            if path == "/v1/schematics":
                if self.command != "GET":
                    raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Schematic collection supports GET only")
                query = parse_qs(parsed.query, keep_blank_values=True)
                if set(query) - {"limit"} or len(query.get("limit", [])) > 1:
                    raise _HTTPError(400, "INVALID_QUERY", "Schematic collection accepts only one limit parameter")
                try:
                    limit = int(query.get("limit", ["100"])[0])
                except ValueError as exc:
                    raise _HTTPError(400, "INVALID_LIMIT", "limit must be an integer") from exc
                documents = store.list(limit=limit)
                return 200, {"schema_version": "1.0", "schematics": list(documents), "count": len(documents)}
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Schematic detail routes do not accept query parameters")
            schematic_id = path[len("/v1/schematics/"):]
            if schematic_id.endswith("/layout"):
                base_id = schematic_id[:-7].rstrip("/")
                if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", base_id):
                    raise _HTTPError(400, "INVALID_SCHEMATIC_ID", "schematic_id must be a stable lowercase identifier")
                if self.command not in {"GET", "PUT"}:
                    raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Layout route supports GET and PUT")
                layout_store = self.server.schematic_layout_store
                if layout_store is None:
                    raise _HTTPError(503, "SCHEMATIC_LAYOUT_STORE_UNAVAILABLE", "No durable schematic layout store is configured")
                if self.command == "GET":
                    try:
                        return 200, layout_store.get(base_id)
                    except KeyError as exc:
                        raise _HTTPError(404, "SCHEMATIC_LAYOUT_NOT_FOUND", "No saved layout exists for this schematic") from exc
                body = self._read_json()
                if set(body) != {"layout", "expected_revision"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "Layout writes require exactly layout and expected_revision")
                try:
                    schematic_document = store.get(base_id)
                except KeyError as exc:
                    raise _HTTPError(404, "SCHEMATIC_NOT_FOUND", "Save the schematic before saving its layout") from exc
                try:
                    layout = SchematicLayout.from_dict(body["layout"])
                    render_schematic_svg(SchematicModel.from_dict(schematic_document["schematic"]), layout)
                    return 200, layout_store.save(base_id, layout, expected_revision=body["expected_revision"])
                except SchematicLayoutRevisionConflict as exc:
                    raise _HTTPError(409, "SCHEMATIC_LAYOUT_REVISION_CONFLICT", str(exc)) from exc
                except (InvalidModelError, TypeError, ValueError) as exc:
                    raise _HTTPError(400, "INVALID_SCHEMATIC_LAYOUT", str(exc)) from exc
            if schematic_id.endswith("/erc"):
                base_id = schematic_id[:-4].rstrip("/")
                if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", base_id):
                    raise _HTTPError(400, "INVALID_SCHEMATIC_ID", "schematic_id must be a stable lowercase identifier")
                if self.command != "POST":
                    raise _HTTPError(405, "METHOD_NOT_ALLOWED", "ERC route supports POST only")
                body = self._read_json()
                if body:
                    raise _HTTPError(400, "INVALID_FIELDS", "ERC requests accept an empty JSON object")
                try:
                    document = store.get(base_id)
                except KeyError as exc:
                    raise _HTTPError(404, "SCHEMATIC_NOT_FOUND", "The requested schematic does not exist") from exc
                model = SchematicModel.from_dict(document["schematic"])
                return 200, {
                    "schematic_id": base_id,
                    "revision": document["revision"],
                    "result": check_electrical_rules(model).to_dict(),
                }
            if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", schematic_id):
                raise _HTTPError(400, "INVALID_SCHEMATIC_ID", "schematic_id must be a stable lowercase identifier")
            if self.command == "GET":
                try:
                    return 200, store.get(schematic_id)
                except KeyError as exc:
                    raise _HTTPError(404, "SCHEMATIC_NOT_FOUND", "The requested schematic does not exist") from exc
            if self.command == "PUT":
                body = self._read_json()
                if set(body) != {"schematic", "expected_revision"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "Schematic writes require exactly schematic and expected_revision")
                expected_revision = body["expected_revision"]
                if expected_revision is not None and (
                    isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1
                ):
                    raise _HTTPError(400, "INVALID_REVISION", "expected_revision must be null or a positive integer")
                model = SchematicModel.from_dict(body["schematic"])
                try:
                    return 200, store.save(schematic_id, model, expected_revision=expected_revision)
                except SchematicRevisionConflict as exc:
                    raise _HTTPError(409, "SCHEMATIC_REVISION_CONFLICT", str(exc)) from exc
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Schematic detail routes support GET and PUT")

        if path == "/v1/apps" or path.startswith("/v1/apps/"):
            if self.command != "GET":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "The application registry is read-only")
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Application registry routes do not accept query parameters")
            registry = self.server.app_registry
            if path == "/v1/apps":
                return 200, registry.snapshot()
            app_id = path[len("/v1/apps/"):]
            if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", app_id):
                raise _HTTPError(400, "INVALID_APP_ID", "app_id must be a stable lowercase kebab-case identifier")
            try:
                return 200, {"app": registry.get(app_id).to_dict(), "schema_version": registry.SCHEMA_VERSION}
            except KeyError as exc:
                raise _HTTPError(404, "APP_NOT_FOUND", "The requested application is not registered") from exc

        catalogue_collection_paths = {"/v1/modules", "/v1/functions", "/v1/tools"}
        if (path in catalogue_collection_paths or path.startswith("/v1/modules/")) and self.command != "GET":
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "The capability catalogue is read-only")
        if self.command == "GET" and path in catalogue_collection_paths and parsed.query:
            raise _HTTPError(400, "UNEXPECTED_QUERY", "Capability catalogue routes do not accept query parameters")

        if self.command == "GET" and path == "/v1/modules":
            registry = self.server.module_registry
            if registry is None:
                raise _HTTPError(503, "MODULE_REGISTRY_UNAVAILABLE", "No module registry is configured on this host")
            modules = [
                {
                    **manifest.to_dict(),
                    "registration_status": "REGISTERED",
                    "execution_status": "NOT_ENABLED_BY_CATALOGUE",
                }
                for manifest in registry.list_modules()
            ]
            try:
                dependency_order = list(registry.dependency_order())
                dependency_status = "PASS"
                dependency_reason = None
            except InvalidModelError:
                dependency_order = None
                dependency_status = "FAIL"
                dependency_reason = "The registered module dependency graph is invalid."
            return 200, {
                "schema_version": registry.SCHEMA_VERSION,
                "modules": modules,
                "count": len(modules),
                "dependency_order": dependency_order,
                "dependency_status": dependency_status,
                "dependency_reason": dependency_reason,
                "limitations": [
                    "The catalogue exposes validated metadata only; it does not load or invoke module code.",
                    "Registration does not grant permissions or establish runtime readiness.",
                    "Execution requires a separately configured and host-authorized runtime.",
                ],
            }

        if self.command == "GET" and path.startswith("/v1/modules/"):
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Module detail routes do not accept query parameters")
            registry = self.server.module_registry
            if registry is None:
                raise _HTTPError(503, "MODULE_REGISTRY_UNAVAILABLE", "No module registry is configured on this host")
            module_id = path[len("/v1/modules/"):]
            if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", module_id):
                raise _HTTPError(400, "INVALID_MODULE_ID", "module_id must be a stable lowercase identifier")
            try:
                manifest = registry.get(module_id)
            except InvalidModelError as exc:
                raise _HTTPError(404, "MODULE_NOT_FOUND", "The requested module is not registered") from exc
            return 200, {
                "module": manifest.to_dict(),
                "registration_status": "REGISTERED",
                "execution_status": "NOT_ENABLED_BY_CATALOGUE",
                "limitations": [
                    "This endpoint returns module metadata only.",
                    "No permission grant, code loading or operation invocation is performed.",
                ],
            }

        if self.command == "GET" and path == "/v1/functions":
            registry = self.server.module_registry
            if registry is None:
                raise _HTTPError(503, "MODULE_REGISTRY_UNAVAILABLE", "No module registry is configured on this host")
            functions = []
            for manifest in registry.list_modules():
                for operation in sorted(manifest.operations, key=lambda item: item.operation_id):
                    functions.append({
                        "function_id": f"{manifest.module_id}:{operation.operation_id}",
                        "module_id": manifest.module_id,
                        "module_version": manifest.version,
                        "domain": manifest.domain,
                        "maturity": manifest.maturity,
                        "operation": operation.to_dict(),
                        "registration_status": "REGISTERED",
                        "execution_status": "NOT_ENABLED_BY_CATALOGUE",
                    })
            return 200, {
                "schema_version": registry.SCHEMA_VERSION,
                "functions": functions,
                "count": len(functions),
                "limitations": [
                    "Functions are declared module operations, not remotely invokable endpoints.",
                    "No UI action can grant permissions or bypass the host runtime.",
                ],
            }

        if self.command == "GET" and path == "/v1/tools":
            return 200, {
                "schema_version": "1.0",
                "status": "UNKNOWN",
                "tools": [],
                "count": 0,
                "reason": "No separately governed tool registry is configured on this host.",
                "limitations": ["No tools are advertised as executable."],
            }

        if path in {"/v1/platform/status", "/v1/diagnostics", "/v1/activity"} and self.command != "GET":
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Platform diagnostics and activity routes are read-only")

        if self.command == "GET" and path == "/v1/platform/status":
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Platform status does not accept query parameters")
            return 200, self._platform_status_payload()

        if self.command == "GET" and path == "/v1/diagnostics":
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "Diagnostics does not accept query parameters")
            return 200, self._diagnostics_payload()

        if self.command == "GET" and path == "/v1/activity":
            query = parse_qs(parsed.query, keep_blank_values=True)
            if set(query) - {"limit"} or len(query.get("limit", [])) > 1:
                raise _HTTPError(400, "INVALID_QUERY", "Activity accepts only one limit parameter")
            try:
                limit = int(query.get("limit", ["25"])[0])
            except ValueError as exc:
                raise _HTTPError(400, "INVALID_LIMIT", "Activity limit must be an integer") from exc
            if not 1 <= limit <= 200:
                raise _HTTPError(400, "INVALID_LIMIT", "Activity limit must be between 1 and 200")
            events = self.server.audit_log.recent(limit=limit)
            safe_events = [
                {
                    "sequence": item["sequence"],
                    "timestamp": item["timestamp"],
                    "request_id": item["request_id"],
                    "event": item["event"],
                    "method": item["method"],
                    "path": item["path"],
                    "status": item["status"],
                    "outcome": item["outcome"],
                }
                for item in events
            ]
            return 200, {
                "schema_version": "1.0",
                "audit_integrity": "VERIFIED",
                "limit": limit,
                "count": len(safe_events),
                "events": safe_events,
            }

        if path == "/v1/settings":
            store = self.server.settings_store
            if store is None:
                raise _HTTPError(503, "SETTINGS_STORE_UNAVAILABLE", "Settings storage is not configured on this host")
            if self.command != "GET" or parsed.query:
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET on the settings collection without query parameters")
            records = {item.key: item.to_dict() for item in store.list()}
            definitions = []
            for definition in store.schema():
                definitions.append({**definition, **records[definition["key"]]})
            return 200, {
                "schema_version": "1.0",
                "settings": definitions,
                "secret_settings": {
                    "supported": False,
                    "reason": "No OS-backed secret provider is configured; secret values are not stored by this service.",
                },
            }

        settings_prefix = "/v1/settings/"
        if path.startswith(settings_prefix):
            store = self.server.settings_store
            if store is None:
                raise _HTTPError(503, "SETTINGS_STORE_UNAVAILABLE", "Settings storage is not configured on this host")
            remainder = path[len(settings_prefix):]
            parts = remainder.split("/")
            if not parts[0] or len(parts) > 2:
                raise _HTTPError(404, "NOT_FOUND", "Setting route was not found")
            key = parts[0]
            if len(parts) == 1 and self.command == "GET":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Setting item routes do not accept query parameters")
                record = store.get(key)
                definition = next(item for item in store.schema() if item["key"] == key)
                return 200, {"setting": {**definition, **record.to_dict()}}
            if len(parts) == 1 and self.command == "PUT":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Setting item routes do not accept query parameters")
                body = self._read_json()
                if set(body) != {"value", "expected_revision"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "Setting update requires exactly value and expected_revision")
                record = store.update(
                    key, body["value"], expected_revision=body["expected_revision"]
                )
                return 200, {"setting": record.to_dict()}
            if len(parts) == 2 and parts[1] == "history" and self.command == "GET":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Setting history routes do not accept query parameters")
                return 200, {
                    "key": key,
                    "history": [item.to_dict() for item in store.history(key)],
                }
            if len(parts) == 2 and parts[1] == "restore" and self.command == "POST":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Setting restore routes do not accept query parameters")
                body = self._read_json()
                if set(body) != {"target_revision", "expected_revision"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "Setting restore requires exactly target_revision and expected_revision")
                record = store.restore(
                    key,
                    target_revision=body["target_revision"],
                    expected_revision=body["expected_revision"],
                )
                return 200, {"setting": record.to_dict()}
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Setting route method is not supported")

        if path == "/v1/workspaces":
            store = self.server.workspace_store
            if store is None:
                raise _HTTPError(503, "WORKSPACE_STORE_UNAVAILABLE", "Workspace storage is not configured on this host")
            if self.command == "GET":
                query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
                if set(query) - {"limit", "offset"} or any(len(values) != 1 for values in query.values()):
                    raise _HTTPError(400, "INVALID_QUERY", "Only one optional limit and offset parameter are supported")
                raw_limit = query.get("limit", ["100"])[0]
                raw_offset = query.get("offset", ["0"])[0]
                try:
                    limit = int(raw_limit)
                    offset = int(raw_offset)
                except ValueError as exc:
                    raise _HTTPError(400, "INVALID_PAGINATION", "limit and offset must be decimal integers") from exc
                if str(limit) != raw_limit or not 1 <= limit <= 500:
                    raise _HTTPError(400, "INVALID_LIMIT", "limit must be an integer from 1 through 500")
                if str(offset) != raw_offset or not 0 <= offset <= 1_000_000:
                    raise _HTTPError(400, "INVALID_OFFSET", "offset must be an integer from 0 through 1000000")
                records, has_more = store.list_page(limit=limit, offset=offset)
                return 200, {
                    "workspaces": [record.to_dict() for record in records],
                    "count": len(records),
                    "limit": limit,
                    "offset": offset,
                    "has_more": has_more,
                }
            if self.command == "POST":
                body = self._read_json()
                allowed = {"name", "description", "metadata"}
                if not {"name"} <= set(body) or set(body) - allowed:
                    raise _HTTPError(400, "INVALID_FIELDS", "Workspace creation requires name and optional description and metadata")
                if "description" in body and not isinstance(body["description"], str):
                    raise _HTTPError(400, "INVALID_DESCRIPTION", "description must be a string")
                if "metadata" in body and not isinstance(body["metadata"], dict):
                    raise _HTTPError(400, "INVALID_METADATA", "metadata must be an object")
                record = store.create(
                    body["name"],
                    description=body.get("description", ""),
                    metadata=body.get("metadata"),
                )
                return 201, {"workspace": record.to_dict()}
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET or POST on the workspace collection")

        workspace_prefix = "/v1/workspaces/"
        if path.startswith(workspace_prefix):
            store = self.server.workspace_store
            if store is None:
                raise _HTTPError(503, "WORKSPACE_STORE_UNAVAILABLE", "Workspace storage is not configured on this host")
            workspace_id = path[len(workspace_prefix):]
            if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", workspace_id):
                raise _HTTPError(400, "INVALID_WORKSPACE_ID", "workspace_id must be a canonical UUID")
            if self.command == "GET":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Workspace item routes do not accept query parameters")
                return 200, {"workspace": store.get(workspace_id).to_dict()}
            if self.command == "PUT":
                if parsed.query:
                    raise _HTTPError(400, "UNEXPECTED_QUERY", "Workspace item routes do not accept query parameters")
                body = self._read_json()
                required = {"expected_revision", "name", "description", "metadata"}
                if set(body) != required:
                    raise _HTTPError(400, "INVALID_FIELDS", "Workspace update requires exactly expected_revision, name, description and metadata")
                if not isinstance(body["description"], str):
                    raise _HTTPError(400, "INVALID_DESCRIPTION", "description must be a string")
                if not isinstance(body["metadata"], dict):
                    raise _HTTPError(400, "INVALID_METADATA", "metadata must be an object")
                record = store.update(
                    workspace_id,
                    expected_revision=body["expected_revision"],
                    name=body["name"],
                    description=body["description"],
                    metadata=body["metadata"],
                )
                return 200, {"workspace": record.to_dict()}
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET or PUT on a workspace item")

        if self.command == "POST" and path == "/v1/templates/polygon-extrusion":
            body = self._read_json()
            required = {"history_id", "points", "height"}
            if set(body) not in (required, required | {"length_unit"}):
                raise _HTTPError(
                    400, "INVALID_FIELDS",
                    "Expected history_id, points, height and optional length_unit",
                )
            history = build_polygon_extrusion_history(
                body["history_id"], body["points"],
                height=body["height"], length_unit=body.get("length_unit", "mm"),
            )
            return 200, {
                "template": "polygon-extrusion-v1",
                "history": history.to_dict(),
                "limitations": [
                    "Straight-edge closed polygon only; no arcs, splines or construction geometry",
                    "Vertices are fixed by explicit X/Y constraints; no automatic constraint inference",
                    "Self-intersection and solid validity are decided by the regeneration pipeline",
                    "Maximum 64 vertices; this is not a general CAD kernel",
                ],
            }

        prefix = "/v1/histories/"
        if self.command == "POST" and path == "/v1/histories":
            body = self._read_json()
            if set(body) != {"history", "expected_revision"}:
                raise _HTTPError(400, "INVALID_FIELDS", "Expected exactly history and expected_revision")
            expected = body["expected_revision"]
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                raise _HTTPError(400, "INVALID_REVISION", "expected_revision must be a non-negative integer")
            if not isinstance(body["history"], dict):
                raise _HTTPError(400, "INVALID_HISTORY", "history must be a JSON object")
            history_id = body["history"].get("history_id")
            if not isinstance(history_id, str) or not _HISTORY_ID.fullmatch(history_id):
                raise _HTTPError(400, "INVALID_HISTORY_ID", "history ID must use lowercase letters, digits, dot, underscore or hyphen")
            revision = self.server.generator_service.save_snapshot(
                body["history"], expected_revision=expected
            )
            return 201, {
                "history_id": revision.history_id,
                "revision": revision.revision,
                "parent_sha256": revision.parent_sha256,
                "content_sha256": revision.content_sha256,
                "created_at": revision.created_at,
            }

        if not path.startswith(prefix):
            raise _HTTPError(404, "NOT_FOUND", "Route was not found")
        remainder = path[len(prefix):]
        parts = remainder.split("/")
        history_id = parts[0]
        if not _HISTORY_ID.fullmatch(history_id):
            raise _HTTPError(400, "INVALID_HISTORY_ID", "history ID is invalid")

        if self.command == "GET" and len(parts) == 2 and parts[1] == "branches":
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "This route does not accept query parameters")
            branches = self.server.generator_service.list_history_branches(history_id)
            return 200, {
                "root_history_id": history_id,
                "branches": [branch.to_dict() for branch in branches],
            }

        if self.command == "POST" and len(parts) == 2 and parts[1] == "branches":
            body = self._read_json()
            allowed = {"branch_history_id", "branch_name", "fork_revision"}
            if set(body) not in (
                {"branch_history_id", "branch_name"},
                allowed,
            ):
                raise _HTTPError(
                    400, "INVALID_FIELDS",
                    "Branch creation requires branch_history_id, branch_name and optional fork_revision",
                )
            branch_id = body["branch_history_id"]
            branch_name = body["branch_name"]
            if not isinstance(branch_id, str) or not _HISTORY_ID.fullmatch(branch_id):
                raise _HTTPError(400, "INVALID_HISTORY_ID", "branch_history_id is invalid")
            if not isinstance(branch_name, str):
                raise _HTTPError(400, "INVALID_BRANCH_NAME", "branch_name must be a string")
            fork_revision = body.get("fork_revision")
            if fork_revision is not None and (
                isinstance(fork_revision, bool) or not isinstance(fork_revision, int) or fork_revision < 1
            ):
                raise _HTTPError(400, "INVALID_REVISION", "fork_revision must be a positive integer")
            branch = self.server.generator_service.fork_history(
                history_id,
                branch_history_id=branch_id,
                branch_name=branch_name,
                revision=fork_revision,
            )
            return 201, branch.to_dict()

        if self.command == "POST" and len(parts) == 2 and parts[1] == "merge":
            body = self._read_json()
            required = {
                "source_branch_history_id", "expected_source_revision", "expected_target_revision"
            }
            if set(body) != required:
                raise _HTTPError(
                    400, "INVALID_FIELDS",
                    "Merge requires source_branch_history_id, expected_source_revision and expected_target_revision",
                )
            source_id = body["source_branch_history_id"]
            if not isinstance(source_id, str) or not _HISTORY_ID.fullmatch(source_id):
                raise _HTTPError(400, "INVALID_HISTORY_ID", "source_branch_history_id is invalid")
            source_expected = body["expected_source_revision"]
            target_expected = body["expected_target_revision"]
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 1
                for value in (source_expected, target_expected)
            ):
                raise _HTTPError(400, "INVALID_REVISION", "expected source and target revisions must be positive integers")
            revision = self.server.generator_service.merge_history_branch(
                source_id,
                history_id,
                expected_source_revision=source_expected,
                expected_target_revision=target_expected,
            )
            return 201, {
                "history_id": revision.history_id,
                "revision": revision.revision,
                "parent_sha256": revision.parent_sha256,
                "content_sha256": revision.content_sha256,
                "created_at": revision.created_at,
                "operation": revision.operation,
                "merge_provenance": revision.merge_provenance.to_dict() if revision.merge_provenance else None,
            }

        if self.command == "GET" and len(parts) == 2 and parts[1] == "navigation":
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "This route does not accept query parameters")
            return 200, self.server.generator_service.get_navigation_state(history_id).to_dict()

        if self.command == "GET" and len(parts) == 2 and parts[1] == "revisions":
            if parsed.query:
                raise _HTTPError(400, "UNEXPECTED_QUERY", "This route does not accept query parameters")
            return 200, {
                "history_id": history_id,
                "revisions": list(self.server.generator_service.list_revisions(history_id)),
            }

        if self.command == "GET" and len(parts) == 1:
            query = parse_qs(parsed.query, strict_parsing=True)
            if set(query) - {"revision"} or any(len(values) != 1 for values in query.values()):
                raise _HTTPError(400, "INVALID_QUERY", "Only one revision parameter is supported")
            revision_number: int | None = None
            if "revision" in query:
                try:
                    revision_number = int(query["revision"][0])
                except ValueError as exc:
                    raise _HTTPError(400, "INVALID_REVISION", "revision must be a positive integer") from exc
                if revision_number < 1:
                    raise _HTTPError(400, "INVALID_REVISION", "revision must be a positive integer")
            revision = self.server.generator_service.get_revision(
                history_id, revision=revision_number
            )
            return 200, {
                "history_id": revision.history_id,
                "revision": revision.revision,
                "parent_sha256": revision.parent_sha256,
                "content_sha256": revision.content_sha256,
                "created_at": revision.created_at,
                "operation": revision.operation,
                "merge_provenance": revision.merge_provenance.to_dict() if revision.merge_provenance else None,
                "history": revision.history.to_dict(),
            }

        if self.command == "POST" and len(parts) == 2 and parts[1] in {"undo", "redo"}:
            body = self._read_json()
            if set(body) != {"expected_revision"}:
                raise _HTTPError(400, "INVALID_FIELDS", "Undo/Redo requires exactly expected_revision")
            expected = body["expected_revision"]
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
                raise _HTTPError(400, "INVALID_REVISION", "expected_revision must be a positive integer")
            operation = parts[1]
            revision = (
                self.server.generator_service.undo_history(history_id, expected_revision=expected)
                if operation == "undo"
                else self.server.generator_service.redo_history(history_id, expected_revision=expected)
            )
            return 201, {
                "history_id": revision.history_id,
                "revision": revision.revision,
                "parent_sha256": revision.parent_sha256,
                "content_sha256": revision.content_sha256,
                "created_at": revision.created_at,
                "operation": revision.operation,
                "source_revision": revision.source_revision,
                "target_revision": revision.target_revision,
            }

        if self.command == "POST" and len(parts) == 2 and parts[1] == "edit":
            body = self._read_json()
            operation = body.get("operation")
            expected = body.get("expected_revision")
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
                raise _HTTPError(400, "INVALID_REVISION", "expected_revision must be a positive integer")

            feature = None
            feature_id = None
            cascade = False
            make_output = False
            ordered_feature_ids = None
            if operation == "add":
                if set(body) not in (
                    {"expected_revision", "operation", "feature"},
                    {"expected_revision", "operation", "feature", "make_output"},
                ):
                    raise _HTTPError(400, "INVALID_FIELDS", "add requires expected_revision, operation, feature and optional make_output")
                feature = _parse_feature_node(body["feature"])
                make_output = body.get("make_output", False)
                if not isinstance(make_output, bool):
                    raise _HTTPError(400, "INVALID_FIELDS", "make_output must be a boolean")
            elif operation == "replace":
                if set(body) != {"expected_revision", "operation", "feature_id", "feature"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "replace requires expected_revision, operation, feature_id and feature")
                feature_id = body["feature_id"]
                feature = _parse_feature_node(body["feature"])
            elif operation in {"remove", "suppress"}:
                if set(body) not in (
                    {"expected_revision", "operation", "feature_id"},
                    {"expected_revision", "operation", "feature_id", "cascade"},
                ):
                    raise _HTTPError(400, "INVALID_FIELDS", f"{operation} requires expected_revision, operation, feature_id and optional cascade")
                feature_id = body["feature_id"]
                cascade = body.get("cascade", False)
                if not isinstance(cascade, bool):
                    raise _HTTPError(400, "INVALID_FIELDS", "cascade must be a boolean")
            elif operation == "reorder":
                if set(body) != {"expected_revision", "operation", "ordered_feature_ids"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "reorder requires expected_revision, operation and ordered_feature_ids")
                raw_order = body["ordered_feature_ids"]
                if not isinstance(raw_order, list) or any(not isinstance(item, str) for item in raw_order):
                    raise _HTTPError(400, "INVALID_FIELDS", "ordered_feature_ids must be an array of feature ID strings")
                ordered_feature_ids = tuple(raw_order)
            elif operation == "unsuppress":
                if set(body) != {"expected_revision", "operation", "feature_id"}:
                    raise _HTTPError(400, "INVALID_FIELDS", "unsuppress requires expected_revision, operation and feature_id")
                feature_id = body["feature_id"]
            else:
                raise _HTTPError(400, "INVALID_OPERATION", "operation must be add, replace, remove, reorder, suppress or unsuppress")

            revision = self.server.generator_service.edit_history(
                history_id,
                expected_revision=expected,
                operation=operation,
                feature=feature,
                feature_id=feature_id,
                cascade=cascade,
                make_output=make_output,
                ordered_feature_ids=ordered_feature_ids,
            )
            return 201, {
                "history_id": revision.history_id,
                "revision": revision.revision,
                "parent_sha256": revision.parent_sha256,
                "content_sha256": revision.content_sha256,
                "created_at": revision.created_at,
            }

        if self.command == "POST" and len(parts) == 2 and parts[1] == "regenerate":
            body = self._read_json()
            if set(body) - {"revision"}:
                raise _HTTPError(400, "INVALID_FIELDS", "Only revision is accepted")
            revision_number = body.get("revision")
            if revision_number is not None and (
                isinstance(revision_number, bool)
                or not isinstance(revision_number, int)
                or revision_number < 1
            ):
                raise _HTTPError(400, "INVALID_REVISION", "revision must be a positive integer")
            run = self.server.generator_service.regenerate(
                history_id, revision=revision_number
            )
            return (200 if run.successful else 422), run.to_dict()

        if self.command not in {"GET", "POST"}:
            raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Only GET and POST are supported")
        raise _HTTPError(404, "NOT_FOUND", "Route was not found")

    def _handle_request(self) -> None:
        request_id = resolve_request_id(self.headers.get("X-Request-ID"))
        path = urlsplit(self.path).path
        peer = self.client_address[0]
        audit = self.server.audit_log
        try:
            audit.append(
                request_id=request_id, event="REQUEST_RECEIVED",
                method=self.command, path=path, peer=peer,
            )
        except Exception:  # noqa: BLE001
            self._send_json(503, {
                "error": {"code": "AUDIT_UNAVAILABLE", "message": "Audit storage is unavailable"},
                "request_id": request_id,
            }, request_id=request_id)
            return

        status = 500
        outcome = "INTERNAL_ERROR"
        payload: dict[str, Any]
        static_asset: tuple[str, bytes] | None = None
        try:
            if not self._check_local_request():
                raise _HTTPError(403, "LOCAL_ONLY", "Request must originate from the configured loopback origin")
            if self.command == "GET" and path in self.server.static_assets:
                static_asset = self.server.static_assets[path]
                status, payload = 200, {"_static_asset": path}
                outcome = "STATIC_ASSET"
            else:
                if not self._authorized():
                    raise _HTTPError(401, "UNAUTHORIZED", "A valid bearer token is required")
                status, payload = self._dispatch()
                outcome = "SUCCESS" if status < 400 else "REJECTED"
        except _HTTPError as exc:
            status = exc.status
            outcome = exc.code
            payload = {"error": {"code": exc.code, "message": exc.message}}
        except FeatureHistoryMergeConflictError as exc:
            status, outcome = 409, "MERGE_CONFLICT"
            payload = {
                "error": {
                    "code": outcome,
                    "message": str(exc),
                    "conflicts": [item.to_dict() for item in exc.conflicts],
                }
            }
        except FeatureHistoryNavigationUnavailable as exc:
            status, outcome = 409, exc.code
            payload = {"error": {"code": outcome, "message": str(exc)}}
        except SettingsRevisionConflict as exc:
            status, outcome = 409, "SETTING_REVISION_CONFLICT"
            payload = {"error": {"code": outcome, "message": str(exc)}}
        except SettingNotFoundError:
            status, outcome = 404, "SETTING_NOT_FOUND"
            payload = {"error": {"code": outcome, "message": "Setting was not found"}}
        except (FeatureHistoryRevisionConflict, WorkspaceRevisionConflict) as exc:
            status, outcome = 409, "REVISION_CONFLICT"
            payload = {"error": {"code": outcome, "message": str(exc)}}
        except WorkspaceNotFoundError:
            status, outcome = 404, "WORKSPACE_NOT_FOUND"
            payload = {"error": {"code": outcome, "message": "Workspace was not found"}}
        except KeyError:
            status, outcome = 404, "NOT_FOUND"
            payload = {"error": {"code": outcome, "message": "History or revision was not found"}}
        except (InvalidModelError, ValueError, TypeError) as exc:
            status, outcome = 400, "INVALID_REQUEST"
            payload = {"error": {"code": outcome, "message": str(exc)}}
        except CADAPIAuditIntegrityError:
            status, outcome = 503, "AUDIT_INTEGRITY_ERROR"
            payload = {"error": {"code": outcome, "message": "API audit history failed integrity validation"}}
        except (FeatureHistoryStoreIntegrityError, FeatureArtifactCacheIntegrityError, WorkspaceStoreIntegrityError, SettingsStoreIntegrityError, SchematicStoreIntegrityError):
            status, outcome = 500, "STORAGE_INTEGRITY_ERROR"
            payload = {"error": {"code": outcome, "message": "Stored engineering data failed integrity validation"}}
        except Exception:  # noqa: BLE001
            status, outcome = 500, "INTERNAL_ERROR"
            payload = {"error": {"code": outcome, "message": "Request could not be completed"}}

        payload["request_id"] = request_id
        try:
            audit.append(
                request_id=request_id, event="REQUEST_COMPLETED",
                method=self.command, path=path, peer=peer,
                status=status, outcome=outcome,
            )
        except Exception:  # noqa: BLE001
            status = 503
            static_asset = None
            payload = {
                "error": {"code": "AUDIT_UNAVAILABLE", "message": "Audit completion could not be recorded"},
                "request_id": request_id,
            }
        if static_asset is not None:
            self._send_static(status, static_asset, request_id)
            return
        self._send_json(status, payload, request_id=request_id)


class _HTTPError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(message)


class CADGeneratorHTTPServer(HTTPServer):
    """Explicitly started single-threaded HTTP server bound to IPv4 loopback."""

    allow_reuse_address = False
    request_queue_size = 8

    def __init__(
        self, server_address: tuple[str, int], generator_service: CADGeneratorService,
        audit_log: SQLiteCADAPIAuditLog, bearer_token: str, max_request_bytes: int,
        request_timeout_seconds: float,
        workspace_store: SQLiteWorkspaceStore | None = None,
        module_registry: ModuleRegistry | None = None,
        settings_store: SQLiteSettingsStore | None = None,
        app_registry: AppRegistry | None = None,
        schematic_store: SQLiteSchematicStore | None = None,
        schematic_layout_store: SQLiteSchematicLayoutStore | None = None,
    ):
        self.generator_service = generator_service
        self.audit_log = audit_log
        self.workspace_store = workspace_store
        self.module_registry = module_registry
        self.settings_store = settings_store
        self.app_registry = app_registry if app_registry is not None else create_builtin_app_registry()
        self.schematic_store = schematic_store
        self.schematic_layout_store = schematic_layout_store
        self.bearer_token = bearer_token
        self.max_request_bytes = max_request_bytes
        self.request_timeout_seconds = request_timeout_seconds
        static_root = Path(__file__).with_name("static")
        self.static_assets = {
            "/": ("text/html; charset=utf-8", (static_root / "cad_generator.html").read_bytes()),
            "/control-center": ("text/html; charset=utf-8", (static_root / "control_center.html").read_bytes()),
            "/schematic-editor": ("text/html; charset=utf-8", (static_root / "schematic_editor.html").read_bytes()),
            "/static/schematic_editor.css": ("text/css; charset=utf-8", (static_root / "schematic_editor.css").read_bytes()),
            "/static/schematic_editor.js": ("text/javascript; charset=utf-8", (static_root / "schematic_editor.js").read_bytes()),
            "/static/cad_generator.css": ("text/css; charset=utf-8", (static_root / "cad_generator.css").read_bytes()),
            "/static/cad_generator.js": ("text/javascript; charset=utf-8", (static_root / "cad_generator.js").read_bytes()),
            "/static/control_center.css": ("text/css; charset=utf-8", (static_root / "control_center.css").read_bytes()),
            "/static/control_center.js": ("text/javascript; charset=utf-8", (static_root / "control_center.js").read_bytes()),
        }
        super().__init__(server_address, _CADGeneratorRequestHandler)


def create_cad_generator_http_server(
    generator_service: CADGeneratorService,
    *,
    audit_log: SQLiteCADAPIAuditLog,
    bearer_token: str,
    host: str = "127.0.0.1",
    port: int = 0,
    max_request_bytes: int = _MAX_BODY_DEFAULT,
    request_timeout_seconds: float = 5.0,
    workspace_store: SQLiteWorkspaceStore | None = None,
    module_registry: ModuleRegistry | None = None,
    settings_store: SQLiteSettingsStore | None = None,
    app_registry: AppRegistry | None = None,
    schematic_store: SQLiteSchematicStore | None = None,
    schematic_layout_store: SQLiteSchematicLayoutStore | None = None,
) -> CADGeneratorHTTPServer:
    """Create (but do not start) a loopback-only server; port 0 selects dynamically."""
    if not isinstance(generator_service, CADGeneratorService):
        raise TypeError("generator_service must be a CADGeneratorService")
    if not isinstance(audit_log, SQLiteCADAPIAuditLog):
        raise TypeError("audit_log must be a SQLiteCADAPIAuditLog")
    if workspace_store is not None and not isinstance(workspace_store, SQLiteWorkspaceStore):
        raise TypeError("workspace_store must be a SQLiteWorkspaceStore or None")
    if module_registry is not None and not isinstance(module_registry, ModuleRegistry):
        raise TypeError("module_registry must be a ModuleRegistry or None")
    if settings_store is not None and not isinstance(settings_store, SQLiteSettingsStore):
        raise TypeError("settings_store must be a SQLiteSettingsStore or None")
    if app_registry is not None and not isinstance(app_registry, AppRegistry):
        raise TypeError("app_registry must be an AppRegistry or None")
    if schematic_store is not None and not isinstance(schematic_store, SQLiteSchematicStore):
        raise TypeError("schematic_store must be a SQLiteSchematicStore or None")
    if schematic_layout_store is not None and not isinstance(schematic_layout_store, SQLiteSchematicLayoutStore):
        raise TypeError("schematic_layout_store must be a SQLiteSchematicLayoutStore or None")
    if not isinstance(bearer_token, str) or len(bearer_token.encode("utf-8")) < 32:
        raise ValueError("bearer_token must contain at least 32 UTF-8 bytes")
    if host != "127.0.0.1":
        raise ValueError("host must be exactly 127.0.0.1; non-loopback binds are prohibited")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be an integer from 0 to 65535")
    if isinstance(max_request_bytes, bool) or not isinstance(max_request_bytes, int) or not 1 <= max_request_bytes <= 16_777_216:
        raise ValueError("max_request_bytes must be between 1 and 16777216")
    if (
        isinstance(request_timeout_seconds, bool)
        or not isinstance(request_timeout_seconds, (int, float))
        or not isfinite(request_timeout_seconds)
        or request_timeout_seconds <= 0
        or request_timeout_seconds > 30
    ):
        raise ValueError("request_timeout_seconds must be finite, greater than 0 and at most 30")
    return CADGeneratorHTTPServer(
        (host, port), generator_service, audit_log, bearer_token,
        max_request_bytes, float(request_timeout_seconds), workspace_store,
        module_registry, settings_store, app_registry, schematic_store, schematic_layout_store,
    )


__all__ = [
    "CADAPIAuditIntegrityError",
    "CADGeneratorHTTPServer",
    "SQLiteCADAPIAuditLog",
    "create_cad_generator_http_server",
]
