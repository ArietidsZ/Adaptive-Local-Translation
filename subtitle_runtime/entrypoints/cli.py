from __future__ import annotations

import inspect
import queue
import signal
import sys
import threading
import time
from typing import Any

from subtitle_runtime.adapters.asr import ASRAdapter
from subtitle_runtime.adapters.audio_capture import AudioCaptureAdapter
from subtitle_runtime.adapters.obs_websocket import OBSWebSocketSubtitleAdapter
from subtitle_runtime.adapters.translator import TranslatorAdapter
from subtitle_runtime.adapters.vad import VADAdapter
from subtitle_runtime.application.audio_ingress import AudioIngress
from subtitle_runtime.application.session import SessionController
from subtitle_runtime.application.speech_pipeline import SpeechPipeline
from subtitle_runtime.domain.events import RuntimeState


class NullStatusSink:
    def publish(self, status: Any) -> None:
        del status


class _RuntimeStatusSink:
    def __init__(self, stop_event: threading.Event) -> None:
        self._stop_event = stop_event

    def publish(self, status: Any) -> None:
        if getattr(status, "state", None) is RuntimeState.FAILED:
            self._stop_event.set()


class _LazyAudioSource:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._adapter = None

    def start(self, on_chunk, *, on_error=None) -> None:
        adapter = self._get_adapter()
        start = getattr(adapter, "start")
        parameters = inspect.signature(start).parameters

        if "on_error" in parameters:
            start(on_chunk, on_error=on_error)
            return

        del on_error
        start(on_chunk)

    def stop(self) -> None:
        if self._adapter is None:
            return

        self._adapter.stop()

    def _get_adapter(self):
        if self._adapter is None:
            self._adapter = AudioCaptureAdapter(self._cfg)

        return self._adapter


class _LazySpeechSegmenter:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._adapter = None

    def process_chunk(self, chunk, on_speech) -> None:
        self._get_adapter().process_chunk(chunk, on_speech)

    def flush(self, on_speech) -> None:
        if self._adapter is None:
            return

        self._adapter.flush(on_speech)

    def _get_adapter(self):
        if self._adapter is None:
            self._adapter = VADAdapter(self._cfg)

        return self._adapter


class _LazySpeechPipeline:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._pipeline = None

    def process_segment(self, segment):
        return self._get_pipeline().process_segment(segment)

    def _get_pipeline(self):
        if self._pipeline is None:
            self._pipeline = SpeechPipeline(
                ASRAdapter(self._cfg),
                TranslatorAdapter(self._cfg),
                target_lang=self._cfg.translation_target_lang,
            )

        return self._pipeline


class _QueuedAudioSource:
    def __init__(self, audio_source: _LazyAudioSource, ingress: AudioIngress) -> None:
        self._audio_source = audio_source
        self._ingress = ingress
        self._drain_thread = None
        self._on_chunk = None
        self._on_error = None
        self._stopping = False
        self._idle_wait = threading.Event()
        self._ingress_lock = threading.Lock()
        self._accepting = False

    def start(self, on_chunk, *, on_error=None) -> None:
        self._on_chunk = on_chunk
        self._on_error = on_error
        self._stopping = False
        with self._ingress_lock:
            self._accepting = True
        self._idle_wait.clear()
        self._drain_thread = threading.Thread(
            target=self._drain_loop,
            daemon=True,
            name="cli-audio-ingress",
        )
        try:
            self._drain_thread.start()
            self._audio_source.start(self._push_chunk, on_error=on_error)
        except Exception:
            with self._ingress_lock:
                self._accepting = False
            self._stopping = True
            self._idle_wait.set()
            if self._drain_thread.is_alive():
                self._drain_thread.join()
            self._drain_thread = None
            raise

    def _push_chunk(self, chunk) -> None:
        with self._ingress_lock:
            if self._accepting:
                self._ingress.push(chunk)
                self._idle_wait.set()

    def stop(self) -> None:
        capture_error = None
        try:
            # Capture may synchronously emit its final chunk during stop.
            self._audio_source.stop()
        except Exception as error:
            capture_error = error
        finally:
            with self._ingress_lock:
                self._accepting = False
            self._stopping = True
            self._idle_wait.set()

        if self._drain_thread is threading.current_thread():
            if capture_error is not None:
                raise capture_error
            raise RuntimeError("Audio drain shutdown needs an external join")
        try:
            if self._drain_thread is not None:
                self._drain_thread.join()
                self._drain_thread = None
        except Exception:
            if capture_error is not None:
                raise capture_error
            raise
        if capture_error is not None:
            raise capture_error

    def _drain_loop(self) -> None:
        while True:
            # Clear before checking the queue: an enqueue after an empty pop
            # must remain signalled until wait observes it.
            self._idle_wait.clear()
            # An empty pop proves completion only if ingress was already closed.
            # Otherwise capture.stop() can enqueue its tail between pop and exit.
            stopping = self._stopping
            try:
                chunk = self._ingress.pop_nowait()
            except queue.Empty:
                if stopping:
                    return

                self._idle_wait.wait()
                continue

            if self._on_chunk is not None:
                try:
                    self._on_chunk(chunk)
                except Exception as error:
                    with self._ingress_lock:
                        self._accepting = False
                    self._stopping = True
                    self._idle_wait.set()

                    if self._on_error is not None:
                        self._on_error(error)

                    return


class _CLIRuntime:
    def __init__(self, cfg, *, subtitle_sink, status_sink, stop_event=None) -> None:
        self._stop_event = stop_event or threading.Event()
        self._ingress = AudioIngress(maxsize=200)
        self._capture_audio_source = _LazyAudioSource(cfg)
        self._audio_source = _QueuedAudioSource(
            self._capture_audio_source, self._ingress
        )
        self._speech_segmenter = _LazySpeechSegmenter(cfg)
        self._speech_pipeline = _LazySpeechPipeline(cfg)
        self._subtitle_sink = subtitle_sink
        self._status_sink = status_sink
        self.session = SessionController(
            audio_source=self._audio_source,
            speech_segmenter=self._speech_segmenter,
            speech_pipeline=self._speech_pipeline,
            subtitle_sink=subtitle_sink,
            status_sink=status_sink,
        )

    def run_forever(self) -> None:
        self._install_signal_handlers()

        try:
            while not self._stop_event.is_set():
                time.sleep(0.05)
        except KeyboardInterrupt:
            self._stop_event.set()

    def shutdown(self) -> None:
        self._stop_event.set()
        first_error = None

        try:
            self.session.stop()
        except Exception as error:
            first_error = error

        try:
            self._subtitle_sink.clear()
        except Exception as error:
            if first_error is None:
                first_error = error

        try:
            self._subtitle_sink.close()
        except Exception as error:
            if first_error is None:
                first_error = error

        if first_error is not None:
            raise first_error

    def close(self) -> None:
        self._subtitle_sink.close()

    def _publish_segment(self, segment) -> None:
        event = self._speech_pipeline.process_segment(segment)

        if event is not None:
            self._subtitle_sink.publish(event)

    def _install_signal_handlers(self) -> None:
        def _handler(sig, frame) -> None:
            del sig, frame
            self._stop_event.set()

        signal.signal(signal.SIGINT, _handler)
        if sys.platform != "win32":
            signal.signal(signal.SIGTERM, _handler)


def _build_cli_runtime(
    cfg, *, subtitle_sink, status_sink, stop_event=None
) -> _CLIRuntime:
    return _CLIRuntime(
        cfg,
        subtitle_sink=subtitle_sink,
        status_sink=status_sink,
        stop_event=stop_event,
    )


def build_cli_session(cfg, *, subtitle_sink, status_sink) -> SessionController:
    return _build_cli_runtime(
        cfg,
        subtitle_sink=subtitle_sink,
        status_sink=status_sink,
    ).session


def run_cli(cfg) -> SessionController:
    stop_event = threading.Event()
    runtime = _build_cli_runtime(
        cfg,
        subtitle_sink=OBSWebSocketSubtitleAdapter(cfg),
        status_sink=_RuntimeStatusSink(stop_event),
        stop_event=stop_event,
    )
    session = runtime.session
    session.start()

    if session.status.state is RuntimeState.FAILED:
        runtime.shutdown()
        return session

    try:
        runtime.run_forever()
    finally:
        runtime.shutdown()

    return session
