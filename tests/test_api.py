"""HTTP-level tests for the Flask console."""

from __future__ import annotations

import hashlib

ALL_IDS = [
    "tape-a:atlas/design.md",
    "tape-a:atlas/drawing.dxf",
    "tape-a:shared/glossary.txt",
    "tape-b:atlas/model.step",
    "tape-b:shared/logo.png",
    "tape-b:legacy/runbook.pdf",
    "tape-c:atlas/report.pdf",
    "tape-c:shared/photo.jpg",
]


def plan(client, order, staging_limit=262_144, max_mounts=4):
    return client.post(
        "/api/plan",
        json={
            "order": order,
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
        },
    )


def test_index_renders_catalog(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for needle in ["tape-a", "atlas/design.md", "交付队列"]:
        assert needle in html


def test_volumes_api(client):
    payload = client.get("/api/volumes").get_json()
    assert len(payload["volumes"]) == 3
    assert sum(len(v["files"]) for v in payload["volumes"]) == 8
    first = payload["volumes"][0]
    assert first["files"][0]["offset"] >= 0
    assert len(first["files"][0]["sha256"]) == 64


def test_plan_happy_path(client):
    response = plan(client, ALL_IDS)
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["feasible"] is True
    assert payload["min_mounts"] == 3
    assert payload["peak_staging"] <= 262_144
    assert [f["id"] for f in payload["plan"]["files"]] == ALL_IDS


def test_plan_mount_limit_infeasible(client):
    response = plan(client, ALL_IDS, max_mounts=1)
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["feasible"] is False
    assert payload["reason"] == "mount_limit"
    assert "3" in payload["message"]


def test_plan_staging_limit_infeasible_but_with_hint(client):
    response = plan(client, ALL_IDS, staging_limit=10_000)
    payload = response.get_json()
    assert payload["feasible"] is False
    assert payload["reason"] == "staging_too_small"
    assert payload["min_staging"] == 180_000
    assert payload["suggestion"]["min_staging"] == 180_000


def test_plan_validation_errors(client):
    assert plan(client, []).status_code == 400
    assert plan(client, ALL_IDS + ALL_IDS).status_code == 400
    assert plan(client, ["nope"]).status_code == 400
    assert plan(client, ALL_IDS, staging_limit=0).status_code == 400
    assert plan(client, ALL_IDS, max_mounts="x").status_code == 400
    bad = client.post("/api/plan", json={"order": ALL_IDS, "staging_limit": 1 << 40})
    assert bad.status_code == 400


def test_run_and_download(client, catalog):
    plan_response = plan(client, ALL_IDS).get_json()
    response = client.post(
        "/api/run",
        json={
            "order": ALL_IDS,
            "plan": plan_response["plan"],
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert response.status_code == 200
    record = response.get_json()
    assert record["status"] == "delivered"
    assert [item["name"] for item in record["delivered"]] == [
        "atlas/design.md",
        "atlas/drawing.dxf",
        "shared/glossary.txt",
        "atlas/model.step",
        "shared/logo.png",
        "legacy/runbook.pdf",
        "atlas/report.pdf",
        "shared/photo.jpg",
    ]
    for index, file_id in enumerate(ALL_IDS):
        download = client.get(f"/download/{record['run_id']}/{index}")
        assert download.status_code == 200
        assert len(download.data) == catalog.files_by_id[file_id].size
        assert (
            hashlib.sha256(download.data).hexdigest()
            == catalog.files_by_id[file_id].sha256
        )
        assert download.headers["Content-Disposition"].startswith("attachment")


def test_run_with_fault_only_delivered_downloadable(client):
    order = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf"]
    plan_response = plan(client, order, staging_limit=262_144).get_json()
    response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_response["plan"],
            "staging_limit": 262_144,
            "max_mounts": 4,
            "fault_enabled": True,
            "fault_file_id": "tape-a:atlas/drawing.dxf",
        },
    )
    record = response.get_json()
    assert record["status"] == "failed"
    assert record["failure"]["reason"] == "tape_read_error"
    assert [item["name"] for item in record["delivered"]] == ["atlas/design.md"]

    ok = client.get(f"/download/{record['run_id']}/0")
    assert ok.status_code == 200
    forbidden = client.get(f"/download/{record['run_id']}/1")
    assert forbidden.status_code == 403
    missing_run = client.get("/download/run-deadbeef/0")
    assert missing_run.status_code == 404


def test_run_rejects_infeasible_limits(client):
    order = ALL_IDS
    plan_response = plan(client, order).get_json()
    response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_response["plan"],
            "staging_limit": 262_144,
            "max_mounts": 1,
        },
    )
    assert response.status_code == 422


def test_run_rejects_bad_fault_file(client):
    order = ["tape-a:atlas/design.md"]
    plan_response = plan(client, order, staging_limit=10_000).get_json()
    response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_response["plan"],
            "staging_limit": 10_000,
            "max_mounts": 2,
            "fault_enabled": True,
            "fault_file_id": "tape-b:atlas/model.step",
        },
    )
    assert response.status_code == 400


def test_unknown_run_status(client):
    assert client.get("/api/run/run-nope").status_code == 404


def test_healthz(client):
    assert client.get("/healthz").get_json() == {"ok": True}
