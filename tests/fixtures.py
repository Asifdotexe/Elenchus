"""Deterministic synthetic audio fixtures and hermetic mock servers for Elenchus tests.

Developer Architectural Note:
To ensure our test suite validates actual physical and network behavior without
flakiness or environment permission errors, I designed this module to provide:
1. Mathematical audio waveform generators (pure sine waves, speech bursts, silence)
   with sample-accurate timing and arbitrary sample rates.
2. An in-memory mock transport (`MockOllamaTransport`) that intercepts `urllib.request.urlopen`.
   In restricted execution environments (like Windows sandbox or airgapped CI runners),
   binding or connecting to raw TCP sockets can be blocked with `WinError 10013` (WSAEACCES).
   By mocking at the `urllib.request.urlopen` boundary, we exercise full request construction,
   JSON serialization, boundary defense checks, and timeout handling with 100% determinism
   and zero TCP socket dependencies.
"""

import io
import json
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import patch

import numpy as np


def generate_synthetic_tone(
    frequency_hz: float = 440.0,
    duration_seconds: float = 0.1,
    sample_rate: int = 16000,
    amplitude: float = 0.05,
) -> np.ndarray:
    """Generate a pure mathematical sine tone as a float32 array.

    :param frequency_hz: Audio pitch in Hertz (e.g. 440Hz for standard concert A).
    :param duration_seconds: Length of the generated tone in seconds.
    :param sample_rate: Sample rate in Hz (e.g. 16000 or 48000).
    :param amplitude: Peak amplitude normalized between 0.0 and 1.0.
    :return: 1D float32 numpy array.
    """
    total_samples = int(duration_seconds * sample_rate)
    time_steps = np.linspace(0.0, duration_seconds, total_samples, endpoint=False)
    waveform = (amplitude * np.sin(2.0 * np.pi * frequency_hz * time_steps)).astype(np.float32)
    return waveform


def generate_speech_burst_sequence(
    speech_duration_seconds: float = 0.8,
    silence_duration_seconds: float = 0.8,
    sample_rate: int = 16000,
    speech_rms_amplitude: float = 0.05,
) -> tuple[list[np.ndarray], list[np.ndarray]]:
    """Generate discrete 100ms chunks of active speech followed by trailing silence.

    :param speech_duration_seconds: Total duration of simulated voice.
    :param silence_duration_seconds: Total duration of subsequent silence.
    :param sample_rate: Sample rate in Hz.
    :param speech_rms_amplitude: Energy level of speech chunks.
    :return: Tuple of (speech_chunks_list, silence_chunks_list).
    """
    chunk_samples = int(sample_rate * 0.1)  # 100ms chunk
    speech_chunks_count = int(speech_duration_seconds / 0.1)
    silence_chunks_count = int(silence_duration_seconds / 0.1)

    speech_chunks = [
        generate_synthetic_tone(
            frequency_hz=300.0,
            duration_seconds=0.1,
            sample_rate=sample_rate,
            amplitude=speech_rms_amplitude,
        )
    ] * speech_chunks_count
    silence_chunks = [np.zeros(chunk_samples, dtype=np.float32)] * silence_chunks_count

    return speech_chunks, silence_chunks


class MockOllamaTransport:
    """In-memory mock transport for Ollama HTTP requests to avoid TCP socket sandbox restrictions."""

    def __init__(self, target_model: str = "qwen2.5-coder:3b"):
        self.target_model = target_model
        self.recorded_requests: list[dict[str, Any]] = []
        self.simulate_http_500: bool = False
        self.simulate_timeout: bool = False
        self.custom_llm_response_text: str = (
            "• Flaw: Straw Man Argument\n• Counter: The proposal only expanded public options."
        )
        self._patcher = None

    def start(self) -> "MockOllamaTransport":
        """Install urlopen patch."""
        outer = self

        def fake_urlopen(req: urllib.request.Request, timeout: float = 10.0) -> io.BytesIO:
            if outer.simulate_timeout:
                raise TimeoutError("Simulated Ollama socket timeout")

            if outer.simulate_http_500:
                raise urllib.error.URLError("HTTP Error 500: Internal Server Error")

            url = req.full_url if hasattr(req, "full_url") else str(req)

            if "/api/tags" in url:
                payload = {
                    "models": [
                        {"name": outer.target_model},
                        {"name": "llama3:latest"},
                    ]
                }
                return io.BytesIO(json.dumps(payload).encode("utf-8"))

            if "/api/generate" in url:
                if req.data:
                    request_json = json.loads(req.data.decode("utf-8"))
                    outer.recorded_requests.append(request_json)

                payload = {
                    "model": outer.target_model,
                    "response": outer.custom_llm_response_text,
                    "done": True,
                }
                return io.BytesIO(json.dumps(payload).encode("utf-8"))

            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        self._patcher = patch("urllib.request.urlopen", side_effect=fake_urlopen)
        self._patcher.start()
        return self

    def stop(self) -> None:
        """Remove urlopen patch."""
        if self._patcher is not None:
            self._patcher.stop()
            self._patcher = None

    def __enter__(self) -> "MockOllamaTransport":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
