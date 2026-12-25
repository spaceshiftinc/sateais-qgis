"""Unit tests for core.api.client (FakeApiClient is injected, no HTTP calls)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sateais_qgis.core.api import errors
from sateais_qgis.core.api.client import Client
from sateais_qgis.core.api.errors import (
    InvalidAnalysisRequestError,
    JobFailedError,
    JobTimeoutError,
)
from sateais_qgis.core.api.types import AnalysisRequest, Job, JobStatus


class FakeApiClient:
    """In-memory ApiClient used by these tests."""

    def __init__(self) -> None:
        self.submitted: list[AnalysisRequest] = []
        # Pre-queued jobs returned by get_job, so tests can drive status sequences.
        # An exception in the queue is raised instead.
        self.status_queue: list[Job | Exception] = []
        self.result_payload: dict[str, Any] = {"type": "FeatureCollection", "features": []}
        self.closed = False

    def submit_analysis(self, request: AnalysisRequest) -> Job:
        self.submitted.append(request)
        return Job(job_id="job-fake", status=JobStatus.PENDING)

    def get_job(self, job_id: str) -> Job:
        if not self.status_queue:
            return Job(job_id=job_id, status=JobStatus.COMPLETED)
        answer = self.status_queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_job_result(self, job_id: str) -> dict[str, Any]:
        return self.result_payload

    def get_me(self) -> dict[str, Any]:
        return {
            "user_id": "fake-uuid",
            "email": "fake@example.com",
            "plan": "pro",
            "credits": {"balance": 1234.5},
        }

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def client():
    fake = FakeApiClient()
    c = Client(api_key="sk_test", api=fake)
    return c, fake


class TestClientInit:
    def test_uses_injected_api(self):
        fake = FakeApiClient()
        c = Client(api_key="sk_x", api=fake)
        # Injected ApiClients are owned by the caller; close() must not release them.
        c.close()
        assert fake.closed is False

    def test_owns_default_api(self):
        c = Client(api_key="sk_x")
        assert c._owns_api is True
        c.close()

    def test_context_manager(self):
        fake = FakeApiClient()
        with Client(api_key="sk_x", api=fake) as c:
            assert c.api_key == "sk_x"
        assert fake.closed is False


class TestAnalyzeShip:
    def test_with_scene_id_ok(self, client):
        c, fake = client
        c.analyze.ship(scene_id="S1A_x")
        assert len(fake.submitted) == 1
        req = fake.submitted[0]
        assert req.scene_id == "S1A_x"
        assert req.polygon is None

    def test_with_polygon_date_ok(self, client):
        c, fake = client
        c.analyze.ship(polygon="POLYGON((0 0,1 0,1 1,0 1,0 0))", date="2024-01-01")
        req = fake.submitted[0]
        assert req.polygon is not None
        assert req.date == "2024-01-01"

    def test_both_specified_rejected(self, client):
        c, _ = client
        with pytest.raises(InvalidAnalysisRequestError):
            c.analyze.ship(
                scene_id="S1A_x", polygon="POLYGON((0 0,1 0,1 1,0 1,0 0))", date="2024-01-01"
            )

    def test_neither_rejected(self, client):
        c, _ = client
        with pytest.raises(InvalidAnalysisRequestError):
            c.analyze.ship()


class TestAnalyzeNewBuilding:
    def test_full_params_ok(self, client):
        c, fake = client
        c.analyze.newbuilding(
            polygon="POLYGON((0 0,1 0,1 1,0 1,0 0))",
            date_start="2024-01-01",
            date_end="2024-12-01",
        )
        req = fake.submitted[0]
        assert req.date_start == "2024-01-01"
        assert req.date_end == "2024-12-01"

    def test_missing_date_rejected(self, client):
        c, _ = client
        with pytest.raises(InvalidAnalysisRequestError):
            c.analyze.newbuilding(  # type: ignore[call-arg]
                polygon="POLYGON((0 0,1 0,1 1,0 1,0 0))", date_start="2024-01-01", date_end=""
            )


class TestJobsStatus:
    def test_status_returns_job(self, client):
        c, fake = client
        fake.status_queue.append(Job(job_id="x", status=JobStatus.PROCESSING))
        job = c.jobs.status("x")
        assert job.status == JobStatus.PROCESSING

    def test_result_returns_geojson(self, client):
        c, _ = client
        result = c.jobs.result("x")
        assert result["type"] == "FeatureCollection"


class TestJobsWait:
    def test_completes_immediately(self, client):
        c, fake = client
        fake.status_queue.append(Job(job_id="x", status=JobStatus.COMPLETED))
        result = c.jobs.wait("x", poll_interval=0.001)
        assert result["type"] == "FeatureCollection"

    def test_polls_until_completed(self, monkeypatch, client):
        c, fake = client
        fake.status_queue.extend(
            [
                Job(job_id="x", status=JobStatus.PENDING),
                Job(job_id="x", status=JobStatus.PROCESSING),
                Job(job_id="x", status=JobStatus.COMPLETED),
            ]
        )
        import sateais_qgis.core.api.client as client_mod

        monkeypatch.setattr(client_mod.time, "sleep", lambda _: None)

        poll_log = []
        c.jobs.wait("x", poll_interval=0.001, on_poll=lambda j: poll_log.append(j.status))

        assert poll_log == [JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.COMPLETED]

    def test_raises_job_failed(self, monkeypatch, client):
        c, fake = client
        fake.status_queue.append(
            Job(
                job_id="x",
                status=JobStatus.FAILED,
                error_code="VALIDATION_ERROR",
                error_message="bad",
            )
        )

        import sateais_qgis.core.api.client as client_mod

        monkeypatch.setattr(client_mod.time, "sleep", lambda _: None)

        with pytest.raises(JobFailedError) as exc:
            c.jobs.wait("x", poll_interval=0.001)
        assert exc.value.job.error_code == "VALIDATION_ERROR"

    def test_raises_timeout(self, monkeypatch, client):
        c, fake = client
        for _ in range(100):
            fake.status_queue.append(Job(job_id="x", status=JobStatus.PROCESSING))

        import sateais_qgis.core.api.client as client_mod

        # Patch monotonic so the timeout triggers immediately.
        t = iter([0.0, 100.0, 200.0])
        monkeypatch.setattr(client_mod.time, "monotonic", lambda: next(t))
        monkeypatch.setattr(client_mod.time, "sleep", lambda _: None)

        with pytest.raises(JobTimeoutError):
            c.jobs.wait("x", poll_interval=0.001, timeout=50.0)


class TestJobsWaitPace:
    """How long ``wait`` pauses, measured on a clock that only its own sleeps move."""

    @pytest.fixture
    def sleeps(self, monkeypatch):
        import sateais_qgis.core.api.client as client_mod

        slept: list[float] = []
        fake_time = SimpleNamespace(monotonic=lambda: sum(slept), sleep=slept.append)
        monkeypatch.setattr(client_mod, "time", fake_time)
        return slept

    @staticmethod
    def _maintenance(retry_after):
        return errors.MaintenanceError(503, "MAINTENANCE", "x", retry_after)

    def test_checks_every_30_seconds_by_default(self, client, sleeps):
        c, fake = client
        fake.status_queue.append(Job(job_id="x", status=JobStatus.PENDING))
        c.jobs.wait("x")
        assert sleeps == [30.0]

    def test_a_given_interval_wins(self, client, sleeps):
        c, fake = client
        fake.status_queue.append(Job(job_id="x", status=JobStatus.PENDING))
        c.jobs.wait("x", poll_interval=5)
        assert sleeps == [5]

    @pytest.mark.parametrize(
        ("retry_after", "expected"),
        # At most an hour, so an API that is back early is noticed
        [
            (300, 300),
            (10, 30.0),
            (0, 30.0),
            (None, 30.0),
            (3600, 3600),
            (3601, 3600),
            (86400, 3600),
        ],
    )
    def test_maintenance_waits_the_longer_of_the_two(self, client, sleeps, retry_after, expected):
        c, fake = client
        fake.status_queue.append(self._maintenance(retry_after))
        assert c.jobs.wait("x")["type"] == "FeatureCollection"
        assert sleeps == [expected]

    def test_maintenance_never_fails_the_wait(self, client, sleeps):
        c, fake = client
        fake.status_queue.extend([self._maintenance(300)] * 20)
        assert c.jobs.wait("x")["type"] == "FeatureCollection"
        assert len(sleeps) == 20

    def test_maintenance_while_fetching_the_result_is_waited_out(self, client, sleeps, monkeypatch):
        c, fake = client
        answers = [self._maintenance(60), {"type": "FeatureCollection"}]

        def result(job_id):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(fake, "get_job_result", result)
        polled = []
        got = c.jobs.wait("x", on_poll=lambda job: polled.append(job.status))
        assert got == {"type": "FeatureCollection"}
        assert sleeps == [60]
        assert polled == [JobStatus.COMPLETED]  # the end of the job is reported once

    def test_an_error_raised_by_the_callback_is_not_swallowed(self, client, sleeps):
        c, _ = client
        refusals = [self._maintenance(60)]

        def submit_another(job):
            if refusals:
                raise refusals.pop()

        with pytest.raises(errors.MaintenanceError):
            c.jobs.wait("x", on_poll=submit_another)
        assert sleeps == []

    @pytest.mark.parametrize("retry_after", [None, 0])
    def test_maintenance_is_never_hammered(self, client, sleeps, retry_after):
        c, fake = client
        fake.status_queue.append(self._maintenance(retry_after))
        c.jobs.wait("x", poll_interval=0)
        assert sleeps == [1.0]

    def test_the_timeout_still_holds_during_maintenance(self, client, sleeps):
        c, fake = client
        fake.status_queue.extend([self._maintenance(3600)] * 5)
        with pytest.raises(JobTimeoutError, match="the API is under maintenance"):
            c.jobs.wait("x", timeout=100)
        assert sleeps == [100]

    def test_no_pause_is_longer_than_what_is_left_of_the_timeout(self, client, sleeps):
        c, fake = client
        fake.status_queue.extend([Job(job_id="x", status=JobStatus.PENDING)] * 5)
        with pytest.raises(JobTimeoutError):
            c.jobs.wait("x", timeout=40)
        assert sleeps == [30, 10]

    def test_the_job_is_asked_once_more_when_the_timeout_is_up(self, client, sleeps):
        c, fake = client
        fake.status_queue.append(Job(job_id="x", status=JobStatus.PENDING))
        assert c.jobs.wait("x", timeout=2)["type"] == "FeatureCollection"
        assert sleeps == [2]

    def test_any_other_server_error_still_stops_the_wait(self, client, sleeps):
        c, fake = client
        fake.status_queue.append(errors.ServerError(503, None, "down"))
        with pytest.raises(errors.ServerError):
            c.jobs.wait("x")
        assert sleeps == []


class TestClientMe:
    def test_me_returns_payload(self, client):
        c, _ = client
        me = c.me()
        assert me["user_id"] == "fake-uuid"
        assert me["email"] == "fake@example.com"
        assert me["plan"] == "pro"
        assert me["credits"]["balance"] == 1234.5
