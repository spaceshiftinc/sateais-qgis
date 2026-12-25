"""Unit tests for workers.poll_job_task (requires PyQGIS for QgsTask base)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pyqgis_available = True
try:
    from qgis.core import QgsTask  # noqa: F401
except ImportError:
    pyqgis_available = False

pytestmark = pytest.mark.skipif(
    not pyqgis_available, reason="QGIS (QgsTask) not available in this environment"
)

if pyqgis_available:
    from sateais_qgis.core.api import errors
    from sateais_qgis.core.api.errors import AuthenticationError, NotFoundError
    from sateais_qgis.core.api.types import Job, JobStatus
    from sateais_qgis.core.client_factory import AuthNotConfiguredError
    from sateais_qgis.workers import poll_job_task
    from sateais_qgis.workers.poll_job_task import PollJobsTask


class FakeJobs:
    """Returns successive Job snapshots per job id from a script."""

    def __init__(self, script: dict[str, list[Job]]) -> None:
        # script: job_id -> [Job, Job, ...] consumed left to right
        self._script = {k: list(v) for k, v in script.items()}
        self.exceptions: dict[str, Exception] = {}

    def status(self, job_id: str) -> Job:
        if job_id in self.exceptions:
            raise self.exceptions[job_id]
        queue = self._script.get(job_id) or []
        if not queue:
            return Job(job_id=job_id, status=JobStatus.PENDING)
        return queue.pop(0) if len(queue) > 1 else queue[0]


class FakeClient:
    def __init__(self, jobs: FakeJobs) -> None:
        self.jobs = jobs
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def clock(monkeypatch):
    """A clock that only the task's own sleeps move; ``on_sleep`` runs on each one."""
    clock = SimpleNamespace(now=0.0, on_sleep=lambda: None)

    def sleep(seconds):
        clock.now += max(seconds, 0.001)
        clock.on_sleep()

    monkeypatch.setattr(
        poll_job_task, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )
    return clock


@pytest.fixture
def silence_sleep(clock):
    """No real waiting. The clock moves too: the task waits until a time, not a number of sleeps."""


def _install_build_client(monkeypatch, value):
    def fake():
        if isinstance(value, Exception):
            raise value
        return value

    import sateais_qgis.core.client_factory as cf

    monkeypatch.setattr(cf, "build_client", fake)


class TestPollJobsTask:
    def test_emits_status_changed_and_completed(self, monkeypatch, silence_sleep):
        jobs = FakeJobs(
            {
                "a": [
                    Job(job_id="a", status=JobStatus.PENDING),
                    Job(job_id="a", status=JobStatus.PROCESSING),
                    Job(job_id="a", status=JobStatus.COMPLETED),
                ]
            }
        )
        _install_build_client(monkeypatch, FakeClient(jobs))

        task = PollJobsTask(["a"])
        seen_status: list[tuple[str, str]] = []
        completed: list[str] = []
        task.status_changed.connect(lambda jid, s: seen_status.append((jid, s)))
        task.job_completed.connect(lambda jid: completed.append(jid))

        assert task.run() is True
        assert seen_status == [
            ("a", "pending"),
            ("a", "processing"),
            ("a", "completed"),
        ]
        assert completed == ["a"]

    def test_emits_job_failed_with_error_details(self, monkeypatch, silence_sleep):
        jobs = FakeJobs(
            {
                "x": [
                    Job(
                        job_id="x",
                        status=JobStatus.FAILED,
                        error_code="VALIDATION_ERROR",
                        error_message="bad",
                    )
                ]
            }
        )
        _install_build_client(monkeypatch, FakeClient(jobs))

        task = PollJobsTask(["x"])
        failures: list[tuple[str, str, str]] = []
        task.job_failed.connect(lambda jid, code, msg: failures.append((jid, code, msg)))

        assert task.run() is True
        assert failures == [("x", "VALIDATION_ERROR", "bad")]

    def test_returns_false_when_auth_missing(self, monkeypatch, silence_sleep):
        _install_build_client(monkeypatch, AuthNotConfiguredError("no key"))

        task = PollJobsTask(["a"])
        assert task.run() is False

    def test_transient_api_error_does_not_drop_job(self, monkeypatch, clock):
        jobs = FakeJobs(
            {
                "a": [Job(job_id="a", status=JobStatus.COMPLETED)],
            }
        )
        jobs.exceptions["a"] = AuthenticationError(401, "UNAUTHORIZED", "boom")
        client = FakeClient(jobs)
        _install_build_client(monkeypatch, client)

        task = PollJobsTask(["a"])
        completed: list[str] = []
        task.job_completed.connect(lambda jid: completed.append(jid))

        # The exception triggers the continue branch; clear it so the next
        # loop iteration would see the completed job.
        clock.on_sleep = jobs.exceptions.clear

        assert task.run() is True
        assert completed == ["a"]

    def test_add_job_extends_pending(self, monkeypatch, silence_sleep):
        jobs = FakeJobs(
            {
                "a": [Job(job_id="a", status=JobStatus.COMPLETED)],
                "b": [Job(job_id="b", status=JobStatus.COMPLETED)],
            }
        )
        _install_build_client(monkeypatch, FakeClient(jobs))

        task = PollJobsTask(["a"])
        task.add_job("b")
        completed: list[str] = []
        task.job_completed.connect(lambda jid: completed.append(jid))

        assert task.run() is True
        assert sorted(completed) == ["a", "b"]

    def test_has_pending(self, monkeypatch):
        task = PollJobsTask(["a"])
        assert task.has_pending() is True
        task._pending.clear()
        assert task.has_pending() is False

    def test_auth_missing_emits_signal(self, monkeypatch, silence_sleep):
        _install_build_client(monkeypatch, AuthNotConfiguredError("no key"))

        task = PollJobsTask(["a"])
        fired: list[bool] = []
        task.auth_missing.connect(lambda: fired.append(True))

        assert task.run() is False
        assert fired == [True]

    def test_consecutive_errors_abandon_job(self, monkeypatch, silence_sleep):
        jobs = FakeJobs({})
        jobs.exceptions["a"] = AuthenticationError(401, "UNAUTHORIZED", "boom")
        _install_build_client(monkeypatch, FakeClient(jobs))

        task = PollJobsTask(["a"])
        abandoned: list[tuple[str, str]] = []
        task.job_poll_abandoned.connect(lambda jid, reason: abandoned.append((jid, reason)))

        # Every poll raises, so after MAX_CONSECUTIVE_POLL_ERRORS rounds the
        # job is dropped and the (now empty) task exits instead of looping.
        assert task.run() is True
        assert abandoned == [("a", poll_job_task.ABANDON_ERRORS)]
        assert task.has_pending() is False

    def test_successful_poll_resets_error_budget(self, monkeypatch, silence_sleep):
        class FlakyJobs:
            """Fail the first N status calls, then report the job completed."""

            def __init__(self, failures: int) -> None:
                self._remaining = failures

            def status(self, job_id: str) -> Job:
                if self._remaining > 0:
                    self._remaining -= 1
                    raise AuthenticationError(401, "UNAUTHORIZED", "boom")
                return Job(job_id=job_id, status=JobStatus.COMPLETED)

        flaky = FakeClient(FakeJobs({}))
        flaky.jobs = FlakyJobs(poll_job_task.MAX_CONSECUTIVE_POLL_ERRORS - 1)
        _install_build_client(monkeypatch, flaky)

        task = PollJobsTask(["a"])
        completed: list[str] = []
        abandoned: list[str] = []
        task.job_completed.connect(lambda jid: completed.append(jid))
        task.job_poll_abandoned.connect(lambda jid, _reason: abandoned.append(jid))

        assert task.run() is True
        assert completed == ["a"]
        assert abandoned == []

    def test_expired_job_is_abandoned(self, monkeypatch, silence_sleep):
        jobs = FakeJobs({"a": [Job(job_id="a", status=JobStatus.PENDING)]})
        _install_build_client(monkeypatch, FakeClient(jobs))
        # Force the 24h budget to be exceeded immediately.
        monkeypatch.setattr(poll_job_task, "MAX_TRACKING_SECONDS", -1)

        task = PollJobsTask(["a"])
        abandoned: list[tuple[str, str]] = []
        task.job_poll_abandoned.connect(lambda jid, reason: abandoned.append((jid, reason)))

        assert task.run() is True
        assert abandoned == [("a", poll_job_task.ABANDON_EXPIRED)]
        assert task.has_pending() is False

    def test_missing_job_is_abandoned_on_the_first_poll(self, monkeypatch, silence_sleep):
        """A job that no longer exists is not a transient blip.

        Results are deleted after the retention period, so ``status`` answers
        404/410 forever. Spending the five-error budget on it — and then telling
        the user to press Refresh — asks them to repeat something that cannot
        succeed. Stop on the first answer, and say the job is gone.
        """

        class CountingJobs:
            def __init__(self) -> None:
                self.calls = 0

            def status(self, job_id: str) -> Job:
                self.calls += 1
                raise NotFoundError(410, "GONE", "result deleted")

        jobs = CountingJobs()
        client = FakeClient(FakeJobs({}))
        client.jobs = jobs
        _install_build_client(monkeypatch, client)

        task = PollJobsTask(["a"])
        abandoned: list[tuple[str, str]] = []
        task.job_poll_abandoned.connect(lambda jid, reason: abandoned.append((jid, reason)))

        assert task.run() is True
        assert abandoned == [("a", poll_job_task.ABANDON_GONE)]
        assert jobs.calls == 1, "a permanent answer must not be retried"
        assert task.has_pending() is False

    def test_one_missing_job_does_not_stop_the_others(self, monkeypatch, silence_sleep):
        """Dropping the gone job must leave the rest of the set polling."""
        jobs = FakeJobs({"b": [Job(job_id="b", status=JobStatus.COMPLETED)]})
        jobs.exceptions["a"] = NotFoundError(404, "NOT_FOUND", "no such job")
        _install_build_client(monkeypatch, FakeClient(jobs))

        task = PollJobsTask(["a", "b"])
        abandoned: list[tuple[str, str]] = []
        completed: list[str] = []
        task.job_poll_abandoned.connect(lambda jid, reason: abandoned.append((jid, reason)))
        task.job_completed.connect(lambda jid: completed.append(jid))

        assert task.run() is True
        assert abandoned == [("a", poll_job_task.ABANDON_GONE)]
        assert completed == ["b"]


class ScriptedJobs:
    """One list of answers for every status call; an exception is raised."""

    def __init__(self, answers) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[float, str]] = []
        self.now = lambda: 0.0

    def status(self, job_id: str) -> Job:
        self.calls.append((round(self.now()), job_id))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Job(job_id=job_id, status=answer)


class TestMaintenance:
    """A planned stop (503 MAINTENANCE) is waited out, never counted against the job."""

    @pytest.fixture
    def start(self, monkeypatch, clock):
        """Build a task over scripted answers, recording what it reports."""

        def build(answers, job_ids=("a",)):
            jobs = ScriptedJobs(answers)
            jobs.now = lambda: clock.now
            client = FakeClient(jobs)
            _install_build_client(monkeypatch, client)
            task = PollJobsTask(list(job_ids))
            seen = SimpleNamespace(
                jobs=jobs, completed=[], abandoned=[], maintenance=[], abandoned_at=[]
            )
            task.job_completed.connect(seen.completed.append)
            task.job_poll_abandoned.connect(lambda jid, why: seen.abandoned.append((jid, why)))
            task.job_poll_abandoned.connect(
                lambda jid, _why: seen.abandoned_at.append((round(clock.now), jid))
            )
            task.maintenance.connect(seen.maintenance.append)
            return task, seen

        return build

    @staticmethod
    def _maintenance(retry_after=None):
        return errors.MaintenanceError(503, "MAINTENANCE", "x", retry_after)

    # At most an hour, so an API that is back early is noticed
    @pytest.mark.parametrize(
        ("retry_after", "next_check"),
        [(300, 300), (10, 30), (0, 30), (None, 30), (3600, 3600), (3601, 3600), (86400, 3600)],
    )
    def test_the_next_check_is_the_later_of_retry_after_and_the_interval(
        self, start, retry_after, next_check
    ):
        task, seen = start([self._maintenance(retry_after), JobStatus.COMPLETED])
        assert task.run() is True
        assert seen.jobs.calls == [(0, "a"), (next_check, "a")]
        assert seen.completed == ["a"]

    def test_does_not_use_up_the_error_budget(self, start):
        rounds = poll_job_task.MAX_CONSECUTIVE_POLL_ERRORS * 4
        task, seen = start([self._maintenance()] * rounds + [JobStatus.COMPLETED])
        assert task.run() is True
        assert seen.abandoned == []
        assert seen.completed == ["a"]

    def test_other_server_errors_still_use_it_up(self, start):
        down = [
            errors.ServerError(503, None, "down")
            for _ in range(poll_job_task.MAX_CONSECUTIVE_POLL_ERRORS)
        ]
        task, seen = start([*down[:-1], self._maintenance(), down[-1]])
        assert task.run() is True
        assert seen.abandoned == [("a", poll_job_task.ABANDON_ERRORS)]

    def test_is_reported_once_per_stop(self, start):
        task, seen = start(
            [
                self._maintenance(300),
                self._maintenance(300),
                JobStatus.PROCESSING,
                self._maintenance(None),
                JobStatus.COMPLETED,
            ]
        )
        assert task.run() is True
        assert seen.maintenance == [300, None]

    @pytest.mark.parametrize(
        ("rounds", "reported"),
        [
            pytest.param(
                [("stop", "ok"), ("ok", "stop"), ("stop", "ok")], [300], id="some jobs run into it"
            ),
            pytest.param(
                [("stop", "ok"), ("ok", "ok"), ("stop", "ok")], [300, 300], id="over, then the next"
            ),
            pytest.param(
                [("stop", "ok"), ("error", "ok"), ("stop", "ok")], [300], id="another error between"
            ),
        ],
    )
    def test_the_stop_ends_only_when_a_whole_round_was_answered(self, start, rounds, reported):
        def answer(kind):
            if kind == "ok":
                return JobStatus.PROCESSING
            return self._maintenance(300) if kind == "stop" else errors.ServerError(502, None, "x")

        answers = [answer(kind) for one_round in rounds for kind in one_round]
        task, seen = start([*answers, JobStatus.COMPLETED, JobStatus.COMPLETED], ("a", "b"))
        assert task.run() is True
        assert seen.maintenance == reported

    def test_cancel_takes_effect_during_the_long_wait(self, start, clock):
        task, seen = start([self._maintenance(3600)])
        clock.on_sleep = lambda: clock.now >= 40 and task.cancel()
        assert task.run() is True
        assert clock.now < 42
        assert task.has_pending() is True

    def test_a_job_added_during_the_long_wait_is_not_held_back(self, start, clock):
        # A submission that went through means the API is back, whatever it said earlier
        task, seen = start([self._maintenance(3600), JobStatus.COMPLETED, JobStatus.COMPLETED])

        def add_once():
            if clock.now >= 100:
                clock.on_sleep = lambda: None
                task.add_job("b")

        clock.on_sleep = add_once
        assert task.run() is True
        assert sorted(seen.completed) == ["a", "b"]
        assert clock.now < 135

    def test_an_absurd_retry_after_still_ends_at_the_tracking_limit(self, start, clock):
        task, seen = start([self._maintenance(999_999_999)] * 25)
        assert task.run() is True
        assert seen.abandoned == [("a", poll_job_task.ABANDON_EXPIRED)]
        assert round(clock.now) == poll_job_task.MAX_TRACKING_SECONDS

    def test_the_limit_counts_from_when_each_job_was_first_tracked(self, start, clock):
        # "b" joins half an hour before "a" has been followed for a day; "a" must not
        # be followed into the day that "b" gets
        day, half_hour = poll_job_task.MAX_TRACKING_SECONDS, 1800
        task, seen = start([self._maintenance(86400)] * 60)

        def add_once():
            if clock.now >= day - half_hour:
                clock.on_sleep = lambda: None
                task.add_job("b")

        clock.on_sleep = add_once
        assert task.run() is True
        assert seen.abandoned_at == [(day, "a"), (2 * day - half_hour, "b")]
        # Each was asked once more before it was given up
        asked = {job_id: at for at, job_id in seen.jobs.calls}
        assert asked == {"a": day, "b": 2 * day - half_hour}

    def test_a_job_that_finished_by_the_limit_is_not_given_up(self, start, clock):
        task, seen = start([self._maintenance(86400)] * 24 + [JobStatus.COMPLETED])
        assert task.run() is True
        assert seen.completed == ["a"]
        assert seen.abandoned == []
        assert round(clock.now) == poll_job_task.MAX_TRACKING_SECONDS

    def test_cancelling_in_the_last_round_gives_nothing_up(self, start, monkeypatch):
        monkeypatch.setattr(poll_job_task, "MAX_TRACKING_SECONDS", 0)
        task, seen = start([JobStatus.PROCESSING], ("a", "b"))
        task.status_changed.connect(lambda *_: task.cancel())
        assert task.run() is True
        assert seen.abandoned == []
        assert task.has_pending() is True
