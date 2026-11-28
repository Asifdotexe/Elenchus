"""Voice Activity Detection and dynamic speech segmentation using energy RMS.

Developer Architectural Note:
When designing the voice segmentation system for Elenchus, I evaluated three approaches:
1. WebRTC VAD: Very fast and battle-tested, but historically brittle across diverse microphone
   gains, room reverberation, and requiring strict 10/20/30ms integer-multiple frame boundaries.
2. Silero VAD (Deep Learning / ONNX): Highly accurate at distinguishing speech from background
   murmurs, but introduces extra CPU overhead and ONNX runtime initialization latency on
   constrained consumer laptops.
3. Dynamic Energy RMS with Rolling Pre-roll: What I implemented below. By calculating Root
   Mean Square energy over 100ms chunks and maintaining a rolling 300ms pre-roll FIFO queue,
   we capture soft initial consonants (e.g., 'p', 't', 'k', 's') without clipping, while
   consuming practically 0% CPU.

Previously, this class handled state transitions implicitly through loose boolean flags and
duplicated boundary checks (especially around max speech duration). I have formalized the state
flow into `VADState` and consolidated all buffer lifecycle resets into a unified transition
method so the state machine is explicit, self-documenting, and bug-free.
"""

import numpy as np

from config import Config
from core.states import VADState


def compute_rms(audio_chunk: np.ndarray) -> float:
    """Calculate Root Mean Square (RMS) energy of an audio chunk.

    Developer Decision Note:
    I enforce `np.float32` here during squaring to avoid float64 memory expansion when
    processing millions of raw PortAudio samples over long debate sessions.

    :param audio_chunk: 1D array of audio samples.
    :return: RMS energy magnitude as a float.
    """
    if audio_chunk.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio_chunk, dtype=np.float32))))


class DynamicVAD:
    """Buffers stream slices and yields completed speech segments using sample-accurate timing."""

    def __init__(self, config: Config):
        """Initialize DynamicVAD parameters, state tracking, and rolling buffers.

        :param config: Application configuration instance containing VAD thresholds.
        """
        self.config = config
        self.sample_rate = config.sample_rate
        self.rms_threshold = config.vad_rms_threshold
        self.silence_timeout_seconds = config.vad_silence_duration_s
        self.minimum_required_speech_seconds = config.vad_min_speech_duration_s
        self.maximum_allowed_speech_seconds = config.vad_max_speech_duration_s

        # Explicit state machine state
        self.state: VADState = VADState.IDLE_SILENCE

        # Rolling pre-roll buffer (~300ms) to avoid clipping soft initial syllables.
        # When an opponent starts speaking with a quiet plosive ("Because...", "The..."),
        # the energy might not cross the RMS threshold until 100ms in. Pre-pending the
        # pre-roll buffer ensures Whisper receives the complete utterance.
        self.rolling_preroll_chunks: list[np.ndarray] = []
        chunk_duration_seconds = config.chunk_ms / 1000.0
        # Use round() before int() to guard against IEEE 754 float precision truncation (e.g. 0.3 / 0.1 = 2.9999999999999996)
        self.max_preroll_chunk_count = max(1, int(round(0.3 / chunk_duration_seconds)))

        # Active speech accumulation buffer and duration accumulators
        self.active_speech_chunks: list[np.ndarray] = []
        self.consecutive_silence_duration_seconds: float = 0.0
        self.accumulated_speech_duration_seconds: float = 0.0

    @property
    def is_speaking(self) -> bool:
        """Backwards-compatible convenience property indicating active speech states."""
        return self.state in (
            VADState.SPEECH_ONSET,
            VADState.ACTIVE_SPEECH,
            VADState.PAUSED_SILENCE,
        )

    # For strict backwards compatibility with existing unit tests inspecting internal variables:
    @property
    def preroll_chunks(self) -> list[np.ndarray]:
        return self.rolling_preroll_chunks

    @preroll_chunks.setter
    def preroll_chunks(self, val: list[np.ndarray]) -> None:
        self.rolling_preroll_chunks = val

    @property
    def active_buffer(self) -> list[np.ndarray]:
        return self.active_speech_chunks

    @active_buffer.setter
    def active_buffer(self, val: list[np.ndarray]) -> None:
        self.active_speech_chunks = val

    @property
    def consecutive_silence_s(self) -> float:
        return self.consecutive_silence_duration_seconds

    @consecutive_silence_s.setter
    def consecutive_silence_s(self, val: float) -> None:
        self.consecutive_silence_duration_seconds = val

    @property
    def total_speech_s(self) -> float:
        return self.accumulated_speech_duration_seconds

    @total_speech_s.setter
    def total_speech_s(self, val: float) -> None:
        self.accumulated_speech_duration_seconds = val

    @property
    def silence_duration_s(self) -> float:
        return self.silence_timeout_seconds

    @property
    def min_speech_duration_s(self) -> float:
        return self.minimum_required_speech_seconds

    @property
    def max_speech_duration_s(self) -> float:
        return self.maximum_allowed_speech_seconds

    def _transition_to_idle_and_reset_buffers(
        self, final_transition: VADState
    ) -> np.ndarray | None:
        """Consolidated state transition helper to cleanly finalize speech segments.

        Developer Decision Note:
        Previously, buffer clearing and counter resetting were copy-pasted across three
        separate branches (silence timeout, max duration reached during silence, and max
        duration reached during voice). This helper guarantees that:
        1. Buffers are always safely cleared in volatile RAM without memory leaks.
        2. Accumulated duration counters are synchronously reset to 0.0.
        3. The internal state machine deterministically returns to `VADState.IDLE_SILENCE`.

        :param final_transition: The reason for completion (COMMITTED, DISCARDED, or FORCED_FLUSH).
        :return: Concatenated float32 audio segment array if committed, or None if discarded.
        """
        self.state = final_transition
        completed_segment: np.ndarray | None = None

        if final_transition in (VADState.SEGMENT_COMMITTED, VADState.FORCED_FLUSH):
            if self.active_speech_chunks:
                completed_segment = np.concatenate(self.active_speech_chunks, axis=0)

        # Reset all working buffers and accumulators back to baseline idle state
        self.active_speech_chunks = []
        self.consecutive_silence_duration_seconds = 0.0
        self.accumulated_speech_duration_seconds = 0.0
        self.state = VADState.IDLE_SILENCE

        return completed_segment

    def process_chunk(self, chunk: np.ndarray) -> tuple[np.ndarray | None, float, bool]:
        """Process an incoming audio chunk and manage the VAD state transitions.

        Developer Decision Note on Boundary Unification:
        Historically, max duration was checked once inside the silence-handling block and
        again outside both if/else branches. I unified this so that max speech duration
        is evaluated deterministically regardless of whether the final chunk happened to
        be loud or quiet.

        :param chunk: Audio slice (100ms float32 array) from AudioCapture.
        :return: Tuple of (completed_speech_segment or None, current_rms, is_speaking_flag).
        """
        current_rms = compute_rms(chunk)
        chunk_duration_seconds = (
            len(chunk) / float(self.sample_rate) if self.sample_rate > 0 else 0.0
        )
        completed_speech_segment: np.ndarray | None = None

        is_voice_detected = current_rms >= self.rms_threshold

        if is_voice_detected:
            if not self.is_speaking:
                # State Transition: IDLE_SILENCE -> SPEECH_ONSET
                self.state = VADState.SPEECH_ONSET
                self.consecutive_silence_duration_seconds = 0.0
                self.accumulated_speech_duration_seconds = 0.0
                # Pre-pend the rolling pre-roll buffer to preserve the onset syllable
                self.active_speech_chunks = list(self.rolling_preroll_chunks)

            # State Transition: SPEECH_ONSET / PAUSED_SILENCE -> ACTIVE_SPEECH
            self.state = VADState.ACTIVE_SPEECH
            self.active_speech_chunks.append(chunk)
            self.accumulated_speech_duration_seconds += chunk_duration_seconds
            self.consecutive_silence_duration_seconds = 0.0
        else:
            if self.is_speaking:
                # In active speech session, but this particular chunk is below RMS threshold.
                # State Transition: ACTIVE_SPEECH -> PAUSED_SILENCE
                self.state = VADState.PAUSED_SILENCE
                self.active_speech_chunks.append(chunk)
                self.consecutive_silence_duration_seconds += chunk_duration_seconds

                # Check if silence timeout has been exceeded
                if self.consecutive_silence_duration_seconds >= self.silence_timeout_seconds:
                    if (
                        self.accumulated_speech_duration_seconds
                        >= self.minimum_required_speech_seconds
                    ):
                        completed_speech_segment = self._transition_to_idle_and_reset_buffers(
                            VADState.SEGMENT_COMMITTED
                        )
                    else:
                        # Dropped as a throat clear or accidental mic tap
                        completed_speech_segment = self._transition_to_idle_and_reset_buffers(
                            VADState.SEGMENT_DISCARDED
                        )
            else:
                # In baseline idle silence: maintain the rolling 300ms pre-roll buffer FIFO
                self.state = VADState.IDLE_SILENCE
                self.rolling_preroll_chunks.append(chunk)
                if len(self.rolling_preroll_chunks) > self.max_preroll_chunk_count:
                    self.rolling_preroll_chunks.pop(0)

        # Single, unified ceiling check: if an utterance exceeds maximum allowed duration
        # (e.g. 5.0 seconds in auto mode), forcibly commit it to maintain real-time sync.
        if (
            self.is_speaking
            and self.accumulated_speech_duration_seconds >= self.maximum_allowed_speech_seconds
        ):
            completed_speech_segment = self._transition_to_idle_and_reset_buffers(
                VADState.FORCED_FLUSH
            )

        return completed_speech_segment, current_rms, self.is_speaking
