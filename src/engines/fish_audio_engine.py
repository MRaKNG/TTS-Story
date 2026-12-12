"""Fish Audio synthesis through the native API or OpenRouter."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import re
import time
import wave
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from threading import Condition, Lock
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import numpy as np
import requests
import soundfile as sf
from pydub import AudioSegment

from ..audio_effects import VoiceFXSettings
from .base import EngineCapabilities, TtsEngineBase
from .cloud_audio import CloudAudioError, apply_wav_effects, audio_bytes_to_wav


DEFAULT_FISH_AUDIO_BASE_URL = "https://api.fish.audio"
DEFAULT_FISH_AUDIO_MODEL = "s3-pro-free"
FISH_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
FISH_AUDIO_MODELS = ("s3-pro-free", "s3-pro", "drama-3", "s2.1-pro", "s2-pro", "s1")
FISH_OPENROUTER_MODELS = {
    "s3-pro-free": "fish-audio/s3-pro:free",
    **{model: f"fish-audio/{model}" for model in ("drama-3", "s2.1-pro", "s2-pro", "s1")},
}
FREE_MODELS = {DEFAULT_FISH_AUDIO_MODEL, "s2.1-pro-free"}
FORMATS = {"wav": "audio/wav", "mp3": "audio/mpeg", "opus": "audio/ogg", "pcm": "application/octet-stream"}

FISH_AUDIO_DEFAULTS = {
    "fish_audio_provider": "native",
    "fish_audio_api_key": "",
    "fish_audio_openrouter_api_key": "",
    "fish_audio_base_url": DEFAULT_FISH_AUDIO_BASE_URL,
    "fish_audio_model": DEFAULT_FISH_AUDIO_MODEL,
    "fish_audio_format": "wav",
    "fish_audio_speed": 1.0,
    "fish_audio_max_parallel": 1,
    "fish_audio_timeout": 120,
    "fish_audio_max_retries": 2,
    "fish_audio_free_only": True,
    "fish_audio_paid_model_ack": "",
    "fish_audio_default_voice": "",
}

# Local guardrails. The service can impose smaller account/model limits.
MAX_TEXT_BYTES = 16_000
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
PCM_SAMPLE_RATE = 24000
REFERENCE_CONVERSION_FORMATS = {".m4a", ".ogg"}
REFERENCE_FORMATS = {".wav", ".mp3", ".flac"} | REFERENCE_CONVERSION_FORMATS

logger = logging.getLogger(__name__)
_CUE_ALIASES = {
    "whisper": "whispering", "шёпот": "whispering", "шепот": "whispering",
    "шёпотом": "whispering", "шепотом": "whispering",
    "shout": "shouting", "scream": "shouting", "screaming": "shouting",
    "крик": "shouting", "кричит": "shouting",
    "laugh": "laughing", "laughter": "laughing", "смех": "laughing", "смеётся": "laughing",
    "fear": "scared", "fearful": "scared", "страх": "scared",
    "anger": "angry", "гнев": "angry", "злость": "angry",
    "sadness": "sad", "печаль": "sad", "грусть": "sad",
    "sarcasm": "sarcastic", "сарказм": "sarcastic",
    "surprise": "surprised", "удивление": "surprised",
    "calm": "calm narration", "neutral": "calm narration",
    "спокойно": "calm narration", "спокойное повествование": "calm narration",
}
_S1_CUES = set(_CUE_ALIASES.values()) - {"calm narration"}
_S1_CUES.update(("happy", "excited", "worried", "confident", "relaxed", "sighing", "chuckling"))
_SPOKEN_BRACKETS = str.maketrans("[]<>", "⟦⟧‹›")


class FishAudioError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class FishAudioLimit(FishAudioError):
    """The queue can resume after the account limit has cleared."""


class _RequestGate:
    """Share in-flight counts and cooldowns across jobs, previews and engine reloads."""

    def __init__(self):
        self.condition = Condition()
        self.active = 0
        self.retry_at = 0.0
        self.limit: Optional[tuple[str, int]] = None

    def acquire(self, max_parallel, check_stop):
        with self.condition:
            while True:
                check_stop()
                if self.limit and time.monotonic() < self.retry_at:
                    raise FishAudioLimit(*self.limit)
                if self.active < max_parallel:
                    self.active += 1
                    return
                self.condition.wait(0.25)

    def release(self, limit=None, cooldown=0):
        with self.condition:
            self.active -= 1
            if limit:
                self.limit = (str(limit), limit.status)
                self.retry_at = max(self.retry_at, time.monotonic() + cooldown)
            self.condition.notify_all()


_gate_lock = Lock()
_gates: dict[tuple[str, bytes], _RequestGate] = {}


def fish_audio_root(base_url):
    value = str(base_url or DEFAULT_FISH_AUDIO_BASE_URL).strip().rstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise FishAudioError("Fish Audio Base URL is invalid.") from None
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or any(char.isspace() for char in value)
            or (parts.scheme != "https" and not (parts.scheme == "http" and local))):
        raise FishAudioError("Use an HTTPS Fish Audio Base URL, or HTTP on localhost.")
    path = parts.path
    for suffix in ("/v1/tts", "/v1"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    if port is not None and (parts.scheme, port) not in {("https", 443), ("http", 80)}:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, path, "", ""))


def validate_fish_audio_model(model, free_only, acknowledged, provider="native"):
    if provider not in ("native", "openrouter"):
        raise FishAudioError("Choose Fish Audio API or OpenRouter.")
    model = str(model or DEFAULT_FISH_AUDIO_MODEL).strip()
    if model == "s2.1-pro-free":
        model = DEFAULT_FISH_AUDIO_MODEL
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", model):
        raise FishAudioError("Enter a valid Fish Audio model ID.")
    if provider == "openrouter" and model not in FISH_OPENROUTER_MODELS:
        raise FishAudioError("Choose a Fish Audio model available on OpenRouter.")
    if model not in FREE_MODELS:
        if free_only:
            raise FishAudioError("Fish Audio Free Only permits only the documented free model.")
        confirmation = f"openrouter:{model}" if provider == "openrouter" else model
        if acknowledged != confirmation:
            raise FishAudioError("Confirm possible API charges for the selected Fish Audio model in Settings.")
    return model


def _number(value, fallback, lower, upper):
    try:
        value = float(value)
    except (ValueError, TypeError):
        value = fallback
    return min(upper, max(lower, value if math.isfinite(value) else fallback))


def _direct_text(text, direction, model):
    # The manuscript parser extracts cues separately. Keep Fish's control syntax
    # confined to that field so literal brackets in book text remain literal.
    text = text.translate(_SPOKEN_BRACKETS)
    cue = " ".join(str(direction or "").split()).strip("[]() ")
    if not cue or len(cue) > 160 or any(char in cue for char in "[]<>()"):
        return text
    cue = _CUE_ALIASES.get(cue.rstrip(".!?").casefold(), cue)
    if model == "s1":
        return f"({cue}) {text}" if cue in _S1_CUES else text
    if model in FISH_AUDIO_MODELS or model in FREE_MODELS:
        return f"[{cue}] {text}"
    return text


def _retry_after(headers, fallback):
    value = headers.get("Retry-After")
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return fallback
        return max(0.0, delay) if math.isfinite(delay) else fallback
    return fallback


def _check_audio(wav):
    with sf.SoundFile(io.BytesIO(wav)) as decoded:
        samples = decoded.read(dtype="float32")
        if len(samples) != decoded.frames or not np.any(samples):
            raise CloudAudioError("Fish Audio returned no audible speech.")


@lru_cache(maxsize=8)
def _wav_reference(path, revision):
    """Reuse the conversion while the imported sample's size and mtime match."""
    try:
        # Decode at most one second beyond the request cap. Oversized clips
        # are rejected below instead of sending audio that ends mid-transcript.
        duration = MAX_REFERENCE_BYTES / (PCM_SAMPLE_RATE * 2) + 1
        segment = AudioSegment.from_file(path, duration=duration)
        segment = segment.set_channels(1).set_frame_rate(PCM_SAMPLE_RATE).set_sample_width(2)
        return segment.export(io.BytesIO(), format="wav").getvalue()
    except Exception:
        raise FishAudioError("Could not decode the Fish Audio reference. Check FFmpeg or import a WAV sample.") from None


class FishAudioEngine(TtsEngineBase):
    name = "fish_audio"
    capabilities = EngineCapabilities(True, True, None)

    def __init__(self, config, *, prompt_dir, transcript_lookup, request_func=None, sleep_func=time.sleep):
        super().__init__(device="cloud")
        settings = {**FISH_AUDIO_DEFAULTS, **config}
        self.provider = settings["fish_audio_provider"]
        self.openrouter = self.provider == "openrouter"
        self.service = "Fish Audio via OpenRouter" if self.openrouter else "Fish Audio"
        self.model = validate_fish_audio_model(
            settings["fish_audio_model"], settings["fish_audio_free_only"] is not False,
            settings["fish_audio_paid_model_ack"], self.provider,
        )
        self.root = FISH_OPENROUTER_BASE_URL if self.openrouter else fish_audio_root(settings["fish_audio_base_url"])
        key_field = "fish_audio_openrouter_api_key" if self.openrouter else "fish_audio_api_key"
        self.api_key = str(settings[key_field] or "").strip()
        if not self.api_key:
            raise FishAudioError(f"Set the {'OpenRouter' if self.openrouter else 'Fish Audio'} API key in Settings.")
        self.format = "mp3" if self.openrouter else settings["fish_audio_format"]
        if self.format not in FORMATS:
            raise FishAudioError("Choose WAV, MP3, Opus or PCM for Fish Audio.")
        self.default_voice = str(settings["fish_audio_default_voice"] or "").strip()
        self.speed = _number(settings["fish_audio_speed"], 1.0, 0.5, 2.0)
        self.max_parallel = int(_number(settings["fish_audio_max_parallel"], 1, 1, 8))
        self.timeout = int(_number(settings["fish_audio_timeout"], 120, 10, 600))
        self.retries = int(_number(settings["fish_audio_max_retries"], 2, 0, 8))
        self.prompt_dir = Path(prompt_dir)
        self._transcript_lookup = transcript_lookup
        self._request = request_func or requests.request
        self._sleep = sleep_func
        key = (self.root, hashlib.sha256(self.api_key.encode()).digest())
        with _gate_lock:
            self._gate = _gates.setdefault(key, _RequestGate())

    @property
    def sample_rate(self):
        return 44100

    def cleanup(self):
        """The REST adapter keeps no local model resources."""

    def check_connection(self):
        """Verify authentication without generating audio or exposing key metadata."""
        self._call("GET", "/key" if self.openrouter else "/apikey/self", max_bytes=32_768)

    def _voice_fields(self, assignment, *, include_audio):
        source = (assignment.get("extra") or {}).get("fish_audio_source")
        prompt = assignment.get("audio_prompt_path") if source != "id" else None
        if not prompt:
            if source == "sample":
                raise FishAudioError("Select a reference recording in Voice Prompts.")
            voice = str(assignment.get("voice") or self.default_voice).strip()
            if voice and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", voice):
                raise FishAudioError("Enter the Fish Audio Voice ID from the selected voice's profile.")
            return {"reference_id": voice} if voice else {}
        if not isinstance(prompt, str) or Path(prompt).name != prompt or "/" in prompt or "\\" in prompt:
            raise FishAudioError("Select the reference from the TTS-Story Voice Prompts library.")
        path = self.prompt_dir / prompt
        try:
            suffix = path.suffix.lower()
            if path.resolve().parent != self.prompt_dir.resolve() or suffix not in REFERENCE_FORMATS:
                raise FishAudioError("Select a supported recording from the Voice Prompts library.")
            revision = path.stat()
            if revision.st_size > MAX_REFERENCE_BYTES:
                raise FishAudioError("Fish Audio reference audio must be at most 8 MiB.")
            convert = suffix in REFERENCE_CONVERSION_FORMATS or (self.openrouter and suffix == ".flac")
            if include_audio and convert:
                audio = _wav_reference(path, (revision.st_mtime_ns, revision.st_size))
            else:
                with path.open("rb") as handle:
                    audio = handle.read(MAX_REFERENCE_BYTES + 1) if include_audio else handle.read(1)
        except OSError:
            raise FishAudioError("The reference audio is missing or unreadable. Select it again in Voice Prompts.") from None
        if not audio or len(audio) > MAX_REFERENCE_BYTES:
            raise FishAudioError("Fish Audio reference audio must be nonempty and at most 8 MiB.")
        transcript = str(self._transcript_lookup(path) or (assignment.get("extra") or {}).get("prompt_text") or "").strip()
        if not transcript:
            raise FishAudioError(f"Add an exact transcript for {path.name} in Voice Prompts before using Fish Audio.")
        if not include_audio:
            return {}
        if self.openrouter:
            mime = "audio/mpeg" if suffix == ".mp3" else "audio/wav"
            encoded = base64.b64encode(audio).decode("ascii")
            return {"input_references": [
                {"type": "input_audio", "input_audio": {"data": f"data:{mime};base64,{encoded}"}},
                {"type": "text", "text": transcript},
            ]}
        return {"references": [{"audio": audio, "text": transcript}]}

    def validate_voice(self, assignment):
        self._voice_fields(assignment, include_audio=False)

    def _payload(self, text, assignment, direction, speed):
        text = str(text or "").strip()
        if not text:
            raise FishAudioError("Fish Audio requires text to speak.")
        extra = assignment.get("extra") or {}
        text = _direct_text(text, direction or extra.get("delivery_instruction"), self.model)
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise FishAudioError("The Fish Audio text exceeds the local request limit. Shorten the passage.")
        pace = _number(assignment.get("speed"), _number(speed, 1.0, 0.5, 2.0), 0.5, 2.0)
        pace = _number(self.speed * pace, 1.0, 0.5, 2.0)
        voice_fields = self._voice_fields(assignment, include_audio=True)
        if self.openrouter:
            if "reference_id" in voice_fields:
                voice_fields = {"voice": voice_fields["reference_id"]}
            return {
                "model": FISH_OPENROUTER_MODELS[self.model], "input": text, "response_format": self.format,
                "speed": pace, "provider": {"only": ["fish-audio"]},
                **voice_fields,
            }
        payload = {
            "text": text, "format": self.format, "latency": "normal",
            "prosody": {"speed": pace},
            **voice_fields,
        }
        if self.format == "pcm":
            payload["sample_rate"] = PCM_SAMPLE_RATE
        return payload

    def _synthesize(self, payload, fx_payload, check_stop):
        if self.openrouter:
            raw = self._call("POST", "/audio/speech", headers={"Accept": FORMATS[self.format]},
                             check_stop=check_stop, json=payload)
        else:
            raw = self._request_native_speech(payload, check_stop)
        try:
            input_format = "ogg" if self.format == "opus" else self.format
            if self.format == "pcm":
                if not raw or len(raw) % 2:
                    raise CloudAudioError("Fish Audio returned invalid 16-bit PCM.")
                buffer = io.BytesIO()
                with wave.open(buffer, "wb") as writer:
                    writer.setparams((1, 2, PCM_SAMPLE_RATE, 0, "NONE", "not compressed"))
                    writer.writeframes(raw)
                raw = buffer.getvalue()
                input_format = "wav"
            wav = audio_bytes_to_wav(raw, input_format=input_format)
            _check_audio(wav)
            original = VoiceFXSettings.from_payload(fx_payload)
            if original:
                wav = apply_wav_effects(wav, VoiceFXSettings(
                    pitch_semitones=original.pitch_semitones, tone=original.tone, speed=1.0,
                ))
            return wav
        except (CloudAudioError, RuntimeError, ValueError):
            raise FishAudioError(f"{self.service} returned empty or unreadable audio, or the selected audio effects failed.") from None

    def _request_native_speech(self, payload, check_stop):
        headers = {"model": self.model, "Accept": FORMATS[self.format]}
        if "references" not in payload:
            return self._call("POST", "/v1/tts", headers=headers, check_stop=check_stop, json=payload)
        import msgpack
        # The API's JSON encoding cannot represent raw inline audio.
        headers["Content-Type"] = "application/msgpack"
        return self._call("POST", "/v1/tts", headers=headers, check_stop=check_stop,
                          data=msgpack.packb(payload, use_bin_type=True))

    def _call(self, method, path, *, headers=None, check_stop=lambda: None, max_bytes=MAX_RESPONSE_BYTES, **kwargs):
        headers = {"Authorization": f"Bearer {self.api_key}", **(headers or {})}
        for attempt in range(self.retries + 1):
            self._gate.acquire(self.max_parallel, check_stop)
            delay = min(2 ** attempt, 30)
            limit = None
            try:
                with self._request(
                    method, f"{self.root}{path}", timeout=(min(10, self.timeout), self.timeout),
                    headers=headers, allow_redirects=False, stream=True, **kwargs,
                ) as response:
                    status = response.status_code
                    if 200 <= status < 300:
                        content = bytearray()
                        for block in response.iter_content(chunk_size=65536):
                            content.extend(block)
                            if len(content) > max_bytes:
                                raise FishAudioError("The Fish Audio response exceeds the local size limit.")
                            if method == "POST" and content:
                                # Once audio has arrived, let this request complete so it can be saved.
                                continue
                            check_stop()
                        return bytes(content)
                    delay = _retry_after(response.headers, delay)
                    if status == 402 or (status == 429 and (attempt == self.retries or delay > 30)):
                        limit = FishAudioLimit(
                            f"{self.service} limit (429). Wait for the rate or free quota to reset, then resume."
                            if status == 429 else
                            f"{self.service} quota, API credit or key spending limit (402). Check your account, then resume.",
                            status,
                        )
                        raise limit
                    messages = {
                        400: f"{self.service} rejected the request (400). Check the model, voice ID and reference audio/transcript.",
                        401: f"{self.service} rejected the API key (401).",
                        403: f"{self.service} denied access to the selected model, voice or API scope (403).",
                        404: f"{self.service} endpoint, model or voice was not found (404).",
                        413: f"{self.service} request is too large (413). Shorten the text or the voice sample.",
                        422: f"{self.service} could not validate the request (422). Check the selected model and audio format.",
                    }
                    error = FishAudioError(messages.get(status, f"Fish Audio request failed (HTTP {status})."), status)
                    if status not in {408, 429} and not 500 <= status < 600:
                        raise error
            except requests.RequestException as exc:
                error = FishAudioError(
                    "The Fish Audio request timed out." if isinstance(exc, requests.Timeout)
                    else "The network request to Fish Audio failed."
                )
            finally:
                self._gate.release(limit, max(2, delay))
            if attempt == self.retries:
                raise error from None
            logger.info("Fish Audio: %s Retrying in %.1f seconds (attempt %d/%d).",
                        error, min(delay, 30), attempt + 1, self.retries)
            remaining = min(delay, 30)
            while remaining > 0:
                check_stop()
                interval = min(remaining, 0.25)
                self._sleep(interval)
                remaining -= interval
        raise AssertionError("Fish Audio retry loop exhausted without a result")

    def generate_audio(self, text, voice=None, lang_code=None, speed=1.0, sample_rate=None,
                       fx_settings=None, voice_options=None, audio_prompt_path=None):
        assignment = {"voice": voice, "audio_prompt_path": audio_prompt_path, "extra": voice_options or {}}
        fx = None
        if fx_settings:
            fx = {"enabled": True, "pitch": fx_settings.pitch_semitones, "tone": fx_settings.tone}
        return self._synthesize(self._payload(text, assignment, None, speed), fx, lambda: None)

    def generate_batch(self, segments, voice_config, output_dir, speed=1.0, sample_rate=None,
                       progress_cb=None, chunk_cb=None, parallel_workers=1, check_stop=None,
                       checkpoint_indices=None):
        destination = Path(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        check_stop = check_stop or (lambda: None)
        items = []
        for segment_index, segment in enumerate(segments):
            speaker = segment.get("speaker") or "default"
            assignment = voice_config.get(speaker) or voice_config.get("default") or {}
            direction = segment.get("delivery_instruction") or segment.get("emotion")
            for chunk_index, text in enumerate(segment.get("chunks") or []):
                items.append((segment_index, chunk_index, speaker, text, assignment, direction))

        def render(index):
            check_stop()
            _, _, _, text, assignment, direction = items[index]
            payload = self._payload(text, assignment, direction, speed)
            fx_payload = assignment.get("fx")
            name = f"fish_audio_chunk_{index:06d}"
            if checkpoint_indices is not None:
                import msgpack
                identity = hashlib.sha256(msgpack.packb(payload, use_bin_type=True))
                identity.update(json.dumps([self.root, self.model, fx_payload], sort_keys=True).encode())
                name = f"{checkpoint_indices[index]:06d}-{identity.hexdigest()}"
            path = destination / (name + ".wav")
            if checkpoint_indices is not None and path.is_file():
                try:
                    _check_audio(path.read_bytes())
                    return str(path)
                except (RuntimeError, ValueError):
                    pass
            audio = self._synthesize(payload, fx_payload, check_stop)
            pending_path = path.with_suffix(".tmp")
            pending_path.write_bytes(audio)
            pending_path.replace(path)
            return str(path)

        def notify(index, path):
            segment_index, chunk_index, speaker, text, _, _ = items[index]
            if progress_cb:
                progress_cb()
            if chunk_cb:
                chunk_cb(index, {"order_index": index, "segment_index": segment_index,
                                 "chunk_index": chunk_index, "speaker": speaker, "text": text}, path)

        # Only commit contiguous results to the existing queue cursor. Successful
        # out-of-order results are checkpointed and used on resume.
        workers = max(1, min(int(parallel_workers), self.max_parallel, len(items)))
        results = {}
        next_submit = next_notify = 0
        failure = None
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fish-audio") as pool:
            pending = {}
            while pending or (not failure and next_submit < len(items)):
                while not failure and next_submit < min(len(items), next_notify + workers):
                    try:
                        check_stop()
                    except Exception as exc:
                        failure = exc
                        break
                    pending[pool.submit(render, next_submit)] = next_submit
                    next_submit += 1
                if not pending:
                    break
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    index = pending.pop(future)
                    try:
                        results[index] = future.result()
                    except Exception as exc:
                        failure = failure or exc
                while next_notify in results:
                    notify(next_notify, results[next_notify])
                    next_notify += 1
        if failure:
            raise failure
        return [results[index] for index in range(len(items))]
