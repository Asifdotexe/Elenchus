"""Formal state enumerations and classification utilities for Elenchus.

Developer Architectural Note:
Historically, Elenchus relied on ad-hoc boolean flags (e.g., `is_speaking`,
`is_manual_recording`, `is_collapsed`) and untyped signal strings ("ok", "busy", "error").
While this kept the initial prototype extremely concise, it opened the door to subtle
desynchronization bugs—such as UI indicators mismatching worker states or duplicated
boundary conditions in the VAD loop.

I considered integrating third-party finite state machine (FSM) libraries like `transitions`
or `statemachine`. However, adding a heavy dependency for an offline, sub-second latency
desktop HUD would introduce unnecessary overhead and complexity.

Instead, I opted for standard library `enum.Enum` (inheriting from `str` for zero-overhead
PyQt signal compatibility). This gives us:
1. Complete compile-time and IDE autocomplete validation.
2. 100% backward compatibility with existing Qt signal signatures (`pyqtSignal(str, str)`).
3. Explicit, auditable state transitions without external runtime dependencies.
"""

from enum import StrEnum


class VADState(StrEnum):
    """Explicit operational states for Voice Activity Detection in DynamicVAD.

    Transitions:
    - IDLE_SILENCE: Monitoring ambient room noise and accumulating a rolling 300ms pre-roll buffer.
    - SPEECH_ONSET: Audio energy crossed the RMS threshold for the first time.
    - ACTIVE_SPEECH: Continuous voice detected above the threshold, buffering raw chunks.
    - PAUSED_SILENCE: Brief pause during speech (under the silence timeout); accumulating silence chunks.
    - SEGMENT_COMMITTED: Silence duration threshold reached with sufficient speech; emitting complete audio segment.
    - SEGMENT_DISCARDED: Silence occurred but total speech was under the minimum duration threshold (e.g. cough or throat clear).
    - FORCED_FLUSH: Utterance exceeded max_speech_duration_s; forcibly committed to prevent VRAM buffer overflow.
    """

    IDLE_SILENCE = "idle_silence"
    SPEECH_ONSET = "speech_onset"
    ACTIVE_SPEECH = "active_speech"
    PAUSED_SILENCE = "paused_silence"
    SEGMENT_COMMITTED = "segment_committed"
    SEGMENT_DISCARDED = "segment_discarded"
    FORCED_FLUSH = "forced_flush"


class PipelineMode(StrEnum):
    """Operational mode of the audio ingestion and debate reasoning pipeline.

    - MANUAL: The user manually clicks or hits Space to start and stop speech recording.
    - AUTO_VAD: Continuous automated silence-cut detection using energy RMS.
    """

    MANUAL = "manual"
    AUTO_VAD = "auto_vad"


class StatusLevel(StrEnum):
    """Severity and operational status levels emitted to the desktop HUD overlay.

    Inherits from `str` so that Qt signals (`status_changed = pyqtSignal(str, str)`)
    and existing test assertions continue to evaluate seamlessly without type errors.
    """

    OK = "ok"
    BUSY = "busy"
    ERROR = "error"


class FindingCategory(StrEnum):
    """Category of debate reasoning outcome rendered on the HUD Rebuttal card.

    - FINDING: A genuine logical fallacy or faulty premise was detected in the statement.
      Displayed with high-visibility red badge styling (`#ef4444`).
    - NOTE: The statement was an incomplete thought, conversational filler, or valid argument
      without fallacies. Displayed with muted, non-distracting monochrome styling (`#9c9c9c`).
    """

    FINDING = "FINDING"
    NOTE = "NOTE"


class AudioCaptureState(StrEnum):
    """Lifecycle states of the PortAudio hardware input stream."""

    STOPPED = "stopped"
    INITIALIZING = "initializing"
    STREAMING = "streaming"
    FALLBACK_STREAMING = "fallback_streaming"


class OverlayViewState(StrEnum):
    """Visual presentation state of the desktop HUD overlay window."""

    EXPANDED = "expanded"
    COLLAPSED = "collapsed"


def classify_debate_finding(flaw_label_or_summary: str) -> FindingCategory:
    """Determine whether an LLM analysis result represents a critical finding or a benign note.

    Developer Decision Note:
    Earlier implementations performed inline substring checks across multiple UI event handlers:
        `flaw.lower().startswith("none") or "incomplete" in flaw.lower()`
    This leaked prompt template conventions directly into widget rendering code.
    By centralizing this heuristic here, any future changes to LLM prompt formatting
    can be adjusted in a single place without touching UI paint or styling logic.

    :param flaw_label_or_summary: The flaw description returned by OllamaClient.
    :return: FindingCategory.NOTE if benign/incomplete, otherwise FindingCategory.FINDING.
    """
    if not flaw_label_or_summary:
        return FindingCategory.NOTE

    normalized_text = flaw_label_or_summary.strip().lower()

    # Statements flagged by Ollama system prompt rules as non-arguments or valid claims
    is_non_fallacy = (
        normalized_text.startswith("none")
        or "incomplete" in normalized_text
        or "non-argument" in normalized_text
        or "valid claim" in normalized_text
        or "cannot evaluate" in normalized_text
    )

    if is_non_fallacy:
        return FindingCategory.NOTE

    return FindingCategory.FINDING
