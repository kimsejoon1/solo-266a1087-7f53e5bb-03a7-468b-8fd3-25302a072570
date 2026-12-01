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


# --- resume after a simulated fault ---------------------------------------


def _start_faulted(client, order, *, staging_limit=262_144, max_mounts=4, after=90_000):
    plan_response = plan(client, order, staging_limit=staging_limit, max_mounts=max_mounts)
    assert plan_response.status_code == 200
    response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_response.get_json()["plan"],
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
            "fault_enabled": True,
            "fault_file_id": order[1],
            "fault_after_bytes": after,
        },
    )
    assert response.status_code == 200
    return response.get_json()


def _other_run(client, app, order, *, staging_limit=262_144, max_mounts=6):
    """Use the shared drive from an unrelated round, invalidating the head."""
    from app.executor import execute_plan
    from app.solver import PlanItem, solve

    catalog = app.extensions["catalog_store"].get()
    items = [
        PlanItem(
            index=index,
            file_id=catalog.files_by_id[fid].file_id,
            name=catalog.files_by_id[fid].name,
            volume_id=catalog.files_by_id[fid].volume_id,
            volume_label=catalog.files_by_id[fid].volume_label,
            offset=catalog.files_by_id[fid].offset,
            size=catalog.files_by_id[fid].size,
            sha256=catalog.files_by_id[fid].sha256,
        )
        for index, fid in enumerate(order)
    ]
    plan = solve(items, staging_limit)["plan"]
    return execute_plan(
        catalog=catalog,
        plan=plan,
        selected=[catalog.files_by_id[fid] for fid in order],
        staging_limit=staging_limit,
        max_mounts=max_mounts,
        drive=app.extensions["tape_drive"],
        run_id="run-other",
    )


TWO = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf"]


def test_run_fault_response_exposes_resume_state(client):
    record = _start_faulted(client, TWO)
    assert record["status"] == "failed"
    resume = record["resume"]
    assert resume["available"] is True
    assert resume["preview"]["mode"] == "direct"
    assert resume["file_id"] == "tape-a:atlas/drawing.dxf"
    assert resume["bytes_read"] == 90_000
    assert resume["retained"]["partial_bytes"] == 90_000


def test_resume_direct_then_only_delivered_downloadable(client, catalog):
    record = _start_faulted(client, TWO)
    run_id = record["run_id"]
    # Only the first file was delivered.
    assert client.get(f"/download/{run_id}/0").status_code == 200
    assert client.get(f"/download/{run_id}/1").status_code == 403

    response = client.post(f"/api/run/{run_id}/resume", json={})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "delivered"
    assert [item["name"] for item in payload["delivered"]] == [
        "atlas/design.md",
        "atlas/drawing.dxf",
    ]
    assert payload["resume"]["attempts"] == 1
    assert payload["resume"]["history"][0]["mode"] == "direct"
    for index, file_id in enumerate(TWO):
        download = client.get(f"/download/{run_id}/{index}")
        assert download.status_code == 200
        assert (
            hashlib.sha256(download.data).hexdigest()
            == catalog.files_by_id[file_id].sha256
        )


def test_duplicate_resume_request_executes_once(client):
    record = _start_faulted(client, TWO)
    run_id = record["run_id"]
    first = client.post(f"/api/run/{run_id}/resume", json={})
    second = client.post(f"/api/run/{run_id}/resume", json={})
    assert first.status_code == 200 and second.status_code == 200
    payload = second.get_json()
    assert payload["status"] == "delivered"
    assert payload["resume"]["attempts"] == 1
    assert [item["name"] for item in payload["delivered"]] == [
        "atlas/design.md",
        "atlas/drawing.dxf",
    ]


def test_resume_remounts_after_other_round(client, app):
    record = _start_faulted(client, TWO)
    run_id = record["run_id"]
    _other_run(client, app, TWO)
    preview = client.post(f"/api/run/{run_id}/resume-preview", json={}).get_json()
    assert preview["preview"]["mode"] == "remount"

    response = client.post(f"/api/run/{run_id}/resume", json={})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "delivered"
    assert payload["resume"]["history"][0]["mode"] == "remount"
    assert payload["mounts_used"] == 2  # 1 initial + 1 remount
    assert any(
        s["type"] == "mount" and s.get("reason") == "resume_remount"
        for s in payload["steps"]
    )
    assert any(s["type"] == "resume_seek" for s in payload["steps"])


def test_resume_blocked_when_mounts_short_keeps_links(client, app):
    # The whole plan fits in one mount, so after the fault no mount is left.
    record = _start_faulted(client, TWO, max_mounts=1)
    run_id = record["run_id"]
    assert record["mounts_used"] == 1 and record["max_mounts"] == 1
    # Take the drive so the remount is required; only 0 mounts remain.
    _other_run(client, app, TWO)
    before = client.get(f"/api/run/{run_id}").get_json()
    response = client.post(f"/api/run/{run_id}/resume", json={})
    assert response.status_code == 422
    body = response.get_json()
    assert body["reason"] == "mount_limit"
    assert body["resume"]["blocked"]["needed_mounts"] == 1
    assert body["resume"]["blocked"]["remaining_mounts"] == 0
    after = client.get(f"/api/run/{run_id}").get_json()
    # The failed round was not modified and its delivered link still works.
    assert after["steps"] == before["steps"]
    assert after["status"] == "failed"
    assert client.get(f"/download/{run_id}/0").status_code == 200


def test_resume_unknown_run(client):
    assert client.post("/api/run/run-nope/resume", json={}).status_code == 404
    assert client.post("/api/run/run-nope/resume-preview", json={}).status_code == 404


def test_resume_rejected_after_complete_run(client):
    plan_response = plan(client, TWO).get_json()
    response = client.post(
        "/api/run",
        json={
            "order": TWO,
            "plan": plan_response["plan"],
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    run_id = response.get_json()["run_id"]
    assert response.get_json()["resume"]["available"] is False
    assert client.post(f"/api/run/{run_id}/resume", json={}).status_code == 409


def test_concurrent_duplicate_resume_executes_once(client, app, monkeypatch):
    """Two simultaneous resume requests must not both execute the round."""
    import threading
    import time

    import app as app_module

    record = _start_faulted(client, TWO)
    run_id = record["run_id"]

    original = app_module.resume_plan
    calls = {"count": 0}
    count_lock = threading.Lock()

    def slow_resume(**kwargs):
        with count_lock:
            calls["count"] += 1
        time.sleep(0.1)  # widen the window so the two requests overlap
        return original(**kwargs)

    monkeypatch.setattr(app_module, "resume_plan", slow_resume)

    barrier = threading.Barrier(2)
    results = []

    def worker():
        local_client = app.test_client()
        barrier.wait()
        response = local_client.post(f"/api/run/{run_id}/resume", json={})
        results.append((response.status_code, response.get_json()))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls["count"] == 1
    assert all(status == 200 for status, _ in results)
    payload = results[-1][1]
    assert payload["status"] == "delivered"
    assert payload["resume"]["attempts"] == 1
