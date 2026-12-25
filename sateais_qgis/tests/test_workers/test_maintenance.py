"""A planned stop (503 MAINTENANCE) from the API client to what each screen shows."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pyqgis_available = True
try:
    from qgis.core import QgsApplication  # noqa: F401
except ImportError:
    pyqgis_available = False

pytestmark = pytest.mark.skipif(
    not pyqgis_available, reason="PyQGIS not available in this environment"
)

if pyqgis_available:
    from sateais_qgis.core import client_factory, job_tracker
    from sateais_qgis.core.api import errors
    from sateais_qgis.gui.widgets import jobs_panel
    from sateais_qgis.gui.widgets.analysis_panel import AnalysisPanel
    from sateais_qgis.gui.widgets.jobs_panel import JobsPanel
    from sateais_qgis.workers.preview_task import PreviewWorker
    from sateais_qgis.workers.result_loader import ResultLoaderWorker
    from sateais_qgis.workers.submit_task import SubmitAnalysisWorker
    from sateais_qgis.workers.sync_jobs import SyncJobsWorker

WKT = "POLYGON((139.6 35.6, 139.8 35.6, 139.8 35.8, 139.6 35.8, 139.6 35.6))"
SENTENCE = "SateAIs is under maintenance. Please try again in about 5 minutes."
UNAVAILABLE = "The server is temporarily unavailable. Please try again later."


@pytest.fixture
def api_down(monkeypatch):
    """Make every API call raise ``exc``; returns the list of calls made."""

    def install(exc):
        calls: list[str] = []

        def fail(name):
            def call(*_args, **_kwargs):
                calls.append(name)
                raise exc

            return call

        client = SimpleNamespace(
            analyze=SimpleNamespace(newbuilding=fail("submit"), preview=fail("preview")),
            jobs=SimpleNamespace(result=fail("result"), list=fail("list")),
            me=fail("me"),
            close=lambda: None,
        )
        monkeypatch.setattr(client_factory, "build_client", lambda *_a: client)
        monkeypatch.setattr(client_factory, "Client", lambda **_kw: client)
        return calls

    return install


@pytest.fixture
def messages():
    return []


@pytest.fixture
def analysis(qgis_app, monkeypatch):
    monkeypatch.setattr(client_factory, "has_api_key", lambda: True)
    panel = AnalysisPanel(iface=None)
    panel.form.set_analysis_type("newbuilding")
    panel.set_polygon(WKT, 1.0)
    return panel


@pytest.fixture
def jobs(qgis_app, monkeypatch, messages):
    monkeypatch.setattr(job_tracker, "list_all", lambda: [])
    bar = SimpleNamespace(pushMessage=lambda _title, text, **_kw: messages.append(text))
    return JobsPanel(SimpleNamespace(messageBar=lambda: bar))


def _emitted(worker):
    captured = []
    worker.finished_signal.connect(lambda *args: captured.append(args))
    worker.run()
    assert len(captured) == 1
    return captured[0]


# Built in a function: the error types only exist when PyQGIS does, and parameters are
# evaluated at collection time, even for skipped tests
def _failure(kind):
    if kind == "maintenance":
        return errors.MaintenanceError(503, "MAINTENANCE", "server text", 300)
    return errors.ServerError(503, "SERVICE_UNAVAILABLE", "server text")


both = pytest.mark.parametrize(
    ("kind", "expected"), [("maintenance", SENTENCE), ("other", UNAVAILABLE)]
)


@both
def test_submit(analysis, api_down, kind, expected):
    calls = api_down(_failure(kind))
    analysis._on_submit_finished(*_emitted(SubmitAnalysisWorker("newbuilding", {})))
    assert analysis.status_label.text() == expected
    assert calls == ["submit"], "a submission must never be sent again on its own"


@both
def test_estimate_leaves_submit_to_the_server(analysis, api_down, kind, expected):
    api_down(_failure(kind))
    analysis._preview_retried = True  # the second failure is the one shown
    payload = _emitted(PreviewWorker("newbuilding", {}))
    analysis._on_preview_finished(*payload, analysis._preview_seq)
    assert analysis.estimate_card.note_label.text() == expected
    assert analysis.submit_button.isEnabled()


@both
def test_loading_a_result(jobs, api_down, messages, kind, expected):
    api_down(_failure(kind))
    jobs._on_result_loaded("j", *_emitted(ResultLoaderWorker("j")))
    assert messages == [expected]


@both
def test_refresh(jobs, api_down, messages, kind, expected):
    api_down(_failure(kind))
    jobs._on_sync_finished(*_emitted(SyncJobsWorker()))
    assert messages == [expected]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("maintenance", SENTENCE),
        ("other", "The server is not responding. Please try again in a moment."),
    ],
)
def test_connection_test(qgis_app, api_down, kind, expected):
    api_down(_failure(kind))
    assert client_factory.test_connection("sk_test") == (False, expected)


def test_tracking_says_the_jobs_are_kept(jobs, messages, monkeypatch):
    started = []
    manager = SimpleNamespace(addTask=started.append)
    monkeypatch.setattr(jobs_panel, "QgsApplication", SimpleNamespace(taskManager=lambda: manager))
    jobs._ensure_polling(["j"])
    started[0].maintenance.emit(300)
    assert messages == [SENTENCE + " Your jobs are still being tracked."]
