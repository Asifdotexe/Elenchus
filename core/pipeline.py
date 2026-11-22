"""Asynchronous processing pipeline linking Audio Capture, VAD, Transcriber, and LLM.

Developer Architectural Note:
This coordinator thread is the central nervous system of Elenchus. It decouples the
PyQt6 GUI thread from long-running audio processing and inference operations.

Concurrency Strategy:
1. Thread 0 (GUI): Must never block. All updates from this worker flow through thread-safe
   PyQt signals (`status_changed`, `audio_level`, `transcript_received`, `rebuttal_received`).
2. Audio Callback (PortAudio thread): Writes incoming raw float32 blocks into an internal
   thread-safe FIFO queue (`AudioCapture.queue`).
3. PipelineWorker (QThread): Reads from the audio queue, tracks energy, drives VAD state
   transitions or manual capture buffers, runs CPU speech recognition (faster-whisper),
   and executes HTTP inference against the local Ollama daemon.

Lock Contention Decision:
Notice that in `run()`, when `_flush_requested` is detected or auto-VAD triggers a segment,
we concatenate the audio slice and immediately release `self._lock` BEFORE calling
`self._process_audio_segment(...)`. Holding `self._lock` during Whisper transcription (300ms)
or Ollama generation (1.2s) would freeze manual toggle buttons in the UI and block incoming
PortAudio chunks, causing audio buffer overflows.
"""

import logging
import threading
import time

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from config import Config
from core.audio_capture import AudioCapture
from core.llm_client import OllamaClient
from core.states import PipelineMode, StatusLevel
from core.transcriber import Transcriber
from core.vad import DynamicVAD, compute_rms

logger = logging.getLogger(__name__)


class PipelineWorker(QThread):
    """Background QThread running audio ingestion, VAD segmentation, transcription, and reasoning."""

    # Thread-safe signals for desktop HUD overlay communication:
    status_changed = pyqtSignal(str, str)  # (status_message, status_level: "ok"|"busy"|"error")
    audio_level = pyqtSignal(float, bool)  # (rms_energy, is_speaking_active)
    transcript_received = pyqtSignal(str)  # (raw_speech_transcript)
    rebuttal_received = pyqtSignal(str, str, float)  # (flaw_label, counter_argument, latency_s)
    recording_state_changed = pyqtSignal(bool)  # True = actively recording, False = idle

    def __init__(self, config: Config):
        """Initialize pipeline worker thread, components, and state synchronization primitives.

        :param config: Application configuration instance.
        """
        super().__init__()
        self.config = config
        self.running: bool = False

        # Explicit mode tracking (Manual Push-to-Listen vs Continuous Auto VAD)
        self.pipeline_mode: PipelineMode = (
            PipelineMode.MANUAL if config.manual_mode else PipelineMode.AUTO_VAD
        )

        self.audio_capture = AudioCapture(config)
        self.vad = DynamicVAD(config)
        self.transcriber: Transcriber | None = None
        self.llm_client: OllamaClient | None = None

        # Thread synchronization and manual recording buffer state
        self._state_lock = threading.Lock()
        self.is_manual_recording: bool = False
        self.manual_audio_buffer: list[np.ndarray] = []
        self._flush_requested: bool = False

    @property
    def manual_mode(self) -> bool:
        """Backwards-compatible boolean indicator for manual mode."""
        return self.pipeline_mode == PipelineMode.MANUAL

    @manual_mode.setter
    def manual_mode(self, value: bool) -> None:
        self.pipeline_mode = PipelineMode.MANUAL if value else PipelineMode.AUTO_VAD

    @property
    def manual_buffer(self) -> list[np.ndarray]:
        """Backwards-compatible access to manual recording buffer."""
        return self.manual_audio_buffer

    @manual_buffer.setter
    def manual_buffer(self, value: list[np.ndarray]) -> None:
        self.manual_audio_buffer = value

    def toggle_manual_capture(self) -> bool:
        """Toggle manual listening on or off under thread lock.

        Developer Decision Note:
        I considered using separate `start_recording()` and `stop_recording()` slots,
        but a single atomic toggle method aligns cleanly with keyboard shortcuts (Spacebar)
        and single-button HUD interactions without race conditions.

        :return: True if recording started, False if recording stopped and queued for analysis.
        """
        with self._state_lock:
            if not self.is_manual_recording:
                # Transition: IDLE -> RECORDING
                self.manual_audio_buffer = []
                self.is_manual_recording = True
                self.recording_state_changed.emit(True)
                self.status_changed.emit("Listening to opponent...", StatusLevel.BUSY)
                return True
            else:
                # Transition: RECORDING -> FLUSH_QUEUED
                self.is_manual_recording = False
                self._flush_requested = True
                self.recording_state_changed.emit(False)
                self.status_changed.emit("Cutting & transcribing...", StatusLevel.BUSY)
                return False

    def set_mode(self, manual: bool) -> None:
        """Switch between Manual Button mode and Auto VAD mode.

        :param manual: True for manual push-to-listen button mode, False for automatic VAD.
        """
        with self._state_lock:
            self.pipeline_mode = PipelineMode.MANUAL if manual else PipelineMode.AUTO_VAD
            self.is_manual_recording = False
            self.manual_audio_buffer = []
            self.recording_state_changed.emit(False)
            mode_description = "Manual (Click to Listen)" if manual else "Auto VAD"
            self.status_changed.emit(f"Mode: {mode_description}", StatusLevel.OK)

    def _process_audio_segment(self, audio_segment: np.ndarray) -> None:
        """Run STT and LLM reasoning on an audio segment sequentially.

        Developer Decision Note on Error Boundaries:
        If speech is unclear or falls below minimum length thresholds (e.g. 0.3s or 15 chars),
        we emit `StatusLevel.OK` rather than `StatusLevel.ERROR`. This is intentional: room
        noise and throat-clearing are normal occurrences in live debate, not system faults.
        Only unrecoverable hardware or connection crashes should turn the HUD LED red.

        :param audio_segment: Audio buffer (16kHz float32 array) to transcribe and analyze.
        """
        minimum_required_samples = int(self.config.sample_rate * 0.3)
        if audio_segment is None or len(audio_segment) < minimum_required_samples:
            self.status_changed.emit("Audio segment too short", StatusLevel.OK)
            return

        pipeline_start_time = time.monotonic()
        self.status_changed.emit("Transcribing speech...", StatusLevel.BUSY)

        assert self.transcriber is not None, "Transcriber must be initialized before processing"
        assert self.llm_client is not None, "OllamaClient must be initialized before processing"

        transcript = self.transcriber.transcribe(audio_segment)
        if not transcript:
            self.status_changed.emit("Speech unclear / discarded", StatusLevel.OK)
            return

        logger.info("Opponent transcript: '%s'", transcript)
        self.transcript_received.emit(transcript)
        self.status_changed.emit("Analyzing rhetorical flaws...", StatusLevel.BUSY)

        detected_flaw, counter_rebuttal = self.llm_client.analyze(transcript)
        total_latency_seconds = time.monotonic() - pipeline_start_time

        logger.info(
            "Analysis [Latency %.2fs] -> Flaw: %s | Counter: %s",
            total_latency_seconds,
            detected_flaw,
            counter_rebuttal,
        )
        self.rebuttal_received.emit(detected_flaw, counter_rebuttal, total_latency_seconds)
        self.status_changed.emit("Ready", StatusLevel.OK)

    def run(self) -> None:
        """Execute the main pipeline audio ingestion loop."""
        self.running = True
        self.status_changed.emit("Initializing speech models...", StatusLevel.BUSY)

        try:
            self.transcriber = Transcriber(self.config)
            self.status_changed.emit("Warming up LLM...", StatusLevel.BUSY)
            self.llm_client = OllamaClient(self.config)
            self.llm_client.warmup()
            self.audio_capture.start()
        except Exception as initialization_error:
            logger.exception("Failed initializing pipeline: %s", initialization_error)
            self.status_changed.emit(f"Init Error: {initialization_error}", StatusLevel.ERROR)
            return

        initial_status_message = (
            "Ready (Manual Mode)"
            if self.pipeline_mode == PipelineMode.MANUAL
            else f"Listening ({self.llm_client.model})"
        )
        self.status_changed.emit(initial_status_message, StatusLevel.OK)
        logger.info("Pipeline worker active.")

        while self.running:
            chunk = self.audio_capture.get_chunk(timeout=0.05)
            if chunk is None:
                continue

            current_rms = compute_rms(chunk)

            if self.pipeline_mode == PipelineMode.MANUAL:
                audio_segment_to_process: np.ndarray | None = None
                with self._state_lock:
                    if self.is_manual_recording:
                        self.manual_audio_buffer.append(chunk)
                        chunk_duration_seconds = self.config.chunk_ms / 1000.0
                        max_allowed_chunks = int(
                            self.config.max_manual_buffer_s / chunk_duration_seconds
                        )

                        # Guard against runaway memory if user forgets to stop recording
                        if len(self.manual_audio_buffer) >= max_allowed_chunks:
                            self.is_manual_recording = False
                            self._flush_requested = True
                            self.recording_state_changed.emit(False)
                            self.status_changed.emit(
                                f"Max duration reached ({int(self.config.max_manual_buffer_s)}s). Processing...",
                                StatusLevel.BUSY,
                            )
                        self.audio_level.emit(current_rms, True)
                    else:
                        self.audio_level.emit(current_rms, False)

                    if self._flush_requested:
                        self._flush_requested = False
                        if self.manual_audio_buffer:
                            audio_segment_to_process = np.concatenate(
                                self.manual_audio_buffer, axis=0
                            )
                            self.manual_audio_buffer = []

                # Crucial: Execute STT and LLM reasoning outside of self._state_lock
                if audio_segment_to_process is not None:
                    self._process_audio_segment(audio_segment_to_process)
            else:
                # Continuous Auto VAD mode
                speech_segment, rms_level, is_speaking_active = self.vad.process_chunk(chunk)
                self.audio_level.emit(rms_level, is_speaking_active)
                if speech_segment is not None:
                    self._process_audio_segment(speech_segment)

        self.audio_capture.stop()
        logger.info("Pipeline worker stopped.")

    def stop(self) -> None:
        """Signal worker to terminate and wait for thread completion."""
        self.running = False
        self.audio_capture.stop()
        self.wait(1500)
        if self.isRunning():
            self.terminate()
            self.wait(500)
