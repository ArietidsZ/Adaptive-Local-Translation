from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest

import audio as audio_module
from subtitle_runtime.domain.events import RuntimeState, RuntimeStatus, SubtitleEvent
from subtitle_runtime.entrypoints.obs_plugin import ResultQueueSink


def test_result_queue_sink_keeps_latest_translation() -> None:
    sink = ResultQueueSink()
    sink.publish(SubtitleEvent("hello", "English", "你好", 10.0))
    sink.publish(SubtitleEvent("bye", "English", "再见", 12.0))

    assert sink.poll_latest() == "再见"


def test_timer_tick_stops_pipeline_when_async_failure_is_reported(monkeypatch) -> None:
    class FakeOBSModule:
        OBS_TEXT_DEFAULT = 0

        def timer_remove(self, callback) -> None:
            del callback

    class FakeSession:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1

    class FakeResultSink:
        def __init__(self) -> None:
            self.clear_calls = 0

        def poll_latest(self) -> str | None:
            return None

        def clear(self) -> None:
            self.clear_calls += 1

    class FakeStatusSink:
        def poll_latest(self) -> RuntimeStatus:
            return RuntimeStatus(state=RuntimeState.FAILED)

    class FakeTextSink:
        def __init__(self) -> None:
            self.clear_calls = 0

        def update(self, text: str) -> None:
            del text
            pytest.fail("text should not be updated after async failure")

        def clear(self) -> None:
            self.clear_calls += 1

    monkeypatch.setitem(sys.modules, "obspython", FakeOBSModule())
    obs_script = importlib.import_module("obs_script")

    session = FakeSession()
    result_sink = FakeResultSink()
    text_sink = FakeTextSink()
    obs_script._runtime = types.SimpleNamespace(
        session=session,
        result_sink=result_sink,
        status_sink=FakeStatusSink(),
    )
    obs_script._text_sink = text_sink

    obs_script._timer_tick()

    assert session.stop_calls == 1
    assert result_sink.clear_calls == 1
    assert text_sink.clear_calls == 1
    assert obs_script._runtime is None
    assert obs_script._text_sink is None


def test_obs_script_stops_when_real_runtime_reports_async_capture_failure(
    monkeypatch,
) -> None:
    class FakeOBSModule:
        OBS_TEXT_DEFAULT = 0

        def __init__(self) -> None:
            self.timer_add_calls = 0
            self.timer_remove_calls = 0

        def timer_add(self, callback, interval) -> None:
            del callback, interval
            self.timer_add_calls += 1

        def timer_remove(self, callback) -> None:
            del callback
            self.timer_remove_calls += 1

    class FakeAudioCapture:
        def __init__(self, cfg) -> None:
            del cfg
            self.on_error = None

        def start(self, on_chunk, *, on_error=None) -> None:
            del on_chunk
            self.on_error = on_error

        def stop(self) -> None:
            return None

    class FakeTextSink:
        instances = []

        def __init__(self, obs_module, source_name: str) -> None:
            del obs_module, source_name
            self.updated = []
            self.clear_calls = 0
            self.__class__.instances.append(self)

        def update(self, text: str) -> None:
            self.updated.append(text)

        def clear(self) -> None:
            self.clear_calls += 1

    fake_obs = FakeOBSModule()
    monkeypatch.setitem(sys.modules, "obspython", fake_obs)
    monkeypatch.delitem(sys.modules, "obs_script", raising=False)
    obs_script = importlib.import_module("obs_script")

    capture = FakeAudioCapture(object())
    monkeypatch.setattr(audio_module, "AudioCapture", lambda cfg: capture)
    monkeypatch.setattr(obs_script, "OBSTextSourceSink", FakeTextSink)

    obs_script._on_start_clicked(None, None)

    assert obs_script._runtime is not None
    assert capture.on_error is not None

    capture.on_error(RuntimeError("boom"))
    obs_script._timer_tick()

    assert fake_obs.timer_add_calls == 1
    assert fake_obs.timer_remove_calls == 1
    assert FakeTextSink.instances[-1].clear_calls == 1
    assert obs_script._runtime is None
    assert obs_script._text_sink is None


def test_startup_failure_branch_performs_full_cleanup(monkeypatch) -> None:
    class FakeOBSModule:
        OBS_TEXT_DEFAULT = 0

        def __init__(self) -> None:
            self.timer_add_calls = 0
            self.timer_remove_calls = 0

        def timer_add(self, callback, interval) -> None:
            del callback, interval
            self.timer_add_calls += 1

        def timer_remove(self, callback) -> None:
            del callback
            self.timer_remove_calls += 1

    class FakeSession:
        def __init__(self) -> None:
            self.status = RuntimeStatus(state=RuntimeState.STARTING)
            self.stop_calls = 0

        def start(self) -> None:
            self.status = RuntimeStatus(state=RuntimeState.FAILED)

        def stop(self) -> None:
            self.stop_calls += 1

    class FakeResultSink:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1

    class FakeStatusSink:
        def poll_latest(self):
            return None

    class FakeTextSink:
        instances = []

        def __init__(self, obs_module, source_name: str) -> None:
            del obs_module, source_name
            self.clear_calls = 0
            self.__class__.instances.append(self)

        def clear(self) -> None:
            self.clear_calls += 1

    fake_obs = FakeOBSModule()
    monkeypatch.setitem(sys.modules, "obspython", fake_obs)
    monkeypatch.delitem(sys.modules, "obs_script", raising=False)
    obs_script = importlib.import_module("obs_script")

    session = FakeSession()
    result_sink = FakeResultSink()
    runtime = types.SimpleNamespace(
        session=session,
        result_sink=result_sink,
        status_sink=FakeStatusSink(),
    )

    monkeypatch.setattr(obs_script, "build_obs_plugin_session", lambda cfg: runtime)
    monkeypatch.setattr(obs_script, "OBSTextSourceSink", FakeTextSink)

    obs_script._on_start_clicked(None, None)

    assert session.stop_calls == 1
    assert result_sink.clear_calls == 1
    assert FakeTextSink.instances[-1].clear_calls == 1
    assert fake_obs.timer_add_calls == 0
    assert fake_obs.timer_remove_calls == 1
    assert obs_script._runtime is None
    assert obs_script._text_sink is None


def test_stop_pipeline_clears_sinks_but_retains_failed_stop_for_retry(monkeypatch):
    class FakeOBSModule:
        OBS_TEXT_DEFAULT = 0

        def timer_remove(self, callback) -> None:
            del callback

    class FailingSession:
        calls = 0

        def stop(self) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("stop failed")

    class FakeResultSink:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1

    class FakeTextSink:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1

    monkeypatch.setitem(sys.modules, "obspython", FakeOBSModule())
    monkeypatch.delitem(sys.modules, "obs_script", raising=False)
    obs_script = importlib.import_module("obs_script")

    result_sink = FakeResultSink()
    text_sink = FakeTextSink()
    obs_script._runtime = runtime = types.SimpleNamespace(
        session=FailingSession(),
        result_sink=result_sink,
        status_sink=None,
    )
    obs_script._text_sink = text_sink

    with pytest.raises(RuntimeError, match="stop failed"):
        obs_script._stop_pipeline()

    assert result_sink.clear_calls == text_sink.clear_calls == 1
    assert obs_script._runtime is runtime
    assert obs_script._text_sink is None
    assert obs_script._on_start_clicked(None, None) is True
    assert obs_script._runtime is runtime
    obs_script._stop_pipeline()
    assert runtime.session.calls == result_sink.clear_calls == 2
    assert text_sink.clear_calls == 1
    assert obs_script._runtime is None
