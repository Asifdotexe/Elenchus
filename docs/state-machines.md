# State Machines & Concurrency Architecture

*Developer Architecture & Decision Log — As Written by the Developer*

---

## 1. Architectural Philosophy: Why Explicit State Matters in Elenchus

When I started building Elenchus, my primary constraint was absolute responsiveness. In a live debate, panel discussion, or fast-paced verbal argument, the feedback loop between speech ending and a counter-argument appearing on screen must remain under **1.55 seconds**. If the app lags, the user has already moved on to their next sentence, and the analysis is useless.

In the initial prototype, I managed transitions using ad-hoc boolean flags (`is_speaking`, `is_manual_recording`, `is_collapsed`, `running`) and unstructured string tuples in Qt signals (`("Transcribing...", "busy")`). While this kept the lines of code small, it created subtle architectural fragilities:
1. **Invalid State Combinations**: A flag combination like `is_speaking = False` while `consecutive_silence_s` was accumulating led to scattered boundary checks.
2. **Duplicated Boundary Logic**: E.g., speech duration limits being evaluated under both voice and silence conditions in different parts of the loop.
3. **Implicit UI Coupling**: The desktop overlay was guessing whether an LLM analysis was a critical fallacy or a benign conversational filler using inline string sniffing (`flaw.lower().startswith("none")`).
4. **Threading Deadlocks**: Deciding where to hold locks when transitioning between recording, buffering, and calling local neural network inference.

To solve this without adding heavy dependencies, I formalized all state machines using standard library `str, Enum` definitions located in `core/states.py`.

---

## 2. Complete State Machine Directory

| # | Subsystem | File | Primary State Enum | Key Transition Triggers |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Voice Activity Detection** | `core/vad.py` | `VADState` | RMS energy threshold, silence duration timeout, maximum speech ceiling |
| **2** | **Pipeline Worker Thread** | `core/pipeline.py` | `PipelineMode`, `StatusLevel` | Hotkey toggle, auto-VAD segment emission, inference completion |
| **3** | **Hardware Audio Stream** | `core/audio_capture.py` | `AudioCaptureState` | Device query, PortAudio stream start, WASAPI fallback, stop |
| **4** | **Desktop HUD Overlay** | `ui/overlay.py` | `OverlayViewState`, `FindingCategory` | Collapse button, mode button, LLM finding classifier, drag events |
| **5** | **Monochart Meter** | `ui/waveform.py` | *(Continuous Dynamics)* | Instantaneous RMS attack jump, exponential smoothed decay |
| **6** | **Transcriber Sanitizer** | `core/transcriber.py` | *(Linear Filter State)* | Character length threshold, hallucination blacklist, deduplication |
| **7** | **Ollama Daemon Resilience** | `core/llm_client.py` | *(Process Lifecycle)* | `/api/tags` probe, subprocess spawn, retry loop, model fallback ladder |

---

## 3. Subsystem 1: Dynamic Voice Activity Detection (`DynamicVAD`)

### The Problem & Alternatives Considered
Accurately isolating speech utterances in volatile memory without cloud dependencies is tricky:
- **WebRTC VAD**: I considered WebRTC VAD, but it is notoriously brittle when microphone gain varies and strictly requires 10ms, 20ms, or 30ms frame sizes at specific sample rates.
- **Silero VAD (ONNX)**: Highly accurate deep-learning model, but adds ONNX runtime dependencies and measurable CPU/VRAM initialization overhead on resource-constrained 8 GB laptops.
- **My Solution — Dynamic RMS with Rolling Pre-roll**: I implemented a 100ms energy RMS evaluator combined with a rolling 300ms FIFO pre-roll buffer. This preserves soft initial syllables (like plosives 'p', 't', 'k') without any neural network overhead.

### State Enum: `VADState`
```python
class VADState(str, Enum):
    IDLE_SILENCE = "idle_silence"
    SPEECH_ONSET = "speech_onset"
    ACTIVE_SPEECH = "active_speech"
    PAUSED_SILENCE = "paused_silence"
    SEGMENT_COMMITTED = "segment_committed"
    SEGMENT_DISCARDED = "segment_discarded"
    FORCED_FLUSH = "forced_flush"
```

### State Transition Diagram
```mermaid
stateDiagram-v2
    [*] --> IDLE_SILENCE: init

    IDLE_SILENCE --> IDLE_SILENCE: rms < threshold (Maintain 300ms pre-roll FIFO)
    IDLE_SILENCE --> SPEECH_ONSET: rms >= threshold

    SPEECH_ONSET --> ACTIVE_SPEECH: Prepend pre-roll buffer, speech_duration = 0, consecutive_silence = 0

    ACTIVE_SPEECH --> ACTIVE_SPEECH: rms >= threshold (Append chunk, reset silence accumulator)
    ACTIVE_SPEECH --> PAUSED_SILENCE: rms < threshold (Append chunk, start silence accumulator)

    PAUSED_SILENCE --> ACTIVE_SPEECH: rms >= threshold (Reset silence accumulator)
    PAUSED_SILENCE --> PAUSED_SILENCE: rms < threshold & silence < silence_timeout

    PAUSED_SILENCE --> SEGMENT_COMMITTED: silence >= silence_timeout & total_speech >= min_speech (0.6s)
    PAUSED_SILENCE --> SEGMENT_DISCARDED: silence >= silence_timeout & total_speech < min_speech (Cough/Tap)

    ACTIVE_SPEECH --> FORCED_FLUSH: total_speech >= max_speech_duration (5.0s)
    PAUSED_SILENCE --> FORCED_FLUSH: total_speech >= max_speech_duration (5.0s)

    SEGMENT_COMMITTED --> IDLE_SILENCE: Return float32 array, reset buffers & counters
    SEGMENT_DISCARDED --> IDLE_SILENCE: Discard buffer, reset counters
    FORCED_FLUSH --> IDLE_SILENCE: Return concatenated buffer, reset counters
```

### Key Decision: Boundary Check Unification
In earlier versions, the max-duration ceiling check (`total_speech >= max_speech_duration`) was evaluated both inside the silence handler and again outside the `if/else` block. I refactored this into a single, unified exit check and created `_transition_to_idle_and_reset_buffers()`. This guarantees that buffers are always cleanly flushed in volatile RAM without memory leaks or race conditions.

---

## 4. Subsystem 2: Pipeline Coordinator (`PipelineWorker`)

### Concurrency Topology & Thread Boundaries
To prevent the PyQt6 GUI from stuttering or dropping frames, work is strictly partitioned:
- **Thread 0 (PyQt6 Event Loop)**: Renders the HUD, handles mouse dragging, spacebar hotkeys, and paint events. Never performs blocking I/O.
- **PortAudio Stream Callback**: High-priority real-time audio thread. Quickly pushes 100ms slices into `AudioCapture.queue`.
- **PipelineWorker (Dedicated QThread)**: Ingests chunks, coordinates VAD, runs `faster-whisper` on CPU, and issues HTTP requests to the local Ollama daemon.

```mermaid
sequenceDiagram
    participant UI as PyQt6 GUI (Thread 0)
    participant Worker as PipelineWorker (QThread)
    participant Lock as threading.Lock (_state_lock)
    participant Audio as PortAudio Stream
    participant STT as faster-whisper (CPU)
    participant LLM as Ollama (HTTP)

    UI->>Worker: toggle_manual_capture()
    Worker->>Lock: Acquire _state_lock
    Worker->>Worker: is_manual_recording = True
    Worker->>Lock: Release _state_lock
    Worker-->>UI: recording_state_changed(True)

    loop Every 100ms
        Audio->>Worker: AudioCapture.get_chunk()
        Worker->>Worker: Append to manual_audio_buffer
        Worker-->>UI: audio_level(rms, True)
    end

    UI->>Worker: toggle_manual_capture() [Stop]
    Worker->>Lock: Acquire _state_lock
    Worker->>Worker: is_manual_recording = False, _flush_requested = True
    Worker->>Lock: Release _state_lock
    Worker-->>UI: recording_state_changed(False)

    Worker->>Lock: Acquire _state_lock (In run loop)
    Worker->>Worker: Pop manual_audio_buffer
    Worker->>Lock: Release _state_lock (Crucial!)

    Note over Worker,STT: Lock is released before long-running inference
    Worker-->>UI: status_changed("Transcribing...", BUSY)
    Worker->>STT: transcribe(audio_segment)
    STT-->>Worker: transcript
    Worker-->>UI: transcript_received(transcript)

    Worker-->>UI: status_changed("Analyzing...", BUSY)
    Worker->>LLM: analyze(transcript)
    LLM-->>Worker: (flaw, counter)
    Worker-->>UI: rebuttal_received(flaw, counter, latency)
    Worker-->>UI: status_changed("Ready", OK)
```

### Key Decision: Releasing `_state_lock` During Inference
A critical bug in multi-threaded audio systems is lock starvation. If `self._state_lock` were held while Whisper transcribes (300ms) or Ollama generates (1200ms), any click in the UI would freeze, and incoming PortAudio buffers would back up until PortAudio threw a buffer overflow warning.
**My decision**: Under lock, we extract the audio buffer and set `_flush_requested = False`. We then release the lock *immediately*, running STT and LLM processing completely unencumbered.

---

## 5. Subsystem 3: Hardware Audio Stream Capture (`AudioCapture`)

### Lifecycle States: `AudioCaptureState`
```mermaid
stateDiagram-v2
    [*] --> STOPPED: __init__

    STOPPED --> INITIALIZING: start()
    INITIALIZING --> STREAMING: sd.InputStream opened on selected device
    INITIALIZING --> FALLBACK_STREAMING: PortAudioError on selected -> fallback to default device
    INITIALIZING --> STOPPED: PortAudioError on fallback (Fatal)

    state STREAMING {
        [*] --> RECEIVE_BLOCK
        RECEIVE_BLOCK --> RESAMPLE: native_rate != 16000 (np.interp)
        RECEIVE_BLOCK --> QUEUE_PUSH: native_rate == 16000
        RESAMPLE --> QUEUE_PUSH
        QUEUE_PUSH --> OVERFLOW_DROP: queue.Full
        OVERFLOW_DROP --> QUEUE_PUSH: drop oldest chunk, push newest
    }

    STREAMING --> STOPPED: stop() [stream.stop(); stream.close(); stream = None]
    FALLBACK_STREAMING --> STOPPED: stop()
```

### Key Decision: Resampling in RAM via Linear Interpolation
Most consumer headsets, microphones, and virtual loopback cables (VB-Audio) run at 44.1 kHz or 48 kHz. Whisper strictly requires 16 kHz mono. Instead of introducing a heavy dependency like `sox` or `scipy.signal`, I implemented linear interpolation with `np.interp`:
```python
chunk = np.interp(
    np.linspace(0.0, 1.0, self.target_blocksize, endpoint=False),
    np.linspace(0.0, 1.0, orig_len, endpoint=False),
    chunk,
).astype(np.float32)
```
This runs in less than 0.2 milliseconds per chunk and completely eliminates pitch-shift distortion.

---

## 6. Subsystem 4: Desktop HUD Overlay (`ElenchusOverlay`)

### Rebuttal Classification: `FindingCategory`
In debate analysis, not every utterance contains a fallacy. If the opponent asks a clarifying question, pauses mid-sentence, or states a valid, coherent premise, raising a bright red alarm is bad UX.

I formalized this with `classify_debate_finding()`:
- `FindingCategory.NOTE`: Displayed with subtle graphite borders (`#212121`), muted ash text (`#9c9c9c`), and italic formatting. Used for incomplete statements or valid claims.
- `FindingCategory.FINDING`: Displayed with a red alert badge (`#ef4444`) and high-contrast chalk counter-rebuttal (`#f3f3f3`). Used for detected fallacies (Straw Man, Ad Hominem, False Equivalence, etc.).

```mermaid
stateDiagram-v2
    [*] --> PLACEHOLDER: App launch ("None detected yet")

    PLACEHOLDER --> NOTE_VIEW: classify_debate_finding() == NOTE
    PLACEHOLDER --> FINDING_VIEW: classify_debate_finding() == FINDING

    NOTE_VIEW --> FINDING_VIEW: Opponent commits logical fallacy
    FINDING_VIEW --> NOTE_VIEW: Opponent speaks valid claim or filler
```

### Window Presentation: `OverlayViewState`
The overlay supports two discrete visual modes toggled via `_toggle_collapse()`:
- `OverlayViewState.EXPANDED`: Full HUD with transcript viewer, Socratic finding card, action bar, and 30-bar Monochart meter.
- `OverlayViewState.COLLAPSED`: Ultra-compact 28px titlebar showing only the status LED, title, and topmost badge. Useful when sharing screens or during intense slide presentations.

---

## 7. Subsystem 5: Monochart Audio Visualizer (`MonochartMeter`)

### Dynamics & Psychoacoustic Smoothing
Rather than rendering noisy, jittery audio waveforms, `MonochartMeter` models a segmented LED strip with asymmetric attack and decay:
- **Instantaneous Attack**: When incoming audio energy exceeds the current meter level, the visualizer jumps immediately (`level = normalized_rms`), providing instantaneous visual feedback that speech was picked up.
- **Exponential Decay**: When the signal drops, the level decays smoothly:
  $$\text{level}_{t+1} = \text{level}_t \times 0.75 + \text{normalized} \times 0.25$$
  This prevents flickering between discrete speech syllables.

---

## 8. Subsystem 6: Speech Deduplication & Sanitization (`Transcriber`)

### Filter Pipeline Invariants
Raw Whisper output cannot be forwarded directly to an LLM without verification. The transcriber state machine enforces four sequential gates:

```mermaid
flowchart TD
    A["Raw Audio Chunk (16kHz float32)"] --> B["WhisperModel.transcribe()"]
    B --> C{"Length >= 15 chars?"}
    C -- No --> Drop1["Discard: Short utterance / noise"]
    C -- Yes --> D{"Matches Hallucination Blacklist?"}
    D -- Yes --> Drop2["Discard: Whisper hallucination (e.g. 'Thank you for watching')"]
    D -- No --> E{"Matches last_transcript?"}
    E -- Yes --> Drop3["Discard: Duplicate chunk from overlapping audio"]
    E -- No --> F["Update last_transcript & Emit Transcript"]
```

---

## 9. Subsystem 7: Ollama Daemon Resilience (`OllamaClient`)

### Self-Healing Daemon Lifecycle
Elenchus must work out of the box even if the user forgot to run `ollama serve` prior to launching the desktop application:

```mermaid
stateDiagram-v2
    [*] --> PROBE_DAEMON: GET /api/tags (timeout=1.5s)

    PROBE_DAEMON --> DAEMON_READY: Tags respond
    PROBE_DAEMON --> LOCATE_BINARY: Connection refused

    LOCATE_BINARY --> ABORT_UNINSTALLED: shutil.which("ollama") is None
    LOCATE_BINARY --> SPAWN_DAEMON: Binary found in system PATH

    SPAWN_DAEMON --> POLL_HEALTH: subprocess.Popen(["ollama", "serve"], CREATE_NO_WINDOW)

    state POLL_HEALTH {
        [*] --> ATTEMPT_1
        ATTEMPT_1 --> ATTEMPT_2
        ATTEMPT_2 --> ATTEMPT_8: 8 retries x 400ms interval
        ATTEMPT_8 --> TIMEOUT_FAIL
    }

    POLL_HEALTH --> DAEMON_READY: /api/tags succeeds
```

---

## 10. Summary & Invariant Table

| Subsystem | Invariant Guarantee |
| :--- | :--- |
| **VAD** | Buffers are guaranteed to be cleared on every completion, preventing stale speech from polluting subsequent utterances. |
| **Pipeline Lock** | `_state_lock` is strictly released during Whisper and Ollama execution, preventing UI thread deadlocks. |
| **Signal Compatibility** | All status and category enums subclass `str`, guaranteeing 100% interoperability with PyQt signals and Python `unittest`. |
| **Audio Resampling** | Input streams at 44.1/48 kHz are dynamically resampled to 16 kHz without temporary file I/O or external subshells. |
| **Prompt Safety** | All transcripts are wrapped inside strict `<opponent_statement>` boundaries to thwart prompt injection. |
| **UI Rendering** | Plain text enforcement prevents HTML/CSS injection from malicious speech audio. |
