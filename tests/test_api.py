from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from fastapi import FastAPI

from process_launcher.config import load_config
from process_launcher.models import PeriodicRun, PeriodicRunStatus
from process_launcher.server import create_app, initialize_app_state, shutdown_app_state


async def wait_for_process(client: httpx.AsyncClient, pid: int, status: str, timeout: float = 3.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/processes/{pid}")
        if response.status_code == 200 and response.json()["status"] == status:
            return response.json()
        await asyncio.sleep(0.05)
    raise AssertionError(f"process {pid} did not reach {status}")


@pytest.mark.asyncio
async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_run_command(client: httpx.AsyncClient) -> None:
    response = await client.post("/run", json={"command": [sys.executable, "-c", "print('hello')"]})
    assert response.status_code == 200
    assert response.json()["pid"] > 0
    assert response.json()["output_file"]


@pytest.mark.asyncio
async def test_run_command_with_label(client: httpx.AsyncClient) -> None:
    response = await client.post("/run", json={"command": [sys.executable, "-c", "print('hello')"], "label": "demo"})
    pid = response.json()["pid"]
    process = await wait_for_process(client, pid, "exited")
    assert process["label"] == "demo"


@pytest.mark.asyncio
async def test_run_command_with_timeout(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "import time; time.sleep(5)"], "timeout": 0.2},
    )
    pid = response.json()["pid"]
    process = await wait_for_process(client, pid, "killed")
    assert process["status"] == "killed"


@pytest.mark.asyncio
async def test_list_processes(client: httpx.AsyncClient) -> None:
    await client.post("/run", json={"command": [sys.executable, "-c", "print('one')"]})
    response = await client.get("/processes")
    assert response.status_code == 200
    assert len(response.json()) >= 1


@pytest.mark.asyncio
async def test_list_processes_running_only(client: httpx.AsyncClient) -> None:
    await client.post("/run", json={"command": [sys.executable, "-c", "import time; time.sleep(1)"]})
    await client.post("/run", json={"command": [sys.executable, "-c", "print('done')"]})
    await asyncio.sleep(0.1)
    response = await client.get("/processes", params={"running_only": True})
    assert all(item["status"] == "running" for item in response.json())


@pytest.mark.asyncio
async def test_get_process_detail(client: httpx.AsyncClient) -> None:
    response = await client.post("/run", json={"command": [sys.executable, "-c", "print('hi')"]})
    pid = response.json()["pid"]
    detail = await client.get(f"/processes/{pid}")
    assert detail.status_code == 200
    assert detail.json()["pid"] == pid


@pytest.mark.asyncio
async def test_get_process_not_found(client: httpx.AsyncClient) -> None:
    response = await client.get("/processes/999999")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_stop_process(client: httpx.AsyncClient) -> None:
    response = await client.post("/run", json={"command": [sys.executable, "-c", "import time; time.sleep(5)"]})
    pid = response.json()["pid"]
    stopped = await client.post(f"/processes/{pid}/stop")
    assert stopped.status_code == 200
    process = await wait_for_process(client, pid, "killed")
    assert process["status"] == "killed"


@pytest.mark.asyncio
async def test_get_output(client: httpx.AsyncClient) -> None:
    response = await client.post("/run", json={"command": [sys.executable, "-c", "print('alpha')"]})
    pid = response.json()["pid"]
    await wait_for_process(client, pid, "exited")
    output = await client.get(f"/processes/{pid}/output")
    assert "alpha" in output.json()["content"]


@pytest.mark.asyncio
async def test_get_output_tail(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('1'); print('2'); print('3')"]},
    )
    pid = response.json()["pid"]
    await wait_for_process(client, pid, "exited")
    output = await client.get(f"/processes/{pid}/output", params={"tail": 2})
    assert output.json()["content"] == "2\n3"


@pytest.mark.asyncio
async def test_api_based_always_on_is_rejected(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "import time; time.sleep(5)"], "label": "demo", "always_on": True},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_services_endpoint_not_available(client: httpx.AsyncClient) -> None:
    response = await client.get("/services")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_restart_unknown_declared_service_returns_404(client: httpx.AsyncClient) -> None:
    response = await client.post("/declared-services/missing/restart")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_openapi_spec(client: httpx.AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert "paths" in response.json()


@pytest.mark.asyncio
async def test_list_scheduled_empty(client: httpx.AsyncClient) -> None:
    response = await client.get("/scheduled")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_list_periodic_empty(client: httpx.AsyncClient) -> None:
    response = await client.get("/periodic")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_periodic_write_endpoints_are_not_available(client: httpx.AsyncClient) -> None:
    assert (await client.post("/periodic/demo/run-now")).status_code == 404
    assert (await client.post("/periodic/demo/enable")).status_code == 404
    assert (await client.post("/periodic/demo/disable")).status_code == 404


@pytest.mark.asyncio
async def test_periodic_interval_job_records_run(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "launcher.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "logging": {"dir": "logs"},
                "storage": {"sqlite_path": "state/launcher.db"},
                "periodic_jobs": {
                    "fast_periodic": {
                        "label": "fast_periodic",
                        "command": [sys.executable, "-c", "print('periodic ok')"],
                        "schedule": {"type": "interval", "every_seconds": 0.1},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    application: FastAPI = create_app(config_path=config_path, config=config)
    await initialize_app_state(application, config, config_path)
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as local_client:
            periodic = await local_client.get("/periodic")
            assert periodic.status_code == 200
            assert periodic.json()[0]["label"] == "fast_periodic"

            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline:
                runs = await local_client.get("/periodic/fast_periodic/runs")
                completed = [run for run in runs.json() if run["status"] == "completed"]
                if len(completed) >= 2:
                    bounded = await local_client.get("/periodic/fast_periodic/runs", params={"limit": 1})
                    assert bounded.status_code == 200
                    assert len(bounded.json()) == 1
                    filtered = await local_client.get(
                        "/periodic/fast_periodic/runs", params={"status": "completed", "limit": 2}
                    )
                    assert [run["status"] for run in filtered.json()] == ["completed", "completed"]
                    invalid = await local_client.get("/periodic/fast_periodic/runs", params={"status": "bogus"})
                    assert invalid.status_code == 422
                    state = await local_client.get("/periodic/fast_periodic")
                    assert state.json()["runtime"]["last_run_status"] is not None
                    detail = await local_client.get(f"/periodic/fast_periodic/runs/{completed[0]['id']}")
                    assert detail.status_code == 200
                    assert detail.json()["output_file"]
                    return
                await asyncio.sleep(0.05)
            raise AssertionError("periodic run did not complete")
    finally:
        await shutdown_app_state(application)


@pytest.mark.asyncio
async def test_reload_periodic_jobs_updates_future_declarations(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "launcher.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "logging": {"dir": "logs"},
                "storage": {"sqlite_path": "state/launcher.db"},
                "periodic_jobs": {
                    "reload_demo": {
                        "label": "reload_demo",
                        "command": [sys.executable, "-c", "print('old')"],
                        "timeout": 300,
                        "schedule": {"type": "daily", "time": "08:00", "timezone": "UTC"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    application: FastAPI = create_app(config_path=config_path, config=config)
    await initialize_app_state(application, config, config_path)
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as local_client:
            before = await local_client.get("/periodic/reload_demo")
            assert before.json()["declared"]["timeout"] == 300

            config_path.write_text(
                yaml.safe_dump(
                    {
                        "logging": {"dir": "logs"},
                        "storage": {"sqlite_path": "state/launcher.db"},
                        "periodic_jobs": {
                            "reload_demo": {
                                "label": "reload_demo",
                                "command": [sys.executable, "-c", "print('new')"],
                                "timeout": 600,
                                "schedule": {"type": "daily", "time": "08:00", "timezone": "UTC"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            reload_response = await local_client.post("/periodic/reload")
            assert reload_response.status_code == 200
            assert reload_response.json()["changed"] == ["reload_demo"]

            after = await local_client.get("/periodic/reload_demo")
            assert after.json()["declared"]["timeout"] == 600
            assert after.json()["declared"]["command"][-1] == "print('new')"
    finally:
        await shutdown_app_state(application)


@pytest.mark.asyncio
async def test_reload_periodic_jobs_preserves_active_runs(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "launcher.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "logging": {"dir": "logs"},
                "storage": {"sqlite_path": "state/launcher.db"},
                "periodic_jobs": {
                    "active_demo": {
                        "label": "active_demo",
                        "command": [sys.executable, "-c", "print('scheduled')"],
                        "timeout": 300,
                        "schedule": {"type": "daily", "time": "08:00", "timezone": "UTC"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    application: FastAPI = create_app(config_path=config_path, config=config)
    await initialize_app_state(application, config, config_path)
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as local_client:
            run_response = await local_client.post(
                "/run",
                json={
                    "command": [sys.executable, "-c", "import time; time.sleep(2)"],
                    "label": "active_demo",
                    "timeout": 300,
                },
            )
            pid = run_response.json()["pid"]
            periodic_manager = application.state.periodic_manager
            active_run = periodic_manager.store.list_periodic_runs("active_demo")
            assert active_run == []

            # Simulate a periodic run already tracked by the manager; reload should
            # not clear it or stop the child process.
            tracked = PeriodicRun(
                label="active_demo",
                command=[sys.executable, "-c", "import time; time.sleep(2)"],
                timeout=300,
                scheduled_for=datetime.now(),
                status=PeriodicRunStatus.RUNNING,
                result_pid=pid,
            )
            periodic_manager._update_run(tracked)

            config_path.write_text(
                yaml.safe_dump(
                    {
                        "logging": {"dir": "logs"},
                        "storage": {"sqlite_path": "state/launcher.db"},
                        "periodic_jobs": {
                            "active_demo": {
                                "label": "active_demo",
                                "command": [sys.executable, "-c", "print('future')"],
                                "timeout": 600,
                                "schedule": {"type": "daily", "time": "08:00", "timezone": "UTC"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            reload_response = await local_client.post("/periodic/reload")
            assert reload_response.status_code == 200

            state = await local_client.get("/periodic/active_demo")
            assert state.json()["declared"]["timeout"] == 600
            assert state.json()["runtime"]["active_pid"] == pid
            process = await local_client.get(f"/processes/{pid}")
            assert process.json()["status"] == "running"
    finally:
        await shutdown_app_state(application)


@pytest.mark.asyncio
async def test_reload_periodic_jobs_keeps_old_config_on_invalid_yaml(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "launcher.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "logging": {"dir": "logs"},
                "storage": {"sqlite_path": "state/launcher.db"},
                "periodic_jobs": {
                    "stable_demo": {
                        "label": "stable_demo",
                        "command": [sys.executable, "-c", "print('stable')"],
                        "timeout": 300,
                        "schedule": {"type": "daily", "time": "08:00", "timezone": "UTC"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    application: FastAPI = create_app(config_path=config_path, config=config)
    await initialize_app_state(application, config, config_path)
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as local_client:
            config_path.write_text("periodic_jobs: [", encoding="utf-8")

            reload_response = await local_client.post("/periodic/reload")
            assert reload_response.status_code == 400

            state = await local_client.get("/periodic/stable_demo")
            assert state.status_code == 200
            assert state.json()["declared"]["timeout"] == 300
    finally:
        await shutdown_app_state(application)


@pytest.mark.asyncio
async def test_scheduled_job_appears_while_pending(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('delayed')"], "label": "delayed_test", "delay_seconds": 5},
    )
    assert response.status_code == 200
    assert response.json()["pid"] == 0

    scheduled = await client.get("/scheduled")
    assert scheduled.status_code == 200
    jobs = scheduled.json()
    assert len(jobs) == 1
    assert jobs[0]["label"] == "delayed_test"
    assert jobs[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_cancel_scheduled_job(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('never')"], "label": "cancel_me", "delay_seconds": 60},
    )

    scheduled = await client.get("/scheduled")
    job_id = scheduled.json()[0]["id"]

    cancel = await client.post(f"/scheduled/{job_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "cancelled"

    verify = await client.get("/scheduled?include_terminated=true")
    assert verify.json()[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_update_scheduled_job_run_at(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('updated')"], "label": "update_me", "delay_seconds": 60},
    )
    scheduled = await client.get("/scheduled")
    job = scheduled.json()[0]
    new_run_at = datetime.now() + timedelta(seconds=0.2)

    update = await client.patch(f"/scheduled/{job['id']}", json={"run_at": new_run_at.isoformat()})
    assert update.status_code == 200
    assert update.json()["status"] == "pending"
    assert update.json()["run_at"].startswith(new_run_at.isoformat(timespec="seconds"))

    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        verify = await client.get("/scheduled?include_terminated=true")
        jobs = [j for j in verify.json() if j["label"] == "update_me"]
        if jobs and jobs[0]["status"] == "completed":
            assert jobs[0]["result_pid"] is not None and jobs[0]["result_pid"] > 0
            return
        await asyncio.sleep(0.05)
    raise AssertionError("updated scheduled job did not complete")


@pytest.mark.asyncio
async def test_update_scheduled_job_rejects_non_pending(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "finished", "delay_seconds": 0.1},
    )
    await asyncio.sleep(1.0)
    scheduled = await client.get("/scheduled?include_terminated=true")
    job = [j for j in scheduled.json() if j["label"] == "finished"][0]

    update = await client.patch(
        f"/scheduled/{job['id']}",
        json={"run_at": (datetime.now() + timedelta(seconds=10)).isoformat()},
    )
    assert update.status_code == 409


@pytest.mark.asyncio
async def test_update_nonexistent_scheduled_job_returns_404(client: httpx.AsyncClient) -> None:
    response = await client.patch(
        "/scheduled/nonexistent_id",
        json={"run_at": (datetime.now() + timedelta(seconds=10)).isoformat()},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_cancel_already_completed_scheduled_job_returns_409(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('fast')"], "label": "fast_delay", "delay_seconds": 0.1},
    )
    await asyncio.sleep(1.0)

    scheduled = await client.get("/scheduled?include_terminated=true")
    jobs = [j for j in scheduled.json() if j["label"] == "fast_delay"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "completed"

    cancel = await client.post(f"/scheduled/{jobs[0]['id']}/cancel")
    assert cancel.status_code == 409


@pytest.mark.asyncio
async def test_cancel_nonexistent_scheduled_job(client: httpx.AsyncClient) -> None:
    response = await client.post("/scheduled/nonexistent_id/cancel")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_scheduled_job_completes_after_delay(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "completes", "delay_seconds": 0.2},
    )
    await asyncio.sleep(1.0)

    scheduled = await client.get("/scheduled?include_terminated=true")
    jobs = [j for j in scheduled.json() if j["label"] == "completes"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "completed"
    assert jobs[0]["result_pid"] is not None and jobs[0]["result_pid"] > 0


@pytest.mark.asyncio
async def test_scheduled_job_fails_when_process_exits_nonzero(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "import sys; sys.exit(7)"], "label": "fails", "delay_seconds": 0.1},
    )
    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        scheduled = await client.get("/scheduled?include_terminated=true")
        jobs = [j for j in scheduled.json() if j["label"] == "fails"]
        if jobs and jobs[0]["status"] == "failed":
            assert "exit_code=7" in jobs[0]["last_error"]
            return
        await asyncio.sleep(0.05)
    raise AssertionError("scheduled job did not fail after process exit")


@pytest.mark.asyncio
async def test_list_scheduled_defaults_to_non_terminal(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "completed_hidden", "delay_seconds": 0.1},
    )
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "pending_visible", "delay_seconds": 60},
    )
    await asyncio.sleep(1.0)

    scheduled = await client.get("/scheduled")
    assert scheduled.status_code == 200
    labels = [job["label"] for job in scheduled.json()]
    assert "pending_visible" in labels
    assert "completed_hidden" not in labels


@pytest.mark.asyncio
async def test_list_scheduled_include_terminated(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "completed_visible", "delay_seconds": 0.1},
    )
    await asyncio.sleep(1.0)

    scheduled = await client.get("/scheduled?include_terminated=true")
    jobs = [job for job in scheduled.json() if job["label"] == "completed_visible"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_list_scheduled_filter_by_status(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "completed_job", "delay_seconds": 0.1},
    )
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "pending_job", "delay_seconds": 60},
    )
    await asyncio.sleep(1.0)

    completed = await client.get("/scheduled?status=completed")
    assert [job["label"] for job in completed.json()] == ["completed_job"]
    assert all(job["status"] == "completed" for job in completed.json())

    pending = await client.get("/scheduled?status=pending")
    assert [job["label"] for job in pending.json()] == ["pending_job"]
    assert all(job["status"] == "pending" for job in pending.json())


@pytest.mark.asyncio
async def test_list_scheduled_comma_separated_status(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "mixed_completed", "delay_seconds": 0.1},
    )
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "mixed_pending", "delay_seconds": 60},
    )
    await asyncio.sleep(1.0)

    both = await client.get("/scheduled?status=pending,completed")
    labels = sorted(job["label"] for job in both.json())
    assert labels == ["mixed_completed", "mixed_pending"]


@pytest.mark.asyncio
async def test_list_scheduled_status_overrides_include_terminated(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "precedence_done", "delay_seconds": 0.1},
    )
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "precedence_wait", "delay_seconds": 60},
    )
    await asyncio.sleep(1.0)

    result = await client.get("/scheduled?status=pending&include_terminated=true")
    labels = [job["label"] for job in result.json()]
    assert labels == ["precedence_wait"]


@pytest.mark.asyncio
async def test_list_scheduled_filter_by_label(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "foo_job", "delay_seconds": 60},
    )
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "bar_job", "delay_seconds": 60},
    )

    scheduled = await client.get("/scheduled?label=foo")
    assert [job["label"] for job in scheduled.json()] == ["foo_job"]


@pytest.mark.asyncio
async def test_list_scheduled_invalid_status_returns_422(client: httpx.AsyncClient) -> None:
    response = await client.get("/scheduled?status=bogus")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_list_scheduled_status_all_alias(client: httpx.AsyncClient) -> None:
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('done')"], "label": "all_status", "delay_seconds": 0.1},
    )
    await asyncio.sleep(1.0)

    scheduled = await client.get("/scheduled?status=all")
    jobs = [job for job in scheduled.json() if job["label"] == "all_status"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_list_scheduled_limit(client: httpx.AsyncClient) -> None:
    for label in ("first", "second", "third"):
        await client.post(
            "/run",
            json={"command": [sys.executable, "-c", "print('later')"], "label": label, "delay_seconds": 60},
        )

    scheduled = await client.get("/scheduled?limit=2")
    assert len(scheduled.json()) == 2


def _fixed_future_run_at(offset_seconds: int = 60) -> str:
    return (datetime.now() + timedelta(seconds=offset_seconds)).replace(microsecond=0).isoformat()


@pytest.mark.asyncio
async def test_scheduled_run_response_includes_job_id(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('later')"], "label": "job_id_echo", "delay_seconds": 60},
    )
    assert response.status_code == 200
    job_id = response.json()["scheduled_job_id"]
    assert job_id

    scheduled = await client.get("/scheduled")
    assert [job["id"] for job in scheduled.json()] == [job_id]


@pytest.mark.asyncio
async def test_schedule_conflict_same_run_at_returns_409(client: httpx.AsyncClient) -> None:
    run_at = _fixed_future_run_at()
    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('first')"], "label": "conflict_first", "run_at": run_at},
    )
    assert first.status_code == 200

    second = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('second')"], "label": "conflict_second", "run_at": run_at},
    )
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail["error"] == "schedule_conflict"
    assert "conflict_first" in detail["message"]
    assert first.json()["scheduled_job_id"] in detail["message"]
    assert [job["id"] for job in detail["conflicts"]] == [first.json()["scheduled_job_id"]]

    scheduled = await client.get("/scheduled")
    assert [job["label"] for job in scheduled.json()] == ["conflict_first"]


@pytest.mark.asyncio
async def test_schedule_conflict_confirmed_creates_second_job(client: httpx.AsyncClient) -> None:
    run_at = _fixed_future_run_at()
    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('first')"], "label": "confirm_first", "run_at": run_at},
    )
    second = await client.post(
        "/run",
        json={
            "command": [sys.executable, "-c", "print('second')"],
            "label": "confirm_second",
            "run_at": run_at,
            "confirm_conflict": True,
        },
    )
    assert second.status_code == 200
    assert second.json()["scheduled_job_id"] != first.json()["scheduled_job_id"]

    scheduled = await client.get("/scheduled")
    assert sorted(job["label"] for job in scheduled.json()) == ["confirm_first", "confirm_second"]


@pytest.mark.asyncio
async def test_schedule_conflict_not_triggered_for_different_run_at(client: httpx.AsyncClient) -> None:
    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('a')"], "label": "time_a", "run_at": _fixed_future_run_at(60)},
    )
    second = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('b')"], "label": "time_b", "run_at": _fixed_future_run_at(90)},
    )
    assert first.status_code == 200
    assert second.status_code == 200


@pytest.mark.asyncio
async def test_schedule_conflict_ignores_terminal_jobs(client: httpx.AsyncClient) -> None:
    run_at = (datetime.now() + timedelta(seconds=0.1)).replace(microsecond=0)
    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('quick')"], "label": "terminal_first", "run_at": run_at.isoformat()},
    )
    assert first.status_code == 200
    job_id = first.json()["scheduled_job_id"]
    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        scheduled = await client.get("/scheduled?include_terminated=true")
        job = [item for item in scheduled.json() if item["id"] == job_id][0]
        if job["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("terminal_first did not complete")

    second = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('again')"], "label": "terminal_second", "run_at": run_at.isoformat()},
    )
    assert second.status_code == 200


@pytest.mark.asyncio
async def test_update_scheduled_run_at_conflict_returns_409(client: httpx.AsyncClient) -> None:
    target_run_at = _fixed_future_run_at(90)
    await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('target')"], "label": "patch_target", "run_at": target_run_at},
    )
    mover = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('mover')"], "label": "patch_mover", "delay_seconds": 60},
    )
    mover_id = mover.json()["scheduled_job_id"]

    update = await client.patch(f"/scheduled/{mover_id}", json={"run_at": target_run_at})
    assert update.status_code == 409
    detail = update.json()["detail"]
    assert detail["error"] == "schedule_conflict"

    confirmed = await client.patch(
        f"/scheduled/{mover_id}",
        json={"run_at": target_run_at, "confirm_conflict": True},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["run_at"].startswith(target_run_at)


@pytest.mark.asyncio
async def test_update_scheduled_same_run_at_is_not_conflict(client: httpx.AsyncClient) -> None:
    run_at = _fixed_future_run_at()
    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('keep')"], "label": "same_time_keep", "run_at": run_at},
    )
    update = await client.patch(
        f"/scheduled/{first.json()['scheduled_job_id']}",
        json={"run_at": run_at},
    )
    assert update.status_code == 200


@pytest.mark.asyncio
async def test_schedule_conflict_matches_running_job(client: httpx.AsyncClient) -> None:
    run_at = (datetime.now() + timedelta(seconds=0.1)).replace(microsecond=0)
    first = await client.post(
        "/run",
        json={
            "command": [sys.executable, "-c", "import time; time.sleep(5)"],
            "label": "running_first",
            "run_at": run_at.isoformat(),
        },
    )
    assert first.status_code == 200
    job_id = first.json()["scheduled_job_id"]

    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        running = await client.get("/scheduled?status=running")
        if any(job["id"] == job_id for job in running.json()):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("running_first did not enter running status")

    second = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('second')"], "label": "running_second", "run_at": run_at.isoformat()},
    )
    assert second.status_code == 409
    assert [job["id"] for job in second.json()["detail"]["conflicts"]] == [job_id]


@pytest.mark.asyncio
async def test_schedule_conflict_normalizes_timezones(client: httpx.AsyncClient) -> None:
    aware = (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(microsecond=0)
    naive_local_equivalent = aware.astimezone().replace(tzinfo=None)

    first = await client.post(
        "/run",
        json={"command": [sys.executable, "-c", "print('aware')"], "label": "tz_aware_first", "run_at": aware.isoformat()},
    )
    assert first.status_code == 200

    second = await client.post(
        "/run",
        json={
            "command": [sys.executable, "-c", "print('naive')"],
            "label": "tz_naive_second",
            "run_at": naive_local_equivalent.isoformat(),
        },
    )
    assert second.status_code == 409
    assert [job["id"] for job in second.json()["detail"]["conflicts"]] == [first.json()["scheduled_job_id"]]
