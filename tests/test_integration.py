"""Integration test verifying end-to-end transcription and live Ollama inference.

Developer Architectural Note:
This file is reserved for end-to-end environment verification.
1. `test_transcriber_cpu_int8` verifies faster-whisper INT8 weight loading on local CPU
   using a synthetic silence waveform.
2. `test_ollama_reasoning_integration` tests live inference against a running local Ollama
   daemon (if present). If Ollama is offline or running in an airgapped / CI sandbox without
   local sockets, it gracefully skips rather than failing with false-negative errors.
   Comprehensive mock behavior is tested deterministically in `tests/test_behavioral.py`.
"""

import time
import unittest

import numpy as np

from config import Config
from core.llm_client import OllamaClient, _http_json
from core.transcriber import Transcriber


class TestIntegration(unittest.TestCase):
    def test_transcriber_cpu_int8(self):
        """Verify faster-whisper initializes on CPU and processes an audio slice."""
        config = Config()
        transcriber = Transcriber(config)
        self.assertIsNotNone(transcriber.model)

        # Transcribe 1.0 second of silence -> should return None (filtered)
        silence = np.zeros(16000, dtype=np.float32)
        res = transcriber.transcribe(silence)
        self.assertIsNone(res)

    def test_ollama_reasoning_integration(self):
        """Verify Ollama debate reasoning against live service if available on localhost."""
        config = Config()

        # Check if live Ollama daemon is reachable
        try:
            _http_json(f"{config.ollama_url.rstrip('/')}/api/tags", timeout=1.0)
        except Exception as connection_error:
            self.skipTest(
                f"Live Ollama daemon not reachable on {config.ollama_url} ({connection_error}). "
                "Skipping live inference test (tested hermetically in test_behavioral.py)."
            )

        client = OllamaClient(config)
        self.assertTrue(len(client.model) > 0)
        client.warmup()

        statement = "We should ban all renewable energy because solar panels produce toxic waste when discarded."
        start_time = time.monotonic()
        flaw, counter = client.analyze(statement)
        elapsed_seconds = time.monotonic() - start_time

        print(f"\n[Live Ollama Integration] Time: {elapsed_seconds:.2f}s | Flaw: {flaw}")
        self.assertTrue(len(flaw) > 0)
        self.assertTrue(len(counter) > 0)
        self.assertNotEqual(flaw, "Ollama Offline")


if __name__ == "__main__":
    unittest.main()
