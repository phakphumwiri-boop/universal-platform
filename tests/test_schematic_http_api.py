import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from universal_platform.engineering import (
    CADGeneratorService,
    SQLiteCADAPIAuditLog,
    SQLiteFeatureArtifactCache,
    SQLiteFeatureHistoryStore,
    create_cad_generator_http_server,
)
from universal_platform.hardware.schematic import Component, Pin, SchematicModel
from universal_platform.hardware.schematic_layout import (
    ComponentPlacement,
    SchematicLayout,
    SchematicPoint,
    SymbolDefinition,
    SymbolGraphic,
    SymbolGraphicKind,
    SymbolPin,
)
from universal_platform.hardware.schematic_layout_store import (
    SQLiteSchematicLayoutStore,
)
from universal_platform.hardware.schematic_store import SQLiteSchematicStore

TOKEN = "schematic-api-test-token-" + ("x" * 32)


@pytest.fixture
def api(tmp_path):
    service = CADGeneratorService(
        SQLiteFeatureHistoryStore(tmp_path / "history.sqlite3"),
        SQLiteFeatureArtifactCache(tmp_path / "artifacts.sqlite3"),
    )
    audit = SQLiteCADAPIAuditLog(tmp_path / "audit.sqlite3")
    database = tmp_path / "schematics.sqlite3"
    store = SQLiteSchematicStore(database)
    layout_store = SQLiteSchematicLayoutStore(database)
    server = create_cad_generator_http_server(
        service, audit_log=audit, bearer_token=TOKEN, schematic_store=store,
        schematic_layout_store=layout_store,
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", audit
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def send(base, path, *, method="GET", body=None, token=TOKEN):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def snapshot():
    return SchematicModel((
        Component("component.r1", "R1", "resistor", (Pin("r1.1", "1", "A"),)),
    ), ()).to_dict()


def test_authenticated_schematic_create_read_update_and_list(api):
    base, audit = api
    status, created = send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None,
    })
    assert status == 200
    assert created["revision"] == 1
    assert created["schematic"] == snapshot()

    status, loaded = send(base, "/v1/schematics/power-board")
    assert status == 200
    # Each HTTP request receives a fresh audit correlation ID; compare the
    # persisted document fields rather than request-scoped metadata.
    assert {key: value for key, value in loaded.items() if key != "request_id"} == {
        key: value for key, value in created.items() if key != "request_id"
    }
    assert loaded["request_id"] != created["request_id"]

    status, updated = send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": 1,
    })
    assert status == 200
    assert updated["revision"] == 2

    status, listing = send(base, "/v1/schematics")
    assert status == 200
    assert listing["count"] == 1
    assert listing["schematics"][0]["revision"] == 2
    assert audit.verify()


def test_schematic_api_rejects_unauthorized_unknown_and_stale_writes(api):
    base, _ = api
    status, unauthorized = send(base, "/v1/schematics", token=None)
    assert status == 401
    assert unauthorized["error"]["code"] == "UNAUTHORIZED"

    status, missing = send(base, "/v1/schematics/missing-board")
    assert status == 404
    assert missing["error"]["code"] == "SCHEMATIC_NOT_FOUND"

    send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None,
    })
    status, conflict = send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None,
    })
    assert status == 409
    assert conflict["error"]["code"] == "SCHEMATIC_REVISION_CONFLICT"


def test_schematic_api_rejects_invalid_models_and_unknown_fields(api):
    base, _ = api
    status, invalid = send(base, "/v1/schematics/bad-board", method="PUT", body={
        "schematic": {"schema_version": "99", "components": [], "nets": []},
        "expected_revision": None,
    })
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_REQUEST"

    status, fields = send(base, "/v1/schematics/bad-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None, "force": True,
    })
    assert status == 400
    assert fields["error"]["code"] == "INVALID_FIELDS"


def test_schematic_erc_endpoint_checks_persisted_revision(api):
    base, audit = api
    model = SchematicModel((
        Component("component.u1", "U1", "generic", (Pin("u1.in", "1", "IN"),)),
    ), ()).to_dict()
    status, saved = send(base, "/v1/schematics/control-board", method="PUT", body={
        "schematic": model, "expected_revision": None,
    })
    assert status == 200
    status, checked = send(base, "/v1/schematics/control-board/erc", method="POST", body={})
    assert status == 200
    assert checked["revision"] == saved["revision"]
    assert checked["result"]["status"] == "FAIL"
    assert checked["result"]["findings"][0]["rule_id"] == "ERC-PIN-001"
    assert audit.verify()


def test_schematic_erc_rejects_unsaved_document_and_nonempty_body(api):
    base, _ = api
    status, missing = send(base, "/v1/schematics/not-saved/erc", method="POST", body={})
    assert status == 404
    assert missing["error"]["code"] == "SCHEMATIC_NOT_FOUND"
    model = SchematicModel((), ()).to_dict()
    send(base, "/v1/schematics/empty-board", method="PUT", body={
        "schematic": model, "expected_revision": None,
    })
    status, invalid = send(base, "/v1/schematics/empty-board/erc", method="POST", body={"force": True})
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_FIELDS"

def test_schematic_workbench_serves_graphical_canvas_controls(api):
    base, _ = api
    with urlopen(base + "/schematic-editor", timeout=5) as response:
        page = response.read().decode("utf-8")
    with urlopen(base + "/static/schematic_editor.js", timeout=5) as response:
        script = response.read().decode("utf-8")
    assert 'id="schematic-canvas"' in page
    assert 'id="add-resistor"' in page
    assert 'id="redraw"' in page
    assert "function drawCanvas(model)" in script
    assert "function selectPin(ref, name)" in script
    assert "pointermove" in script
    assert "Save revision to persist" in script


def layout_snapshot():
    return SchematicLayout(
        "layout.power-board", 200, 120,
        (SymbolDefinition(
            "resistor", 20, 10,
            (SymbolPin("1", SchematicPoint(-10, 0)),),
            (SymbolGraphic("body", SymbolGraphicKind.RECTANGLE,
                           (SchematicPoint(-5, -3), SchematicPoint(5, 3))),),
        ),),
        (ComponentPlacement("component.r1", 40, 40),),
        (),
    ).to_dict()


def test_authenticated_layout_api_persists_revisions_and_reopens(api):
    base, audit = api
    status, _ = send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None,
    })
    assert status == 200
    status, saved = send(base, "/v1/schematics/power-board/layout", method="PUT", body={
        "layout": layout_snapshot(), "expected_revision": None,
    })
    assert status == 200
    assert saved["revision"] == 1
    status, loaded = send(base, "/v1/schematics/power-board/layout")
    assert status == 200
    assert loaded["layout"] == layout_snapshot()
    assert loaded["revision"] == 1
    status, updated = send(base, "/v1/schematics/power-board/layout", method="PUT", body={
        "layout": layout_snapshot(), "expected_revision": 1,
    })
    assert status == 200
    assert updated["revision"] == 2
    assert audit.verify()


def test_layout_api_rejects_missing_schematic_stale_revision_and_invalid_geometry(api):
    base, _ = api
    status, missing = send(base, "/v1/schematics/not-saved/layout", method="PUT", body={
        "layout": layout_snapshot(), "expected_revision": None,
    })
    assert status == 404
    assert missing["error"]["code"] == "SCHEMATIC_NOT_FOUND"

    send(base, "/v1/schematics/power-board", method="PUT", body={
        "schematic": snapshot(), "expected_revision": None,
    })
    status, invalid = send(base, "/v1/schematics/power-board/layout", method="PUT", body={
        "layout": dict(layout_snapshot(), unexpected=True), "expected_revision": None,
    })
    assert status == 400
    assert invalid["error"]["code"] == "INVALID_SCHEMATIC_LAYOUT"

    send(base, "/v1/schematics/power-board/layout", method="PUT", body={
        "layout": layout_snapshot(), "expected_revision": None,
    })
    status, conflict = send(base, "/v1/schematics/power-board/layout", method="PUT", body={
        "layout": layout_snapshot(), "expected_revision": None,
    })
    assert status == 409
    assert conflict["error"]["code"] == "SCHEMATIC_LAYOUT_REVISION_CONFLICT"
