import json
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

import pytest

from universal_platform.engineering import (
    CADAPIAuditIntegrityError,
    CADGeneratorService,
    SQLiteCADAPIAuditLog,
    SQLiteFeatureArtifactCache,
    SQLiteFeatureHistoryStore,
    SQLiteWorkspaceStore,
    create_cad_generator_http_server,
)
from universal_platform.engineering.feature_history import (
    FeatureHistory,
    FeatureKind,
    FeatureNode,
)
from universal_platform.engineering.parametric_sketch import (
    ParametricSketch,
    SketchConstraint,
    SketchPoint,
    SketchSegment,
)
from universal_platform.engineering.parametric_sketch import (
    SketchConstraintKind as Kind,
)
from universal_platform.engineering.physics_module_adapter import (
    MODULE_ID,
    SOLVE_OPERATION,
    create_builtin_physics_module_bridge,
)
from universal_platform.engineering.settings_store import SQLiteSettingsStore

TOKEN = "local-test-token-" + ("x" * 40)


def make_history():
    coordinates = ((0.0, 0.0), (4.0, 0.0), (4.0, 3.0), (0.0, 3.0))
    ids = ("p0", "p1", "p2", "p3")
    points = tuple(SketchPoint(key, x, y) for key, (x, y) in zip(ids, coordinates))
    segments = tuple(SketchSegment(f"edge.{i}", ids[i], ids[(i + 1) % 4]) for i in range(4))
    constraints = tuple(
        item
        for key, (x, y) in zip(ids, coordinates)
        for item in (
            SketchConstraint(f"x.{key}", Kind.FIX_X, (key,), x),
            SketchConstraint(f"y.{key}", Kind.FIX_Y, (key,), y),
        )
    )
    sketch = ParametricSketch("profile", "part.xy", "mm", points, segments, constraints)
    return FeatureHistory(
        "history.http-api",
        (
            FeatureNode.create("mesh", FeatureKind.MESH, ("extrusion",)),
            FeatureNode.create(
                "extrusion", FeatureKind.EXTRUSION, ("profile",),
                {"solid_id": "solid.http", "height": 2.0},
            ),
            FeatureNode.create("profile", FeatureKind.SKETCH_PROFILE, (), {"sketch": sketch.to_dict()}),
        ),
        ("mesh",),
    )


@pytest.fixture
def api(tmp_path):
    service = CADGeneratorService(
        SQLiteFeatureHistoryStore(tmp_path / "source.sqlite3"),
        SQLiteFeatureArtifactCache(tmp_path / "artifacts.sqlite3"),
    )
    audit = SQLiteCADAPIAuditLog(tmp_path / "api-audit.sqlite3")
    physics_bridge = create_builtin_physics_module_bridge()
    settings_store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    server = create_cad_generator_http_server(
        service, audit_log=audit, bearer_token=TOKEN,
        max_request_bytes=32_768,
        module_registry=physics_bridge.registry,
        settings_store=settings_store,
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", audit, server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def send(base, path, *, method="GET", body=None, token=TOKEN, extra_headers=None, timeout=15):
    headers = dict(extra_headers or {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_request_id_is_propagated_and_invalid_values_are_replaced(api):
    base, _, _ = api
    supplied = "calendar-request-123"
    request = Request(
        base + "/health",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "X-Request-ID": supplied,
        },
    )
    with urlopen(request, timeout=3) as response:
        payload = json.loads(response.read())
        assert response.headers["X-Request-ID"] == supplied
        assert payload["request_id"] == supplied

    invalid_request = Request(
        base + "/health",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "X-Request-ID": "bad",
        },
    )
    with urlopen(invalid_request, timeout=3) as response:
        payload = json.loads(response.read())
        generated = response.headers["X-Request-ID"]
        assert generated != "bad"
        assert str(UUID(generated)) == generated
        assert payload["request_id"] == generated


def test_request_id_is_preserved_across_unauthorized_error_and_audit(api):
    base, audit, _ = api
    supplied = "calendar-error-123"

    request = Request(
        base + "/v1/modules",
        headers={
            "Origin": base,
            "X-Request-ID": supplied,
        },
    )
    with pytest.raises(HTTPError) as raised:
        urlopen(request, timeout=3)

    response = raised.value
    payload = json.loads(response.read())
    assert response.code == 401
    assert payload["error"] == {
        "code": "UNAUTHORIZED",
        "message": "A valid bearer token is required",
    }
    assert payload["request_id"] == supplied
    assert response.headers["X-Request-ID"] == supplied
    assert audit.verify()

    import sqlite3

    with sqlite3.connect(audit.database_path) as connection:
        records = connection.execute(
            "SELECT event_json FROM cad_api_audit ORDER BY sequence"
        ).fetchall()
    events = [json.loads(row[0]) for row in records]
    assert [event["event"] for event in events] == [
        "REQUEST_RECEIVED",
        "REQUEST_COMPLETED",
    ]
    assert all(event["request_id"] == supplied for event in events)
    assert events[-1]["status"] == 401
    assert events[-1]["outcome"] == "UNAUTHORIZED"


def test_local_authoring_ui_is_served_same_origin_without_exposing_cors(api):
    base, audit, _ = api
    with urlopen(base + "/", timeout=3) as response:
        html = response.read().decode("utf-8")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/html")
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert "Access-Control-Allow-Origin" not in response.headers
    assert "CAD Generator" in html
    assert "/static/cad_generator.js" in html
    assert "/static/cad_generator.css" in html
    assert 'id="profile-canvas"' in html
    assert "Generate FeatureHistory JSON" in html
    assert 'id="mesh-preview"' in html
    assert 'id="mesh-validation"' in html
    assert 'id="mesh-selection"' in html
    assert 'id="mesh-clear-selection"' in html
    assert 'id="feature-tree"' in html
    assert 'id="feature-tree-state"' in html
    assert 'id="feature-inspector"' in html
    assert 'id="feature-edit-parameters"' in html
    assert 'id="feature-apply-edit"' in html
    assert 'id="feature-add"' in html
    assert 'id="feature-add-kind"' in html
    assert 'id="feature-add-output"' in html
    assert 'id="feature-remove"' in html
    assert 'id="feature-remove-cascade"' in html
    assert 'id="feature-suppress"' in html
    assert 'id="feature-unsuppress"' in html
    assert 'id="feature-suppress-cascade"' in html
    assert 'id="undo"' in html
    assert 'id="redo"' in html
    assert 'id="navigation-state"' in html

    with urlopen(base + "/static/cad_generator.js", timeout=3) as response:
        script = response.read().decode("utf-8")
        assert response.headers["Content-Type"].startswith("text/javascript")
    assert "localStorage" not in script
    assert "credentials: \"omit\"" in script
    assert "/v1/templates/polygon-extrusion" in script
    assert "renderMeshPreview" in script
    assert "MAX_PREVIEW_TRIANGLES" in script
    assert "MAX_PREVIEW_VERTICES" in script
    assert "innerHTML" not in script
    assert 'id="mesh-zoom-in"' in html
    assert 'id="mesh-zoom-out"' in html
    assert 'id="mesh-reset-view"' in html
    assert 'meshPreview.addEventListener("pointerdown"' in script
    assert 'meshPreview.addEventListener("pointermove"' in script
    assert 'meshPreview.addEventListener("wheel"' in script
    assert "meshCamera.pitch = clamp" in script
    assert "meshCamera.zoom * factor, 0.5, 4" in script
    assert "meshCamera.yaw += dx * 0.01" in script
    assert "meshCamera.panX + dx, -600, 600" in script
    assert "meshCamera.panY + dy, -400, 400" in script
    assert "Malformed triangle indices prevent rendering" in script
    assert "function disableMeshPreview()" in script
    assert 'byId("mesh-validation").textContent += " ·' in script
    assert "pointercancel" in script
    assert "function selectMeshTriangle(index)" in script
    assert "Math.hypot(nx, ny, nz)" in script
    assert "mesh.length_unit" in script
    assert "mesh.frame_id" in script
    assert 'polygon.setAttribute("aria-pressed"' in script
    assert 'polygon.setAttribute("data-triangle-index"' in script
    assert 'event.key === "Enter" || event.key === " "' in script
    assert "suppressMeshClick" in script
    assert "clearMeshSelection" in script
    assert "function renderFeatureTree()" in script
    assert "MAX_FEATURE_TREE_NODES = 500" in script
    assert "stored topological presentation order" in script
    assert "deterministic topological fallback" in script
    assert "Feature dependency cycle detected" in script
    assert "featureInspector.textContent = JSON.stringify" in script
    assert "function commitFeatureEdit(operation, fields)" in script
    assert '"/v1/histories/" + encodeURIComponent(id) + "/edit"' in script
    assert 'commitFeatureEdit("replace"' in script
    assert 'commitFeatureEdit("add"' in script
    assert 'commitFeatureEdit("remove"' in script
    assert 'commitFeatureEdit("suppress"' in script
    assert 'commitFeatureEdit("unsuppress"' in script
    assert "window.confirm(" in script
    assert "selectedFeatureSuppressed" in script
    assert "updateNavigationControls" in script
    assert 'performNavigation("undo")' in script
    assert 'performNavigation("redo")' in script
    assert "loadedRevision === expected" in script
    assert "Select a saved revision before regeneration." in script
    assert "Select a saved revision before loading." in script
    assert "revisionSelect.value !== String(expected)" in script
    assert "function updateFeatureEditorControls(hasSelection)" in script
    assert "revisionSelect.value === String(expected)" in script
    assert 'byId("feature-add").disabled = !canEditCurrentHead' in script
    assert 'byId("feature-remove").disabled = !canEditSelection' in script
    assert 'snapshotInput.addEventListener("input", renderFeatureTree)' in script
    assert "innerHTML" not in script

    with urlopen(base + "/static/cad_generator.css", timeout=3) as response:
        stylesheet = response.read().decode("utf-8")
        assert response.headers["Content-Type"].startswith("text/css")
    assert "touch-action: none" in stylesheet
    assert ".mesh-face-selected" in stylesheet
    assert ".panel" in stylesheet

    status, health = send(base, "/health", extra_headers={"Origin": base})
    assert status == 200
    assert health["status"] == "READY"
    assert audit.verify()


def test_authenticated_module_function_and_tool_catalogues_are_metadata_only(api):
    base, audit, _ = api

    status, payload = send(base, "/v1/modules")
    assert status == 200
    assert payload["schema_version"] == "1.0"
    assert payload["count"] == 1
    assert payload["dependency_status"] == "PASS"
    module = payload["modules"][0]
    assert module["module_id"] == MODULE_ID
    assert module["registration_status"] == "REGISTERED"
    assert module["execution_status"] == "NOT_ENABLED_BY_CATALOGUE"
    assert module["operations"][0]["operation_id"] == SOLVE_OPERATION
    assert any("does not load or invoke" in item for item in payload["limitations"])

    status, detail = send(base, "/v1/modules/" + MODULE_ID)
    assert status == 200
    assert detail["module"]["module_id"] == MODULE_ID
    assert detail["registration_status"] == "REGISTERED"
    assert detail["execution_status"] == "NOT_ENABLED_BY_CATALOGUE"

    status, functions = send(base, "/v1/functions")
    assert status == 200
    assert functions["count"] == 1
    assert functions["functions"][0]["function_id"] == MODULE_ID + ":" + SOLVE_OPERATION
    assert functions["functions"][0]["operation"]["required_permissions"] == [
        "engineering.physics.solve"
    ]
    assert functions["functions"][0]["execution_status"] == "NOT_ENABLED_BY_CATALOGUE"

    status, tools = send(base, "/v1/tools")
    assert status == 200
    assert tools["status"] == "UNKNOWN"
    assert tools["tools"] == []
    assert "No separately governed tool registry" in tools["reason"]

    status, missing = send(base, "/v1/modules/org.unknown.module")
    assert status == 404
    assert missing["error"]["code"] == "MODULE_NOT_FOUND"

    status, unauthorized = send(base, "/v1/modules", token=None)
    assert status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"
    status, read_only = send(base, "/v1/modules", method="POST", body={})
    assert status == 405
    assert read_only["error"]["code"] == "METHOD_NOT_ALLOWED"
    status, bad_query = send(base, "/v1/modules?unexpected=true")
    assert status == 400
    assert bad_query["error"]["code"] == "UNEXPECTED_QUERY"
    assert audit.verify()


def test_authenticated_app_registry_reports_registered_and_unavailable_workbenches(api):
    base, audit, _server = api

    status, payload = send(base, "/v1/apps")
    assert status == 200
    assert payload["schema_version"] == "1.0"
    assert payload["count"] == 5
    assert payload["registered_count"] == 1
    assert payload["unregistered_count"] == 4
    apps = {item["app_id"]: item for item in payload["apps"]}

    cad = apps["cad-generator"]
    assert cad["registration_status"] == "REGISTERED"
    assert cad["runtime_status"] == "RUNNING"
    assert cad["lifecycle_mode"] == "EMBEDDED"
    assert cad["health_endpoint"] == "/health"
    assert cad["available_actions"] == []
    assert any("cannot safely stop or restart" in item for item in cad["limitations"])

    assert apps["mechanics"]["registration_status"] == "NOT_REGISTERED"
    assert apps["physics"]["runtime_status"] == "NOT_INSTALLED"
    assert apps["electronics-eda"]["lifecycle_mode"] == "UNAVAILABLE"
    assert apps["hardware-drivers"]["implementation_status"] == "PLANNED"

    status, detail = send(base, "/v1/apps/cad-generator")
    assert status == 200
    assert detail["schema_version"] == "1.0"
    assert detail["app"]["app_id"] == "cad-generator"

    status, missing = send(base, "/v1/apps/not-registered")
    assert status == 404
    assert missing["error"]["code"] == "APP_NOT_FOUND"

    status, invalid = send(base, "/v1/apps/Bad_ID")
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_APP_ID"

    status, unauthorized = send(base, "/v1/apps", token=None)
    assert status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"

    status, read_only = send(base, "/v1/apps", method="POST", body={})
    assert status == 405
    assert read_only["error"]["code"] == "METHOD_NOT_ALLOWED"

    status, bad_query = send(base, "/v1/apps?all=true")
    assert status == 400
    assert bad_query["error"]["code"] == "UNEXPECTED_QUERY"
    assert audit.verify()


def test_platform_status_reports_only_verified_and_unknown_components(api):
    base, audit, _ = api

    status, payload = send(base, "/v1/platform/status")
    assert status == 200
    assert payload["status"] == "PARTIAL"
    assert payload["api_version"] == "1.0"
    components = {item["id"]: item for item in payload["components"]}
    assert all(value is not None for component in components.values() for value in component.values())
    assert components["cad-generator"]["status"] == "READY"
    assert components["module-runtime"]["status"] == "UNKNOWN"
    assert components["workspaces"]["status"] == "UNKNOWN"
    assert components["settings"]["status"] == "READY"
    assert components["jobs"]["status"] == "UNKNOWN"
    assert components["diagnostics"]["status"] == "READY"
    assert components["audit-browser"]["status"] == "READY"
    assert components["physical-device-io"]["status"] == "UNSUPPORTED"
    assert any("UNKNOWN components" in item for item in payload["limitations"])

    unauthorized_status, unauthorized = send(base, "/v1/platform/status", token=None)
    assert unauthorized_status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"
    assert audit.verify()


def test_diagnostics_endpoint_reports_known_and_unknown_sources(api):
    base, audit, _ = api
    status, payload = send(base, "/v1/diagnostics")
    assert status == 200
    assert payload["schema_version"] == "1.0"
    assert payload["status"] == "PARTIAL"
    assert payload["audit_log"]["status"] == "VERIFIED"
    # The request-received audit event is committed before dispatch, so this
    # authenticated diagnostics request is already present in its own snapshot.
    assert payload["audit_log"]["event_count"] == 1
    assert payload["host_resources"]["status"] == "UNKNOWN"
    assert payload["runtime_health"]["status"] == "UNKNOWN"
    assert payload["log_analysis"]["status"] == "UNKNOWN"
    assert "module-runtime" in payload["unknown_components"]
    assert "jobs" in payload["unknown_components"]
    assert any("Host resource metrics" in item for item in payload["limitations"])

    unauthorized_status, unauthorized = send(base, "/v1/diagnostics", token=None)
    assert unauthorized_status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"
    bad_query_status, bad_query = send(base, "/v1/diagnostics?verbose=true")
    assert bad_query_status == 400
    assert bad_query["error"]["code"] == "UNEXPECTED_QUERY"
    assert audit.verify()


def test_activity_endpoint_returns_redacted_verified_recent_events(api):
    base, audit, _ = api
    for index in range(2):
        audit.append(
            request_id=f"seed-{index}",
            event=f"SEED_EVENT_{index}",
            method="GET",
            path=f"/seed/{index}",
            peer="127.0.0.1",
        )
    status, payload = send(base, "/v1/activity?limit=2")
    assert status == 200
    assert payload["schema_version"] == "1.0"
    assert payload["audit_integrity"] == "VERIFIED"
    assert payload["limit"] == 2
    assert len(payload["events"]) == 2
    assert payload["events"][0]["sequence"] > payload["events"][1]["sequence"]
    assert all("peer" not in event for event in payload["events"])
    assert all("event_sha256" not in event for event in payload["events"])

    unauthorized_status, unauthorized = send(base, "/v1/activity", token=None)
    assert unauthorized_status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"
    invalid_status, invalid = send(base, "/v1/activity?limit=201")
    assert invalid_status == 400
    assert invalid["error"]["code"] == "INVALID_LIMIT"
    duplicate_status, duplicate = send(base, "/v1/activity?limit=2&limit=3")
    assert duplicate_status == 400
    assert duplicate["error"]["code"] == "INVALID_QUERY"
    assert audit.verify()


def test_diagnostics_and_activity_routes_are_read_only(api):
    base, audit, _ = api
    for path in ("/v1/platform/status", "/v1/diagnostics", "/v1/activity", "/v1/apps"):
        status, payload = send(base, path, method="POST", body={})
        assert status == 405
        assert payload["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert audit.verify()


def test_control_center_shell_is_served_locally_without_changing_cad_root(api):
    base, audit, _ = api
    with urlopen(base + "/control-center", timeout=3) as response:
        html = response.read().decode("utf-8")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/html")
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert "Access-Control-Allow-Origin" not in response.headers
    assert "Control Center" in html
    assert 'id="primary-navigation"' in html
    assert 'id="main-content"' in html
    assert 'href="/" target="_blank"' in html
    assert 'disabled aria-describedby="planned-note"' in html
    assert "platform-wide health assessment" in html
    assert 'id="platform-overall-state"' in html
    assert 'id="platform-status-detail"' in html
    assert 'id="platform-components"' in html
    assert "<iframe" not in html

    with urlopen(base + "/static/control_center.js", timeout=3) as response:
        script = response.read().decode("utf-8")
        assert response.headers["Content-Type"].startswith("text/javascript")
    assert 'requestJson("/health", "GET", token)' in script
    assert 'requestJson("/v1/platform/status", "GET", token)' in script
    assert "let workspacePageSize = 100;" in script
    assert '"/v1/workspaces?limit=" + workspacePageSize + "&offset=" + requestedOffset' in script
    assert 'requestJson("/v1/workspaces", "POST", activeToken, body)' in script
    assert '"/v1/workspaces/" + encodeURIComponent(selectedWorkspace.workspace_id)' in script
    assert '"/v1/workspaces/" + encodeURIComponent(workspaceId), "GET", activeToken' in script
    assert "Verified by a follow-up read." in script
    assert "localStorage" not in script
    assert "checkPlatformStatus(token)" in script
    assert "setPlatformState(" in script
    assert 'credentials: "omit"' in script
    assert "localStorage" not in script
    assert "sessionStorage" not in script
    assert "innerHTML" not in script

    with urlopen(base + "/static/control_center.css", timeout=3) as response:
        stylesheet = response.read().decode("utf-8")
        assert response.headers["Content-Type"].startswith("text/css")
    assert "@media (max-width: 680px)" in stylesheet
    assert "prefers-reduced-motion" in stylesheet
    assert ":focus-visible" in stylesheet

    # The existing root route remains the canonical CAD workbench.
    with urlopen(base + "/", timeout=3) as response:
        root_html = response.read().decode("utf-8")
    assert "CAD Generator" in root_html
    assert "/static/cad_generator.js" in root_html
    assert audit.verify()


def test_http_polygon_template_endpoint_generates_and_regenerates_a_profile(api):
    base, audit, _ = api
    status, template = send(
        base, "/v1/templates/polygon-extrusion", method="POST",
        body={
            "history_id": "history.from-canvas",
            "points": [[0, 0], [12, 0], [12, 8], [0, 8]],
            "height": 4,
            "length_unit": "mm",
        },
    )
    assert status == 200
    assert template["template"] == "polygon-extrusion-v1"
    history = template["history"]
    assert history["history_id"] == "history.from-canvas"
    assert len(history["nodes"][0]["parameters"]["sketch"]["points"]) == 4

    status, saved = send(
        base, "/v1/histories", method="POST",
        body={"history": history, "expected_revision": 0},
    )
    assert status == 201
    status, generated = send(
        base, "/v1/histories/history.from-canvas/regenerate",
        method="POST", body={"revision": saved["revision"]},
    )
    assert status == 200
    assert generated["regeneration"]["status"] == "SUCCESS"
    mesh_payload = generated["regeneration"]["artifacts"][-1]["payload"]
    assert mesh_payload["validation"]["watertight"] is True
    assert len(mesh_payload["mesh"]["vertices"]) >= 4
    assert len(mesh_payload["mesh"]["triangles"]) >= 4
    assert len(generated["regeneration"]["artifacts"][-1]["content_sha256"]) == 64
    assert audit.verify()


def test_http_polygon_template_rejects_invalid_profile_points(api):
    base, _, _ = api
    status, result = send(
        base, "/v1/templates/polygon-extrusion", method="POST",
        body={
            "history_id": "history.invalid-profile",
            "points": [[0, 0], [1, 1]],
            "height": 2,
        },
    )
    assert status == 400
    assert result["error"]["code"] == "INVALID_REQUEST"


def test_http_api_saves_reads_and_regenerates_exact_history_revision(api):
    base, audit, server = api
    status, health = send(base, "/health")
    assert status == 200
    assert health["status"] == "READY"

    status, saved = send(
        base, "/v1/histories", method="POST",
        body={"history": make_history().to_dict(), "expected_revision": 0},
        extra_headers={"Origin": base},
    )
    assert status == 201
    assert saved["history_id"] == "history.http-api"
    assert saved["revision"] == 1
    assert len(saved["content_sha256"]) == 64

    status, revisions = send(base, "/v1/histories/history.http-api/revisions")
    assert status == 200
    assert revisions["revisions"] == [1]

    status, loaded = send(base, "/v1/histories/history.http-api?revision=1")
    assert status == 200
    assert loaded["revision"] == 1
    assert loaded["history"]["history_id"] == "history.http-api"

    status, generated = send(
        base, "/v1/histories/history.http-api/regenerate",
        method="POST", body={"revision": 1},
    )
    assert status == 200
    assert generated["source_revision"]["revision"] == 1
    assert generated["regeneration"]["status"] == "SUCCESS"
    assert generated["regeneration"]["artifacts"][-1]["payload"]["validation"]["watertight"] is True
    assert audit.count() == 10
    assert audit.verify()
    assert server.server_address[0] == "127.0.0.1"
    assert server.server_port != 0


def test_http_api_fails_closed_for_missing_auth_bad_origin_and_bad_method(api):
    base, audit, _ = api
    status, unauthorized = send(base, "/health", token=None)
    assert status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"

    request = Request(
        base + "/health",
        headers={"Authorization": f"Bearer {TOKEN}", "Origin": "https://attacker.example"},
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=3)
    assert error.value.code == 403

    status, rejected = send(base, "/health", method="DELETE")
    assert status == 405
    assert rejected["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert audit.verify()


def test_http_api_enforces_body_size_strict_json_and_revision_conflict(api):
    base, audit, _ = api
    too_large = {"history": {"padding": "x" * 40_000}, "expected_revision": 0}
    status, oversized = send(base, "/v1/histories", method="POST", body=too_large)
    assert status == 413
    assert oversized["error"]["code"] == "REQUEST_TOO_LARGE"

    status, _malformed = send(
        base, "/v1/histories", method="POST",
        body={"history": make_history().to_dict(), "expected_revision": 0},
    )
    assert status == 201

    status, conflict = send(
        base, "/v1/histories", method="POST",
        body={"history": make_history().to_dict(), "expected_revision": 0},
    )
    assert status == 409
    assert conflict["error"]["code"] == "REVISION_CONFLICT"
    assert audit.verify()


def test_http_api_rejects_unsafe_bind_and_weak_credentials(tmp_path):
    service = CADGeneratorService(
        SQLiteFeatureHistoryStore(tmp_path / "source.sqlite3"),
        SQLiteFeatureArtifactCache(tmp_path / "artifacts.sqlite3"),
    )
    audit = SQLiteCADAPIAuditLog(tmp_path / "audit.sqlite3")
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_cad_generator_http_server(
            service, audit_log=audit, bearer_token=TOKEN, host="0.0.0.0"
        )
    with pytest.raises(ValueError, match="32 UTF-8 bytes"):
        create_cad_generator_http_server(
            service, audit_log=audit, bearer_token="too-short"
        )
    with pytest.raises(ValueError, match="port"):
        create_cad_generator_http_server(
            service, audit_log=audit, bearer_token=TOKEN, port=65536
        )

@pytest.mark.parametrize("timeout", (float("nan"), float("inf"), float("-inf"), 0, -1, True))
def test_http_api_rejects_non_finite_or_invalid_request_timeouts(tmp_path, timeout):
    service = CADGeneratorService(
        SQLiteFeatureHistoryStore(tmp_path / "source.sqlite3"),
        SQLiteFeatureArtifactCache(tmp_path / "artifacts.sqlite3"),
    )
    audit = SQLiteCADAPIAuditLog(tmp_path / "audit.sqlite3")
    with pytest.raises(ValueError, match="request_timeout_seconds"):
        create_cad_generator_http_server(
            service,
            audit_log=audit,
            bearer_token=TOKEN,
            request_timeout_seconds=timeout,
        )


def test_api_audit_recent_returns_newest_first_and_rejects_invalid_limits(tmp_path):
    audit = SQLiteCADAPIAuditLog(tmp_path / "audit.sqlite3")
    for index in range(3):
        audit.append(
            request_id=f"request-{index}",
            event=f"EVENT_{index}",
            method="GET",
            path=f"/event/{index}",
            peer="127.0.0.1",
        )

    recent = audit.recent(limit=2)
    assert [item["event"] for item in recent] == ["EVENT_2", "EVENT_1"]
    assert [item["sequence"] for item in recent] == [3, 2]
    assert all(len(item["event_sha256"]) == 64 for item in recent)
    for invalid in (0, 201, True, 1.5, "2"):
        with pytest.raises(ValueError, match="between 1 and 200"):
            audit.recent(invalid)


def test_api_audit_recent_fails_closed_when_history_is_tampered(tmp_path):
    audit_path = tmp_path / "audit.sqlite3"
    audit = SQLiteCADAPIAuditLog(audit_path)
    audit.append(
        request_id="request-1", event="REQUEST_RECEIVED", method="GET",
        path="/health", peer="127.0.0.1",
    )
    import sqlite3
    with sqlite3.connect(audit_path) as connection:
        connection.execute(
            "UPDATE cad_api_audit SET event_json = ? WHERE sequence = 1",
            ('{"event":"tampered"}',),
        )
    with pytest.raises(CADAPIAuditIntegrityError, match="hash-chain verification"):
        audit.recent(limit=10)


def test_api_audit_chain_detects_modified_records(tmp_path):
    audit_path = tmp_path / "audit.sqlite3"
    audit = SQLiteCADAPIAuditLog(audit_path)
    audit.append(
        request_id="request-1", event="REQUEST_RECEIVED", method="GET",
        path="/health", peer="127.0.0.1",
    )
    assert audit.verify()
    import sqlite3
    with sqlite3.connect(audit_path) as connection:
        connection.execute(
            "UPDATE cad_api_audit SET event_json = ? WHERE sequence = 1",
            ('{"event":"tampered"}',),
        )
    assert not audit.verify()


def test_ci_checks_cad_generator_javascript_syntax_without_external_dependencies():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "engineering-core.yml")
    content = workflow.read_text(encoding="utf-8")
    assert "node --check src/universal_platform/engineering/static/cad_generator.js" in content
    assert "node --check src/universal_platform/engineering/static/control_center.js" in content
    assert "hashFiles('src/universal_platform/engineering/static/cad_generator.js') != ''" in content


def test_http_api_edits_feature_history_with_revision_checks_and_immutable_snapshots(api):
    base, audit, _ = api
    status, saved = send(
        base, "/v1/histories", method="POST",
        body={"history": make_history().to_dict(), "expected_revision": 0},
    )
    assert status == 201
    assert saved["revision"] == 1

    replacement = FeatureNode.create(
        "extrusion", FeatureKind.EXTRUSION, ("profile",),
        {"solid_id": "solid.http", "height": 3.0},
    )
    status, replaced = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 1,
            "operation": "replace",
            "feature_id": "extrusion",
            "feature": replacement.to_dict(),
        },
    )
    assert status == 201
    assert replaced["revision"] == 2

    added_node = FeatureNode.create("extra.mesh", FeatureKind.MESH, ("extrusion",))
    status, added = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 2,
            "operation": "add",
            "feature": added_node.to_dict(),
            "make_output": True,
        },
    )
    assert status == 201
    assert added["revision"] == 3

    status, removed = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 3,
            "operation": "remove",
            "feature_id": "extra.mesh",
        },
    )
    assert status == 201
    assert removed["revision"] == 4

    status, original = send(base, "/v1/histories/history.http-api?revision=1")
    assert status == 200
    original_extrusion = next(
        node for node in original["history"]["nodes"] if node["feature_id"] == "extrusion"
    )
    assert original_extrusion["parameters"]["height"] == 2.0

    status, latest = send(base, "/v1/histories/history.http-api?revision=4")
    assert status == 200
    latest_extrusion = next(
        node for node in latest["history"]["nodes"] if node["feature_id"] == "extrusion"
    )
    assert latest_extrusion["parameters"]["height"] == 3.0
    assert latest["history"]["output_feature_ids"] == ["mesh"]

    status, conflict = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 3,
            "operation": "remove",
            "feature_id": "extra.mesh",
        },
    )
    assert status == 409
    assert conflict["error"]["code"] == "REVISION_CONFLICT"

    status, malformed = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 4,
            "operation": "add",
            "feature": {"feature_id": "unsafe", "kind": "RUN_SHELL"},
        },
    )
    assert status == 400
    assert malformed["error"]["code"] == "INVALID_FIELDS" or malformed["error"]["code"] == "INVALID_FEATURE"

    status, revisions = send(base, "/v1/histories/history.http-api/revisions")
    assert status == 200
    assert revisions["revisions"] == [1, 2, 3, 4]
    assert audit.verify()



def make_history_with_alternate_output():
    original = make_history()
    profile = next(node for node in original.nodes if node.feature_id == "profile")
    alternate = (
        FeatureNode.create(
            "profile.alt", FeatureKind.SKETCH_PROFILE, (),
            {"sketch": profile.parameters["sketch"]},
        ),
        FeatureNode.create(
            "extrusion.alt", FeatureKind.EXTRUSION, ("profile.alt",),
            {"solid_id": "solid.alt", "height": 1.5},
        ),
        FeatureNode.create("mesh.alt", FeatureKind.MESH, ("extrusion.alt",)),
    )
    return FeatureHistory(
        original.history_id, original.nodes + alternate, ("mesh", "mesh.alt")
    )


def test_http_api_suppresses_and_restores_features_with_revision_checks(api):
    base, audit, _ = api
    status, saved = send(
        base, "/v1/histories", method="POST",
        body={"history": make_history_with_alternate_output().to_dict(), "expected_revision": 0},
    )
    assert status == 201
    assert saved["revision"] == 1

    status, suppressed = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 1,
            "operation": "suppress",
            "feature_id": "extrusion",
            "cascade": True,
        },
    )
    assert status == 201
    assert suppressed["revision"] == 2

    status, snapshot = send(base, "/v1/histories/history.http-api?revision=2")
    assert status == 200
    assert snapshot["history"]["schema_version"] == "1.1"
    assert snapshot["history"]["suppressed_feature_ids"] == ["extrusion", "mesh"]

    status, regenerated = send(
        base, "/v1/histories/history.http-api/regenerate", method="POST",
        body={"revision": 2},
    )
    assert status == 200
    assert regenerated["regeneration"]["status"] == "SUCCESS"
    assert regenerated["regeneration"]["suppressed_feature_ids"] == ["extrusion", "mesh"]

    status, restored_parent = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={"expected_revision": 2, "operation": "unsuppress", "feature_id": "extrusion"},
    )
    assert status == 201
    assert restored_parent["revision"] == 3

    status, restored_output = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={"expected_revision": 3, "operation": "unsuppress", "feature_id": "mesh"},
    )
    assert status == 201
    assert restored_output["revision"] == 4

    status, conflict = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={"expected_revision": 3, "operation": "unsuppress", "feature_id": "mesh"},
    )
    assert status == 409
    assert conflict["error"]["code"] == "REVISION_CONFLICT"

    status, invalid = send(
        base, "/v1/histories/history.http-api/edit", method="POST",
        body={
            "expected_revision": 4,
            "operation": "unsuppress",
            "feature_id": "mesh",
            "cascade": True,
        },
    )
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_FIELDS"
    assert audit.verify()



def test_http_api_undo_redo_navigation_and_revision_conflicts(api):
    base, audit, _service = api
    initial = make_history()
    status, first = send(
        base, "/v1/histories", method="POST",
        body={"history": initial.to_dict(), "expected_revision": 0},
    )
    assert status == 201
    assert first["revision"] == 1
    status, second = send(
        base, "/v1/histories", method="POST",
        body={"history": initial.to_dict(), "expected_revision": 1},
    )
    assert status == 201
    assert second["revision"] == 2

    status, navigation = send(base, "/v1/histories/history.http-api/navigation")
    assert status == 200
    assert {key: navigation[key] for key in (
        "history_id", "current_revision", "can_undo", "can_redo",
        "undo_depth", "redo_depth",
    )} == {
        "history_id": "history.http-api",
        "current_revision": 2,
        "can_undo": True,
        "can_redo": False,
        "undo_depth": 1,
        "redo_depth": 0,
    }
    assert isinstance(navigation["request_id"], str)

    status, unavailable = send(
        base, "/v1/histories/history.http-api/redo", method="POST",
        body={"expected_revision": 2},
    )
    assert status == 409
    assert unavailable["error"]["code"] == "NO_REDO"

    status, undone = send(
        base, "/v1/histories/history.http-api/undo", method="POST",
        body={"expected_revision": 2},
    )
    assert status == 201
    assert undone["revision"] == 3
    assert undone["operation"] == "undo"
    assert undone["source_revision"] == 2
    assert undone["target_revision"] == 1

    status, navigation = send(base, "/v1/histories/history.http-api/navigation")
    assert status == 200
    assert navigation["current_revision"] == 3
    assert navigation["can_undo"] is False
    assert navigation["can_redo"] is True

    status, unavailable = send(
        base, "/v1/histories/history.http-api/undo", method="POST",
        body={"expected_revision": 3},
    )
    assert status == 409
    assert unavailable["error"]["code"] == "NO_UNDO"

    status, redone = send(
        base, "/v1/histories/history.http-api/redo", method="POST",
        body={"expected_revision": 3},
    )
    assert status == 201
    assert redone["revision"] == 4
    assert redone["operation"] == "redo"
    assert redone["source_revision"] == 3
    assert redone["target_revision"] == 2

    status, conflict = send(
        base, "/v1/histories/history.http-api/undo", method="POST",
        body={"expected_revision": 3},
    )
    assert status == 409
    assert conflict["error"]["code"] == "REVISION_CONFLICT"

    status, invalid = send(
        base, "/v1/histories/history.http-api/undo", method="POST",
        body={"expected_revision": 4, "target_revision": 1},
    )
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_FIELDS"
    status, invalid_query = send(
        base, "/v1/histories/history.http-api/navigation?revision=1"
    )
    assert status == 400
    assert invalid_query["error"]["code"] == "UNEXPECTED_QUERY"
    assert audit.verify()


def test_http_api_new_edit_after_undo_clears_redo_stack(api):
    base, _audit, _service = api
    initial = make_history()
    send(
        base, "/v1/histories", method="POST",
        body={"history": initial.to_dict(), "expected_revision": 0},
    )
    send(
        base, "/v1/histories", method="POST",
        body={"history": initial.to_dict(), "expected_revision": 1},
    )
    status, undone = send(
        base, "/v1/histories/history.http-api/undo", method="POST",
        body={"expected_revision": 2},
    )
    assert status == 201
    assert undone["revision"] == 3

    edited = make_history()
    status, saved = send(
        base, "/v1/histories", method="POST",
        body={"history": edited.to_dict(), "expected_revision": 3},
    )
    assert status == 201
    assert saved["revision"] == 4

    status, navigation = send(base, "/v1/histories/history.http-api/navigation")
    assert status == 200
    assert navigation["can_redo"] is False
    assert navigation["redo_depth"] == 0
    status, unavailable = send(
        base, "/v1/histories/history.http-api/redo", method="POST",
        body={"expected_revision": 4},
    )
    assert status == 409
    assert unavailable["error"]["code"] == "NO_REDO"


def test_http_api_reorders_feature_presentation_without_changing_execution_order(api):
    base, audit, service = api
    history = FeatureHistory(
        "history.reorder",
        (
            FeatureNode.create("base", FeatureKind.MESH),
            FeatureNode.create("dependent", FeatureKind.MESH, ("base",)),
            FeatureNode.create("independent", FeatureKind.MESH),
        ),
        ("dependent", "independent"),
    )
    status, _created = send(base, "/v1/histories", method="POST", body={"history": history.to_dict(), "expected_revision": 0})
    assert status == 201
    status, saved = send(
        base, "/v1/histories/history.reorder/edit", method="POST",
        body={"expected_revision": 1, "operation": "reorder", "ordered_feature_ids": ["base", "independent", "dependent"]},
    )
    assert status == 201 and saved["revision"] == 2
    revision = service.generator_service.get_revision("history.reorder")
    assert tuple(node.feature_id for node in revision.history.nodes) == ("base", "independent", "dependent")
    assert revision.history.topological_order() == ("base", "independent", "dependent")

    status, invalid = send(
        base, "/v1/histories/history.reorder/edit", method="POST",
        body={"expected_revision": 2, "operation": "reorder", "ordered_feature_ids": ["dependent", "base", "independent"]},
    )
    assert status == 400 and invalid["error"]["code"] == "INVALID_REQUEST"
    status, strict = send(
        base, "/v1/histories/history.reorder/edit", method="POST",
        body={"expected_revision": 2, "operation": "reorder", "ordered_feature_ids": ["base", "independent", "dependent"], "cascade": True},
    )
    assert status == 400 and strict["error"]["code"] == "INVALID_FIELDS"
    assert audit.verify()



def test_http_api_lists_forks_and_merges_feature_history_branches(api):
    base, audit, service = api
    root = FeatureHistory(
        "history.http-api",
        (
            FeatureNode.create("base", FeatureKind.MESH),
            FeatureNode.create("body", FeatureKind.MESH, ("base",)),
        ),
        ("body",),
    )
    status, created = send(
        base, "/v1/histories", method="POST",
        body={"history": root.to_dict(), "expected_revision": 0},
    )
    assert status == 201 and created["revision"] == 1

    status, forked = send(
        base, "/v1/histories/history.http-api/branches", method="POST",
        body={
            "branch_history_id": "history.http-api.experiment",
            "branch_name": "experiment",
            "fork_revision": 1,
        },
    )
    assert status == 201
    assert forked["root_history_id"] == "history.http-api"
    assert forked["fork_revision"] == 1
    assert len(forked["fork_sha256"]) == 64

    status, branches = send(base, "/v1/histories/history.http-api/branches")
    assert status == 200
    assert [item["branch_history_id"] for item in branches["branches"]] == [
        "history.http-api.experiment"
    ]

    status, merged = send(
        base, "/v1/histories/history.http-api/merge", method="POST",
        body={
            "source_branch_history_id": "history.http-api.experiment",
            "expected_source_revision": 1,
            "expected_target_revision": 1,
        },
    )
    assert status == 201
    assert merged["operation"] == "merge"
    assert merged["revision"] == 2
    assert merged["merge_provenance"]["source_history_id"] == "history.http-api.experiment"

    status, revision = send(base, "/v1/histories/history.http-api?revision=2")
    assert status == 200
    assert revision["operation"] == "merge"
    assert revision["merge_provenance"]["algorithm_version"] == "feature-history-merge-v1"
    assert service.generator_service.get_revision("history.http-api").merge_provenance is not None
    assert audit.verify()


def test_http_api_branch_routes_reject_unknown_fields_and_bad_revisions(api):
    base, audit, _service = api
    root = FeatureHistory(
        "history.http-strict",
        (FeatureNode.create("body", FeatureKind.MESH),),
        ("body",),
    )
    status, _ = send(
        base, "/v1/histories", method="POST",
        body={"history": root.to_dict(), "expected_revision": 0},
    )
    assert status == 201

    status, invalid_fields = send(
        base, "/v1/histories/history.http-strict/branches", method="POST",
        body={
            "branch_history_id": "history.http-strict.bad",
            "branch_name": "bad",
            "unexpected": True,
        },
    )
    assert status == 400
    assert invalid_fields["error"]["code"] == "INVALID_FIELDS"

    status, invalid_revision = send(
        base, "/v1/histories/history.http-strict/branches", method="POST",
        body={
            "branch_history_id": "history.http-strict.bad",
            "branch_name": "bad",
            "fork_revision": True,
        },
    )
    assert status == 400
    assert invalid_revision["error"]["code"] == "INVALID_REVISION"

    status, invalid_merge = send(
        base, "/v1/histories/history.http-strict/merge", method="POST",
        body={
            "source_branch_history_id": "history.http-strict.missing",
            "expected_source_revision": 1,
            "expected_target_revision": 1,
            "force": True,
        },
    )
    assert status == 400
    assert invalid_merge["error"]["code"] == "INVALID_FIELDS"
    assert audit.verify()


def test_http_api_returns_structured_branch_merge_conflicts(api):
    base, audit, service = api
    root = FeatureHistory(
        "history.http-conflict",
        (FeatureNode.create("body", FeatureKind.MESH, parameters={"width": 1}),),
        ("body",),
    )
    status, _ = send(
        base, "/v1/histories", method="POST",
        body={"history": root.to_dict(), "expected_revision": 0},
    )
    assert status == 201
    status, _ = send(
        base, "/v1/histories/history.http-conflict/branches", method="POST",
        body={"branch_history_id": "history.http-conflict.source", "branch_name": "source"},
    )
    assert status == 201

    status, _ = send(
        base, "/v1/histories/history.http-conflict/branches", method="POST",
        body={"branch_history_id": "history.http-conflict.target", "branch_name": "target"},
    )
    assert status == 201

    status, _ = send(
        base, "/v1/histories/history.http-conflict.source/edit", method="POST",
        body={
            "expected_revision": 1,
            "operation": "replace",
            "feature_id": "body",
            "feature": FeatureNode.create("body", FeatureKind.MESH, parameters={"width": 2}).to_dict(),
        },
    )
    assert status == 201
    status, _ = send(
        base, "/v1/histories/history.http-conflict/edit", method="POST",
        body={
            "expected_revision": 1,
            "operation": "replace",
            "feature_id": "body",
            "feature": FeatureNode.create("body", FeatureKind.MESH, parameters={"width": 3}).to_dict(),
        },
    )
    assert status == 201

    status, conflict = send(
        base, "/v1/histories/history.http-conflict/merge", method="POST",
        body={
            "source_branch_history_id": "history.http-conflict.source",
            "expected_source_revision": 2,
            "expected_target_revision": 2,
        },
    )
    assert status == 409
    assert conflict["error"]["code"] == "MERGE_CONFLICT"
    assert conflict["error"]["conflicts"][0]["category"] == "node_content"
    assert service.generator_service.get_revision("history.http-conflict").revision == 2
    assert service.generator_service.get_revision("history.http-conflict.source").revision == 2
    assert audit.verify()


def test_control_center_browser_e2e_renders_authenticated_platform_status(api):
    playwright = pytest.importorskip("playwright.sync_api")
    base, audit, _ = api

    with playwright.sync_playwright() as browser_runtime:
        browser = browser_runtime.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(base + "/control-center", wait_until="networkidle")
            page.locator("#service-token").fill(TOKEN)
            page.get_by_role("button", name="Check service").click()
            page.get_by_text(
                "PARTIAL · Platform integration", exact=True
            ).wait_for(state="visible", timeout=5000)
            assert page.locator("#service-state").inner_text() == "PASS · CAD API READY"
            assert page.locator("#platform-overall-state").inner_text() == "PARTIAL · Platform integration"
            assert page.locator('[data-component-id="cad-generator"] .component-status').inner_text() == "READY"
            assert page.locator('[data-component-id="module-runtime"] .component-status').inner_text() == "UNKNOWN"
            assert page.locator('[data-component-id="physical-device-io"] .component-status').inner_text() == "UNSUPPORTED"
            page.locator('[data-app-id="cad-generator"]').wait_for(state="visible", timeout=5000)
            assert "REGISTERED · RUNNING" in page.locator('[data-app-id="cad-generator"]').inner_text()
            assert "Lifecycle controls unavailable" in page.locator('[data-app-id="cad-generator"]').inner_text()
            assert "NOT_REGISTERED · NOT_INSTALLED" in page.locator('[data-app-id="mechanics"]').inner_text()
            assert "must not be treated as READY" in page.locator("#platform-status-detail").inner_text()
        finally:
            browser.close()
    assert audit.verify()


@pytest.fixture
def workspace_api(tmp_path):
    service = CADGeneratorService(
        SQLiteFeatureHistoryStore(tmp_path / "workspace-source.sqlite3"),
        SQLiteFeatureArtifactCache(tmp_path / "workspace-artifacts.sqlite3"),
    )
    audit = SQLiteCADAPIAuditLog(tmp_path / "workspace-api-audit.sqlite3")
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    settings_store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    physics_bridge = create_builtin_physics_module_bridge()
    server = create_cad_generator_http_server(
        service,
        audit_log=audit,
        bearer_token=TOKEN,
        workspace_store=store,
        module_registry=physics_bridge.registry,
        settings_store=settings_store,
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", audit, store
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_workspace_http_api_create_list_get_and_update(workspace_api):
    base, audit, store = workspace_api
    status, created = send(
        base,
        "/v1/workspaces",
        method="POST",
        body={
            "name": "CAD Workspace",
            "description": "Main design",
            "metadata": {"domain": "cad", "tags": ["mechanics"]},
        },
    )
    assert status == 201
    record = created["workspace"]
    assert record["name"] == "CAD Workspace"
    assert record["revision"] == 1
    workspace_id = record["workspace_id"]

    status, listed = send(base, "/v1/workspaces?limit=10")
    assert status == 200
    assert listed["count"] == 1
    assert listed["workspaces"][0]["workspace_id"] == workspace_id

    status, fetched = send(base, f"/v1/workspaces/{workspace_id}")
    assert status == 200
    assert fetched["workspace"] == record

    status, updated = send(
        base,
        f"/v1/workspaces/{workspace_id}",
        method="PUT",
        body={
            "expected_revision": 1,
            "name": "CAD Workspace Updated",
            "description": "Updated",
            "metadata": {"domain": "engineering"},
        },
    )
    assert status == 200
    assert updated["workspace"]["revision"] == 2
    assert updated["workspace"]["name"] == "CAD Workspace Updated"
    assert store.get(workspace_id).revision == 2

    status, persisted = send(base, f"/v1/workspaces/{workspace_id}")
    assert status == 200
    assert persisted["workspace"]["name"] == "CAD Workspace Updated"
    assert persisted["workspace"]["description"] == "Updated"
    assert persisted["workspace"]["revision"] == 2

    status, updated_list = send(base, "/v1/workspaces?limit=10&offset=0")
    assert status == 200
    assert updated_list["workspaces"][0]["name"] == "CAD Workspace Updated"
    assert updated_list["has_more"] is False
    assert updated_list["offset"] == 0
    assert updated_list["limit"] == 10
    assert audit.verify()


def test_workspace_http_api_paginates_without_hiding_older_records(workspace_api):
    base, audit, _store = workspace_api
    created_ids = set()
    for index in range(5):
        status, created = send(
            base, "/v1/workspaces", method="POST",
            body={"name": f"Workspace {index}"},
        )
        assert status == 201
        created_ids.add(created["workspace"]["workspace_id"])

    status, first = send(base, "/v1/workspaces?limit=2&offset=0")
    assert status == 200
    assert first["count"] == 2
    assert first["offset"] == 0
    assert first["has_more"] is True

    status, second = send(base, "/v1/workspaces?limit=2&offset=2")
    assert status == 200
    assert second["count"] == 2
    assert second["offset"] == 2
    assert second["has_more"] is True

    status, third = send(base, "/v1/workspaces?limit=2&offset=4")
    assert status == 200
    assert third["count"] == 1
    assert third["offset"] == 4
    assert third["has_more"] is False

    returned_ids = {
        item["workspace_id"]
        for page in (first, second, third)
        for item in page["workspaces"]
    }
    assert returned_ids == created_ids
    status, invalid = send(base, "/v1/workspaces?offset=1000001")
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_OFFSET"
    assert audit.verify()


def test_workspace_http_api_has_more_is_false_on_exact_page_boundary(workspace_api):
    base, audit, _store = workspace_api
    for index in range(4):
        status, _created = send(
            base, "/v1/workspaces", method="POST",
            body={"name": f"Exact page workspace {index}"},
        )
        assert status == 201

    status, first = send(base, "/v1/workspaces?limit=2&offset=0")
    assert status == 200
    assert first["count"] == 2
    assert first["has_more"] is True

    status, second = send(base, "/v1/workspaces?limit=2&offset=2")
    assert status == 200
    assert second["count"] == 2
    assert second["has_more"] is False

    status, empty = send(base, "/v1/workspaces?limit=2&offset=4")
    assert status == 200
    assert empty["count"] == 0
    assert empty["has_more"] is False
    assert audit.verify()


def test_workspace_http_api_requires_authentication_and_reports_verified_status(workspace_api):
    base, audit, _store = workspace_api
    status, unauthorized = send(base, "/v1/workspaces", token=None)
    assert status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"

    status, platform = send(base, "/v1/platform/status")
    assert status == 200
    components = {item["id"]: item for item in platform["components"]}
    assert components["workspaces"]["status"] == "READY"
    assert "authenticated read" in components["workspaces"]["evidence"]
    assert components["settings"]["status"] == "READY"
    assert "authenticated read" in components["settings"]["evidence"]
    assert platform["status"] == "PARTIAL"
    assert audit.verify()


def test_workspace_http_api_reports_not_found_and_revision_conflict(workspace_api):
    base, audit, _store = workspace_api
    status, created = send(
        base, "/v1/workspaces", method="POST", body={"name": "Revision test"}
    )
    assert status == 201
    workspace_id = created["workspace"]["workspace_id"]

    status, missing = send(
        base, "/v1/workspaces/00000000-0000-0000-0000-000000000000"
    )
    assert status == 404
    assert missing["error"]["code"] == "WORKSPACE_NOT_FOUND"

    status, conflict = send(
        base,
        f"/v1/workspaces/{workspace_id}",
        method="PUT",
        body={
            "expected_revision": 9,
            "name": "Stale update",
            "description": "",
            "metadata": {},
        },
    )
    assert status == 409
    assert conflict["error"]["code"] == "REVISION_CONFLICT"
    assert audit.verify()


@pytest.mark.parametrize(
    ("path", "body", "expected_code"),
    [
        ("/v1/workspaces", {"unexpected": True}, "INVALID_FIELDS"),
        ("/v1/workspaces", {"name": "Bad", "metadata": []}, "INVALID_METADATA"),
        ("/v1/workspaces?unknown=1", None, "INVALID_QUERY"),
        ("/v1/workspaces?limit=501", None, "INVALID_LIMIT"),
        ("/v1/workspaces/not-a-uuid", None, "INVALID_WORKSPACE_ID"),
    ],
)
def test_workspace_http_api_rejects_invalid_requests(workspace_api, path, body, expected_code):
    base, audit, _store = workspace_api
    status, payload = send(base, path, method="POST" if body is not None else "GET", body=body)
    assert status == 400
    assert payload["error"]["code"] == expected_code
    assert audit.verify()


def test_workspace_http_api_does_not_expose_delete_or_accept_wrong_methods(workspace_api):
    base, audit, _store = workspace_api
    status, payload = send(base, "/v1/workspaces", method="DELETE")
    assert status == 405
    assert payload["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert audit.verify()


def test_control_center_browser_e2e_creates_lists_and_updates_workspaces(workspace_api):
    playwright = pytest.importorskip("playwright.sync_api")
    base, audit, _store = workspace_api

    with playwright.sync_playwright() as browser_runtime:
        browser = browser_runtime.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(base + "/control-center", wait_until="networkidle")
            page.locator("#service-token").fill(TOKEN)
            page.get_by_role("button", name="Check service").click()
            page.get_by_text("READY · 0 loaded", exact=True).wait_for(timeout=5000)

            page.locator("#workspace-name").fill("Browser E2E Workspace")
            page.locator("#workspace-description").fill("Created through Control Center")
            page.locator("#workspace-metadata").fill('{"source":"browser-e2e"}')
            page.get_by_role("button", name="Create workspace").click()
            page.get_by_role("button", name="Browser E2E Workspace").wait_for(timeout=5000)

            page.locator("#workspace-editor").wait_for(state="visible", timeout=5000)
            page.get_by_text("Selected revision 1. Updates use optimistic revision checks.", exact=True).wait_for(timeout=5000)
            page.locator("#workspace-edit-name").fill("Browser E2E Workspace Updated")
            page.locator("#workspace-list [data-workspace-id]").click()
            assert page.locator("#workspace-edit-name").input_value() == "Browser E2E Workspace Updated"
            assert page.locator("#workspace-edit-name").input_value() == "Browser E2E Workspace Updated"
            workspace_id = page.locator("#workspace-list [data-workspace-id]").get_attribute("data-workspace-id")
            with page.expect_response(
                lambda response: response.request.method == "PUT" and response.url.endswith("/v1/workspaces/" + workspace_id)
            ) as update_response:
                page.get_by_role("button", name="Save changes").click()
            assert json.loads(update_response.value.request.post_data)["name"] == "Browser E2E Workspace Updated"
            updated_payload = update_response.value.json()
            assert updated_payload["workspace"]["name"] == "Browser E2E Workspace Updated"
            assert updated_payload["workspace"]["revision"] == 2
            page.get_by_role("button", name="Browser E2E Workspace Updated").wait_for(timeout=5000)
            assert "revision 2" in page.locator("#workspace-edit-state").inner_text().lower()
            assert page.locator("#workspace-state").inner_text() == "READY · Saved"
        finally:
            browser.close()
    assert audit.verify()

def test_malformed_request_id_is_replaced_on_unauthorized_error_and_audit(api):
    base, audit, _ = api
    request = Request(
        base + "/v1/modules",
        headers={
            "Origin": base,
            "X-Request-ID": "bad id with spaces",
        },
    )
    with pytest.raises(HTTPError) as raised:
        urlopen(request, timeout=3)

    response = raised.value
    payload = json.loads(response.read())
    effective_id = response.headers["X-Request-ID"]
    assert response.code == 401
    assert effective_id != "bad id with spaces"
    assert str(UUID(effective_id)) == effective_id
    assert payload["request_id"] == effective_id
    assert payload["error"]["code"] == "UNAUTHORIZED"
    assert audit.verify()

    import sqlite3

    with sqlite3.connect(audit.database_path) as connection:
        records = connection.execute(
            "SELECT event_json FROM cad_api_audit ORDER BY sequence"
        ).fetchall()
    events = [json.loads(row[0]) for row in records]
    assert [event["event"] for event in events] == [
        "REQUEST_RECEIVED",
        "REQUEST_COMPLETED",
    ]
    assert all(event["request_id"] == effective_id for event in events)
    assert events[-1]["status"] == 401
    assert events[-1]["outcome"] == "UNAUTHORIZED"

def test_http_api_fails_closed_when_completion_audit_cannot_be_recorded(api, monkeypatch):
    base, audit, _ = api
    original_append = audit.append

    def fail_completion(**kwargs):
        if kwargs.get("event") == "REQUEST_COMPLETED":
            raise OSError("simulated audit storage failure")
        return original_append(**kwargs)

    monkeypatch.setattr(audit, "append", fail_completion)
    supplied = "audit-failure-123"
    request = Request(
        base + "/health",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "X-Request-ID": supplied,
        },
    )
    with pytest.raises(HTTPError) as raised:
        urlopen(request, timeout=3)

    response = raised.value
    payload = json.loads(response.read())
    assert response.code == 503
    assert response.headers["X-Request-ID"] == supplied
    assert payload == {
        "error": {
            "code": "AUDIT_UNAVAILABLE",
            "message": "Audit completion could not be recorded",
        },
        "request_id": supplied,
    }
    assert audit.verify()
    assert audit.count() == 1

def test_http_api_fails_closed_when_request_audit_cannot_be_started(api, monkeypatch):
    base, audit, _ = api

    def fail_start(**kwargs):
        raise OSError("simulated audit storage unavailable")

    monkeypatch.setattr(audit, "append", fail_start)
    supplied = "audit-start-123"
    request = Request(
        base + "/health",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "X-Request-ID": supplied,
        },
    )
    with pytest.raises(HTTPError) as raised:
        urlopen(request, timeout=3)

    response = raised.value
    payload = json.loads(response.read())
    assert response.code == 503
    assert response.headers["X-Request-ID"] == supplied
    assert payload == {
        "error": {
            "code": "AUDIT_UNAVAILABLE",
            "message": "Audit storage is unavailable",
        },
        "request_id": supplied,
    }
    assert audit.count() == 0
    assert audit.verify()

@pytest.mark.parametrize(
    ("path", "method", "expected_status", "expected_code"),
    (
        ("/v1/modules/org.unknown.module", "GET", 404, "MODULE_NOT_FOUND"),
        ("/v1/modules", "POST", 405, "METHOD_NOT_ALLOWED"),
        ("/v1/modules?unexpected=true", "GET", 400, "UNEXPECTED_QUERY"),
    ),
)
def test_request_id_is_correlated_across_domain_error_responses_and_audit(
    api, path, method, expected_status, expected_code
):
    base, audit, _ = api
    request_id = f"domain-error-{expected_status}"
    request = Request(
        base + path,
        data=b"{}" if method == "POST" else None,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "X-Request-ID": request_id,
            **({"Content-Type": "application/json"} if method == "POST" else {}),
        },
        method=method,
    )
    try:
        response = urlopen(request, timeout=3)
    except HTTPError as exc:
        response = exc

    payload = json.loads(response.read())
    assert response.code == expected_status
    assert response.headers["X-Request-ID"] == request_id
    assert payload["request_id"] == request_id
    assert payload["error"]["code"] == expected_code
    assert audit.verify()

    import sqlite3

    with sqlite3.connect(audit.database_path) as connection:
        records = connection.execute(
            "SELECT event_json FROM cad_api_audit ORDER BY sequence"
        ).fetchall()
    events = [json.loads(row[0]) for row in records]
    matching = [event for event in events if event["request_id"] == request_id]
    assert [event["event"] for event in matching] == [
        "REQUEST_RECEIVED",
        "REQUEST_COMPLETED",
    ]
    assert matching[-1]["status"] == expected_status
    assert matching[-1]["outcome"] == expected_code



def test_settings_api_exposes_typed_effective_values_and_secret_boundary(api):
    base, audit, _ = api
    status, payload = send(base, "/v1/settings")

    assert status == 200
    assert payload["schema_version"] == "1.0"
    settings = {item["key"]: item for item in payload["settings"]}
    assert settings["control_center.theme"]["value"] == "dark"
    assert settings["control_center.theme"]["value_type"] == "enum"
    assert settings["control_center.workspace_page_size"]["value"] == 50
    assert payload["secret_settings"]["supported"] is False
    assert "OS-backed secret provider" in payload["secret_settings"]["reason"]
    assert audit.verify()


def test_settings_api_updates_with_compare_and_swap_and_returns_conflict(api):
    base, audit, _ = api
    status, payload = send(
        base, "/v1/settings/control_center.theme", method="PUT",
        body={"value": "light", "expected_revision": 1},
    )
    assert status == 200
    assert payload["setting"]["value"] == "light"
    assert payload["setting"]["revision"] == 2

    conflict_status, conflict = send(
        base, "/v1/settings/control_center.theme", method="PUT",
        body={"value": "dark", "expected_revision": 1},
    )
    assert conflict_status == 409
    assert conflict["error"]["code"] == "SETTING_REVISION_CONFLICT"

    read_status, current = send(base, "/v1/settings/control_center.theme")
    assert read_status == 200
    assert current["setting"]["value"] == "light"
    assert current["setting"]["revision"] == 2
    assert audit.verify()


def test_settings_api_rejects_invalid_types_and_unknown_keys(api):
    base, audit, _ = api
    status, invalid = send(
        base, "/v1/settings/control_center.workspace_page_size", method="PUT",
        body={"value": True, "expected_revision": 1},
    )
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_REQUEST"

    missing_status, missing = send(base, "/v1/settings/credentials.api_token")
    assert missing_status == 404
    assert missing["error"]["code"] == "SETTING_NOT_FOUND"
    assert audit.verify()


def test_settings_api_history_and_restore_are_append_only(api):
    base, audit, _ = api
    update_status, _updated = send(
        base, "/v1/settings/control_center.theme", method="PUT",
        body={"value": "light", "expected_revision": 1},
    )
    assert update_status == 200

    history_status, history = send(
        base, "/v1/settings/control_center.theme/history"
    )
    assert history_status == 200
    assert [(item["revision"], item["value"]) for item in history["history"]] == [
        (1, "dark"), (2, "light")
    ]

    restore_status, restored = send(
        base, "/v1/settings/control_center.theme/restore", method="POST",
        body={"target_revision": 1, "expected_revision": 2},
    )
    assert restore_status == 200
    assert restored["setting"]["value"] == "dark"
    assert restored["setting"]["revision"] == 3

    final_status, final_history = send(
        base, "/v1/settings/control_center.theme/history"
    )
    assert final_status == 200
    assert [item["value"] for item in final_history["history"]] == [
        "dark", "light", "dark"
    ]
    assert audit.verify()


def test_control_center_browser_e2e_saves_and_reloads_local_settings(workspace_api):
    playwright = pytest.importorskip("playwright.sync_api")
    base, audit, _store = workspace_api

    with playwright.sync_playwright() as browser_runtime:
        browser = browser_runtime.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(base + "/control-center", wait_until="networkidle")
            page.locator("#service-token").fill(TOKEN)
            page.get_by_role("button", name="Check service").click()
            page.get_by_text("READY · Settings loaded", exact=True).wait_for(timeout=5000)

            assert page.locator("#settings-theme").input_value() == "dark"
            assert page.locator("#settings-page-size").input_value() == "50"
            page.locator("#settings-theme").select_option("light")
            page.locator("#settings-page-size").fill("20")
            assert page.get_by_role("button", name="Save settings").is_enabled()

            with page.expect_response(
                lambda response: response.request.method == "GET" and
                response.url.endswith("/v1/workspaces?limit=20&offset=0")
            ):
                page.get_by_role("button", name="Save settings").click()

            page.get_by_text("READY · Settings saved", exact=True).wait_for(timeout=5000)
            assert page.locator("html").get_attribute("data-theme") == "light"
            assert page.locator("#settings-page-size").input_value() == "20"
            assert "control_center.theme · r2 · light" in page.locator("#settings-history").inner_text()
            assert "control_center.workspace_page_size · r2 · 20" in page.locator("#settings-history").inner_text()

            page.reload(wait_until="networkidle")
            page.locator("#service-token").fill(TOKEN)
            page.get_by_role("button", name="Check service").click()
            page.get_by_text("READY · Settings loaded", exact=True).wait_for(timeout=5000)
            assert page.locator("#settings-theme").input_value() == "light"
            assert page.locator("#settings-page-size").input_value() == "20"
            assert page.locator("html").get_attribute("data-theme") == "light"
        finally:
            browser.close()
    assert audit.verify()


def test_control_center_browser_e2e_renders_diagnostics_and_recent_activity(workspace_api):
    playwright = pytest.importorskip("playwright.sync_api")
    base, audit, _store = workspace_api

    with playwright.sync_playwright() as browser_runtime:
        browser = browser_runtime.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(base + "/control-center", wait_until="networkidle")
            page.locator("#service-token").fill(TOKEN)
            page.get_by_role("button", name="Check service").click()
            page.get_by_text("PARTIAL · Snapshot", exact=True).wait_for(timeout=5000)

            diagnostics = page.locator("#diagnostics-components").inner_text()
            assert "diagnostics" in diagnostics
            assert "audit-browser" in diagnostics
            assert "host" in diagnostics.lower() or "runtime" in diagnostics.lower()
            activity = page.locator("#activity-list").inner_text()
            assert "REQUEST_RECEIVED" in activity or "REQUEST_COMPLETED" in activity
            assert "127.0.0.1" not in activity
            assert page.get_by_role("button", name="Refresh report").is_enabled()

            with page.expect_response(
                lambda response: response.request.method == "GET" and
                response.url.endswith("/v1/activity?limit=25")
            ):
                page.get_by_role("button", name="Refresh report").click()
            page.get_by_text("PARTIAL · Snapshot", exact=True).wait_for(timeout=5000)
        finally:
            browser.close()
    assert audit.verify()
