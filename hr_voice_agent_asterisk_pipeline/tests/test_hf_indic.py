"""
tests/test_hf_indic.py

Offline tests for the local Hugging Face provider (no GPU / no model download needed):
the heavy model calls in asterisk.hf_engines are replaced with fakes, so this verifies
the *integration* (VAD -> endpointing -> callback, TTS -> 8 kHz 20 ms frames, barge-in).

Run:  python tests/test_hf_indic.py     (or: pytest tests/test_hf_indic.py)
"""
import asyncio
import sys
import types
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:  # tts_client imports aiohttp at module level; not needed for these tests
    import aiohttp  # noqa: F401
except ImportError:
    sys.modules["aiohttp"] = types.ModuleType("aiohttp")

from asterisk import hf_engines  # noqa: E402
from asterisk.hf_stt import HFIndicConformerSTT  # noqa: E402
from asterisk.tts_client import StreamingTTSClient  # noqa: E402


def _frame(amp: int, n: int = 160) -> bytes:
    """20 ms of 8 kHz audio (160 samples)."""
    t = np.arange(n)
    return (amp * np.sin(2 * np.pi * 300 * t / 8000)).astype(np.int16).tobytes()


def test_provider_helpers():
    assert hf_engines.is_hf_provider("hf_indic")
    assert hf_engines.is_hf_provider(" HuggingFace ")
    assert not hf_engines.is_hf_provider("sarvam")
    assert hf_engines.short_lang("ta-IN") == "ta"
    assert hf_engines.short_lang("KN") == "kn"


async def _stt_flow():
    seen_final, started = [], []
    decoded_lengths = []

    def fake_transcribe(path, lang):
        import wave
        with wave.open(path, "rb") as wf:
            assert wf.getframerate() == 16000 and wf.getnchannels() == 1
            decoded_lengths.append(wf.getnframes() / 16000)
        return f"வணக்கம் ({lang})"

    hf_engines.get_stt_model = lambda lang: object()
    hf_engines.transcribe_wav_file = fake_transcribe

    stt = HFIndicConformerSTT(
        sample_rate=8000, language="ta-IN", endpointing_ms=400,
        on_speech_started=lambda: started.append(1),
        on_speech_final=lambda t: seen_final.append(t),
    )
    await stt.start()
    for _ in range(25):                      # 0.5 s silence before the call starts
        await stt.send_audio(_frame(0))
    for _ in range(50):                      # 1.0 s of speech
        await stt.send_audio(_frame(4000))
    for _ in range(30):                      # 0.6 s of silence -> endpoint
        await stt.send_audio(_frame(0))
    await asyncio.sleep(0.3)                 # let the executor finish
    await stt.close()

    assert started, "speech-start callback never fired"
    assert seen_final == ["வணக்கம் (ta)"], seen_final
    # 1.0 s speech + ~0.3 s pre-roll + ~0.4 s trailing silence => roughly 1.3-1.9 s decoded
    assert 1.0 < decoded_lengths[0] < 2.3, decoded_lengths


def test_stt_vad_endpointing_and_16k_wav():
    asyncio.run(_stt_flow())


class _FakeQueue:
    def __init__(self):
        self.frames, self.flushed, self.interrupted = [], 0, False

    def enqueue_pcm(self, b): self.frames.append(b)
    def flush(self): self.flushed += 1
    def interrupt(self): self.interrupted = True
    async def wait_for_playout(self, timeout=None): return True


async def _tts_flow():
    def fake_synth(text, speaker, pace="moderate"):
        sr = 44100
        t = np.arange(int(sr * 0.5)) / sr
        return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), sr

    hf_engines.synthesize_blocking = fake_synth
    q = _FakeQueue()
    tts = StreamingTTSClient(
        api_key="", audio_queue=q, sample_rate=8000, provider="hf_indic",
        multi_tts_language_code="ta-IN",
    )
    first = []
    tts.on_first_audio_chunk = lambda: first.append(1)
    await tts.speak_text("வணக்கம். நான் உங்களுக்கு எப்படி உதவ முடியும்?")

    assert first, "on_first_audio_chunk not fired"
    assert q.flushed >= 1
    assert all(len(f) <= 320 for f in q.frames)              # <= 20 ms @ 8 kHz 16-bit
    total_s = sum(len(f) for f in q.frames) / (8000 * 2)
    assert 0.45 < total_s < 1.2, total_s                      # ~0.5 s per chunk, 1-2 chunks

    # barge-in: cancelled flag stops further output
    q2 = _FakeQueue()
    tts2 = StreamingTTSClient(api_key="", audio_queue=q2, sample_rate=8000, provider="hf_indic")
    tts2.interrupt()
    assert q2.interrupted


def test_tts_resample_and_framing():
    asyncio.run(_tts_flow())


if __name__ == "__main__":
    test_provider_helpers()
    test_stt_vad_endpointing_and_16k_wav()
    test_tts_resample_and_framing()
    print("✅ all HF provider offline tests passed")
