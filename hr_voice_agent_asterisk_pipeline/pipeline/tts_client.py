"""
hr_voice_agent/asterisk/tts_client.py

Streaming Text-to-Speech (TTS) Client for Asterisk AudioSocket
=============================================================
Synthesizes speech (currently Deepgram Aura; authenticated with TTS_API_KEY) directly into
linear 16-bit PCM @ 8000 Hz, streaming frames into the AudioSocketWriterQueue.
Supports sentence-level pipelining and instant cancellation for barge-in.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import time
import urllib.parse
import wave
from typing import Optional, AsyncGenerator, Callable

import aiohttp

from audio.audiosocket import AudioSocketWriterQueue

logger = logging.getLogger("asterisk.tts")

# Sentence / clause splitting: break on punctuation (.!?;:,\n|।) to dispatch speech early
SENTENCE_SPLIT_REGEX = re.compile(r"([.!?;:\n|।]|,\s+)")


def clean_tts_text(text: str) -> str:
    """
    Strips markdown formatting, asterisks, bullet points, headers, and code tags
    so the speech engine synthesizes natural human sentences instead of reading
    symbols aloud (e.g. preventing 'star star bold star star').
    """
    if not text:
        return ""
    # Strip markdown bold & italic asterisks: **word** -> word, *word* -> word
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    t = re.sub(r"\*([^*]+)\*", r"\1", t)
    t = re.sub(r"__([^_]+)__", r"\1", t)
    t = re.sub(r"_([^_]+)_", r"\1", t)
    # Strip any remaining lone asterisks
    t = t.replace("*", "")
    # Strip markdown headers (e.g. ### Title -> Title)
    t = re.sub(r"^[#]+\s*", "", t)
    # Strip bullet point markers (- Item or • Item or + Item -> Item)
    t = re.sub(r"^[\-\•\+\>]\s*", "", t)
    # Strip markdown links: [Label](url) -> Label
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    # Strip backticks
    t = t.replace("`", "")
    # Collapse multiple whitespace
    t = re.sub(r"[ \t]+", " ", t).strip()
    if not re.search(r"[\w\u0900-\u0DFF]", t):
        return ""
    return t


class StreamingTTSClient:
    """
    Synthesizes text into 8000 Hz 16-bit linear PCM and feeds AudioSocketWriterQueue.
    """

    def __init__(
        self,
        api_key: str,
        audio_queue: AudioSocketWriterQueue,
        sample_rate: int = 8000,
        model: str = "aura-2-thalia-en",
        provider: str = "deepgram",
        voice: str = "",
        local_tts_url: Optional[str] = None,
        local_tts_speaker: Optional[str] = None,
        edge_voice: Optional[str] = None,
        edge_rate: Optional[str] = None,
    ) -> None:
        self.api_key = api_key
        self.audio_queue = audio_queue
        self.sample_rate = sample_rate
        self.model = model
        self.provider = (provider or "deepgram").strip().lower()
        self.voice = voice
        self.local_tts_url = local_tts_url or os.getenv("LOCAL_TTS_URL", "http://127.0.0.1:8005/tts/synthesize")
        self.local_tts_speaker = local_tts_speaker or os.getenv("LOCAL_TTS_SPEAKER", "female")
        self.edge_voice = edge_voice or os.getenv("EDGE_TTS_VOICE", "kn-IN-SapnaNeural")
        self.edge_rate = edge_rate or os.getenv("EDGE_TTS_RATE", "+0%")
        self.last_tts_duration_ms: float = 0.0
        self.on_first_audio_chunk: Optional[Callable[[], None]] = None

        self._session: Optional[aiohttp.ClientSession] = None
        self._current_task: Optional[asyncio.Task] = None
        self._cancelled = False

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    def _build_request(self, text: str) -> tuple[str, dict[str, str], dict]:
        """Builds (url, headers, json_payload) for the configured TTS provider."""
        if self.provider == "elevenlabs":
            voice_id = self.voice or "21m00Tcm4TlvDq8ikWAM"  # Rachel
            model_id = self.model if self.model and not self.model.startswith("aura") else "eleven_flash_v2_5"
            url = (
                f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream"
                f"?output_format=pcm_{self.sample_rate}"
            )
            headers = {
                "xi-api-key": self.api_key,
                "Content-Type": "application/json",
            }
            payload = {
                "text": text,
                "model_id": model_id,
                "voice_settings": {
                    "stability": 0.5,
                    "similarity_boost": 0.78,
                    "style": 0.25,
                    "use_speaker_boost": True,
                },
            }
            return url, headers, payload

        if self.provider == "cartesia":
            voice_id = self.voice or "ec1e269e-9ca0-402f-8a18-58e0e022355a"
            model_id = self.model.split("/")[-1] if self.model and not self.model.startswith("aura") else "sonic-3"
            url = "https://api.cartesia.ai/tts/bytes"
            headers = {
                "X-API-Key": self.api_key,
                "Cartesia-Version": "2024-11-13",
                "Content-Type": "application/json",
            }
            payload = {
                "model_id": model_id,
                "transcript": text,
                "voice": {"mode": "id", "id": voice_id},
                "output_format": {
                    "container": "raw",
                    "encoding": "pcm_s16le",
                    "sample_rate": self.sample_rate,
                },
            }
            return url, headers, payload

        # Default: Deepgram Aura / Aura-2
        params = {
            "model": self.model or "aura-2-thalia-en",
            "encoding": "linear16",
            "sample_rate": str(self.sample_rate),
            "container": "none",
        }
        url = f"https://api.deepgram.com/v1/speak?{urllib.parse.urlencode(params)}"
        headers = {
            "Authorization": f"Token {self.api_key}",
            "Content-Type": "application/json",
        }
        return url, headers, {"text": text}

    async def speak_text(self, text: str) -> None:
        """
        Synthesizes a complete text string and feeds audio frames to Asterisk.
        """
        cleaned = clean_tts_text(text)
        if not cleaned:
            return

        if self.provider in ("edge", "edge_tts", "edge-tts"):
            await self._speak_edge_tts(cleaned)
            return

        if self.provider in ("indic_tts", "indic_fastpitch", "indic_parler", "indic", "local"):
            await self._speak_indic_tts(cleaned)
            return

        self._cancelled = False
        session = await self._get_session()
        url, headers, payload = self._build_request(cleaned)

        try:
            logger.info(f"🔊 [TTS Synthesizing ({self.provider}/{self.model})]: '{cleaned[:60]}'...")
            self._current_task = asyncio.current_task()
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    logger.error(f"❌ [TTS Error] Status {resp.status}: {body}")
                    return

                # Stream audio chunks as they arrive
                is_first = True
                async for chunk in resp.content.iter_chunked(1024):
                    if self._cancelled:
                        break
                    # Defensively strip WAV RIFF container header if present
                    if is_first:
                        is_first = False
                        if chunk.startswith(b"RIFF") and len(chunk) >= 44:
                            chunk = chunk[44:]
                    if chunk:
                        self.audio_queue.enqueue_pcm(chunk)

                if not self._cancelled:
                    self.audio_queue.flush()

        except asyncio.CancelledError:
            self._cancelled = True
        except Exception as e:
            logger.error(f"❌ [TTS Exception]: {e}")
        finally:
            self._current_task = None

    async def _speak_edge_tts(self, text: str) -> None:
        """Synthesizes text via Microsoft Edge TTS and decodes MP3 -> 8kHz 16-bit mono PCM."""
        import edge_tts

        self._cancelled = False
        voice = self.edge_voice or self.voice or "kn-IN-SapnaNeural"
        rate = self.edge_rate or "+0%"

        try:
            t0_tts = time.perf_counter()
            logger.info(f"🔊 [Edge TTS Synthesizing ({voice})]: '{text[:60]}'...")
            self._current_task = asyncio.current_task()

            communicate = edge_tts.Communicate(text, voice=voice, rate=rate)
            mp3_buf = bytearray()
            async for chunk in communicate.stream():
                if self._cancelled:
                    return
                if chunk.get("type") == "audio":
                    mp3_buf.extend(chunk["data"])

            if not mp3_buf or self._cancelled:
                return

            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "mp3",
                "-i",
                "pipe:0",
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "-ac",
                "1",
                "-ar",
                str(self.sample_rate),
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            pcm_data, stderr_data = await proc.communicate(bytes(mp3_buf))
            if proc.returncode != 0:
                logger.error(f"❌ [Edge TTS ffmpeg error]: {stderr_data.decode(errors='ignore')}")
                return

            if not pcm_data or self._cancelled:
                return

            tts_elapsed_ms = (time.perf_counter() - t0_tts) * 1000.0
            self.last_tts_duration_ms = tts_elapsed_ms
            logger.info(
                f"🔊 [Edge TTS Synthesized in {tts_elapsed_ms:.1f}ms ({voice})]: {len(pcm_data)} bytes"
            )

            if self.on_first_audio_chunk is not None:
                try:
                    self.on_first_audio_chunk()
                except Exception:
                    pass

            chunk_size = int(self.sample_rate * 2 * 0.02)  # 320 bytes @ 8kHz 16-bit
            for i in range(0, len(pcm_data), chunk_size):
                if self._cancelled:
                    break
                self.audio_queue.enqueue_pcm(pcm_data[i : i + chunk_size])

            if not self._cancelled:
                self.audio_queue.flush()

        except asyncio.CancelledError:
            self._cancelled = True
        except Exception as e:
            logger.error(f"❌ [Edge TTS Exception]: {e}")
        finally:
            self._current_task = None

    async def _speak_indic_tts(self, text: str) -> None:
        """Synthesizes text via the local Indic-TTS server into 8000 Hz 16-bit PCM."""
        self._cancelled = False
        session = await self._get_session()
        payload = {
            "text": text,
            "sample_rate": self.sample_rate,
        }
        if self.local_tts_speaker:
            payload["speaker"] = self.local_tts_speaker

        try:
            t0_tts = time.perf_counter()
            logger.info(f"🔊 [Indic-TTS Synthesizing]: '{text[:60]}'...")
            self._current_task = asyncio.current_task()
            async with session.post(
                self.local_tts_url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.error(f"❌ [Indic-TTS Error] Status {resp.status}: {body}")
                    return

                pcm_data = await resp.read()
                if not pcm_data or self._cancelled:
                    return

                tts_elapsed_ms = (time.perf_counter() - t0_tts) * 1000.0
                self.last_tts_duration_ms = tts_elapsed_ms
                logger.info(
                    f"🔊 [Indic-TTS Synthesized in {tts_elapsed_ms:.1f}ms]: {len(pcm_data)} bytes"
                )

                if self.on_first_audio_chunk is not None:
                    try:
                        self.on_first_audio_chunk()
                    except Exception:
                        pass

                chunk_size = int(self.sample_rate * 2 * 0.02)  # 320 bytes @ 8kHz 16-bit
                for i in range(0, len(pcm_data), chunk_size):
                    if self._cancelled:
                        break
                    self.audio_queue.enqueue_pcm(pcm_data[i : i + chunk_size])

                if not self._cancelled:
                    self.audio_queue.flush()

        except asyncio.CancelledError:
            self._cancelled = True
        except Exception as e:
            logger.error(f"❌ [IndicParler TTS Exception]: {e}")
        finally:
            self._current_task = None

    async def speak_stream(self, token_generator: AsyncGenerator[str, None]) -> None:
        """
        Consumes streaming LLM tokens, groups into natural clause chunks,
        and streams synthesized audio in real time.
        """
        self._cancelled = False
        buffer = ""

        async for token in token_generator:
            if self._cancelled:
                break
            buffer += token

            # Split on sentence/clause boundaries (.!?;:\n)
            while True:
                parts = SENTENCE_SPLIT_REGEX.split(buffer, maxsplit=1)
                # If matched, parts is: [text_before, delimiter, text_after]
                if len(parts) >= 3:
                    to_speak = (parts[0] + parts[1]).strip()
                    buffer = parts[2]
                    if to_speak and not self._cancelled:
                        await self.speak_text(to_speak)
                else:
                    break

        # Synthesize any trailing text in buffer
        if buffer.strip() and not self._cancelled:
            await self.speak_text(buffer.strip())

    def interrupt(self) -> None:
        """
        Barge-in: Cancels ongoing synthesis and purges outbound audio queue immediately.
        """
        self._cancelled = True
        if self._current_task and not self._current_task.done():
            self._current_task.cancel()
        self.audio_queue.interrupt()

    async def wait_for_playout(self, timeout: Optional[float] = None) -> bool:
        """Waits until all queued audio has finished playing to Asterisk."""
        return await self.audio_queue.wait_for_playout(timeout)

    async def close(self) -> None:
        """Cleans up session."""
        self.interrupt()
        if self._session and not self._session.closed:
            await self._session.close()
