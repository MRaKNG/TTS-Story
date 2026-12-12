"""Reversible post-processing of rendered Library chunks."""

from __future__ import annotations

import math
import os
from pathlib import Path
import shutil
import tempfile

import numpy as np
from scipy import signal
import soundfile as sf

from .audio_effects import AudioPostProcessor, VoiceFXSettings


# Default, minimum and maximum. Missing parameters keep the dry signal.
FX_CONTROLS = {
    "speed": (1.0, 0.5, 2.0),
    "pitch": (0.0, -12.0, 12.0),
    "volume_db": (0.0, -24.0, 12.0),
    "reverb": (0.0, 0.0, 60.0),
    "decay_ms": (600.0, 100.0, 2500.0),
    "echo": (0.0, 0.0, 60.0),
    "delay_ms": (110.0, 20.0, 600.0),
    "feedback": (0.0, 0.0, 55.0),
    "lowpass_hz": (0.0, 0.0, 20000.0),
    "highpass_hz": (0.0, 0.0, 2000.0),
    "chorus": (0.0, 0.0, 60.0),
    "width": (100.0, 0.0, 200.0),
    "distortion": (0.0, 0.0, 80.0),
    "compression": (1.0, 1.0, 8.0),
}


def normalize_review_fx(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Audio effects must be an object.")
    settings = {}
    for name, (default, minimum, maximum) in FX_CONTROLS.items():
        value = payload.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number.")
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}.")
        if value != default:
            settings[name] = value
    if not settings.get("echo"):
        settings.pop("delay_ms", None)
        settings.pop("feedback", None)
    if not settings.get("reverb"):
        settings.pop("decay_ms", None)
    if 0 < settings.get("lowpass_hz", 0) <= settings.get("highpass_hz", 0):
        raise ValueError("Low-pass frequency must be higher than high-pass frequency.")
    return settings


def _mix_echo(audio, sample_rate, effects):
    delay = max(1, round(sample_rate * effects.get("delay_ms", 110) / 1000))
    mix = effects["echo"] / 100
    feedback = effects.get("feedback", 0) / 100
    output = audio.copy()
    for offset in range(delay, len(audio), delay):
        output[offset:] += audio[:-offset] * mix
        mix *= feedback
        if mix < 0.001:
            break
    return output


def _mix_reverb(audio, sample_rate, effects):
    length = max(2, round(sample_rate * effects.get("decay_ms", 600) / 1000))
    impulse = np.random.default_rng(42).standard_normal((length, audio.shape[1]), dtype=np.float32)
    envelope = np.exp(np.linspace(0, -6.9, length, dtype=np.float32))
    impulse *= envelope[:, None]
    impulse[: round(0.012 * sample_rate)] = 0
    damping = min(3200, sample_rate * 0.35)
    sos = signal.butter(1, damping, fs=sample_rate, output="sos")
    impulse = signal.sosfilt(sos, impulse, axis=0).astype(np.float32)
    impulse /= np.maximum(np.linalg.norm(impulse, axis=0), 1e-6)
    wet = signal.fftconvolve(audio, impulse, axes=0)[: len(audio)]
    return audio + wet * (effects["reverb"] / 100)


def _stereo_width(audio, sample_rate, width):
    if audio.shape[1] == 1 and width > 1:
        # Turn a little of the delayed signal into side information. The mono
        # sum is still the original, so the effect survives mono playback.
        delay = min(len(audio), max(1, round(0.012 * sample_rate)))
        side = np.zeros_like(audio)
        side[delay:] = (audio[:-delay] - audio[delay:]) * 0.20 * (width - 1)
        return np.concatenate((audio + side, audio - side), axis=1)
    if audio.shape[1] == 2:
        mid = audio.mean(axis=1, keepdims=True)
        return mid + (audio - mid) * width
    return audio


def render_review_fx(source: Path, effects: dict) -> tuple[np.ndarray, int]:
    audio, sample_rate = sf.read(source, dtype="float32", always_2d=True)
    if not audio.size or not effects:
        return audio, sample_rate

    speed = effects.get("speed", 1.0)
    pitch = effects.get("pitch", 0.0)
    if speed != 1.0 or pitch:
        processor = AudioPostProcessor()
        settings = VoiceFXSettings(pitch_semitones=pitch, speed=speed)
        audio = np.column_stack([
            processor.apply(channel, sample_rate, settings, blend_override=0.0)
            for channel in audio.T
        ])

    for name, filter_type in (("highpass_hz", "highpass"), ("lowpass_hz", "lowpass")):
        if cutoff := effects.get(name):
            sos = signal.butter(2, min(cutoff, sample_rate * 0.49), btype=filter_type,
                                fs=sample_rate, output="sos")
            audio = signal.sosfilt(sos, audio, axis=0).astype(np.float32)

    if ratio := effects.get("compression"):
        coefficient = math.exp(-1 / (0.025 * sample_rate))
        mean_square = signal.lfilter([1 - coefficient], [1, -coefficient], audio ** 2, axis=0)
        level = np.sqrt(np.max(mean_square, axis=1, keepdims=True))
        gain = np.maximum(1, level / (10 ** (-21 / 20))) ** (1 / ratio - 1)
        audio *= gain.astype(np.float32)
    if distortion := effects.get("distortion"):
        drive = 1 + distortion * 0.08
        audio = np.tanh(audio * drive) / np.tanh(drive)
    if chorus := effects.get("chorus"):
        positions = np.arange(len(audio), dtype=np.float32)
        delay = sample_rate * (0.018 + 0.003 * np.sin(2 * np.pi * 0.7 * positions / sample_rate))
        for channel in audio.T:
            channel[:] += np.interp(positions - delay, positions, channel, left=0) * (chorus / 100)
    if effects.get("echo"):
        audio = _mix_echo(audio, sample_rate, effects)
    if effects.get("reverb"):
        if audio.shape[1] == 1 and effects.get("width", 100) > 100:
            audio = np.repeat(audio, 2, axis=1)
        audio = _mix_reverb(audio, sample_rate, effects)
    if "width" in effects:
        audio = _stereo_width(audio, sample_rate, effects["width"] / 100)

    audio *= 10 ** (effects.get("volume_db", 0) / 20)
    peak = float(np.max(np.abs(audio), initial=0))
    if peak > 0.999:
        audio *= 0.999 / peak
    return audio, sample_rate


def original_review_audio(path: Path) -> Path:
    return path.with_name(path.name + ".fx-original")


def write_review_fx(path: Path, effects: dict, *, replacement: Path | None = None) -> float:
    """Render from the saved source, or from the new take after regeneration."""
    original = original_review_audio(path)
    source = replacement or (original if original.is_file() else path)
    source_info = sf.info(source)
    if source == path and not effects:
        return source_info.duration

    with tempfile.TemporaryDirectory(prefix=".audio-fx-", dir=path.parent) as temp:
        work = Path(temp)
        rendered = work / "rendered.wav"
        if effects:
            audio, sample_rate = render_review_fx(source, effects)
            sf.write(rendered, audio, sample_rate, format=source_info.format, subtype=source_info.subtype)
            duration = len(audio) / sample_rate
        else:
            shutil.copyfile(source, rendered)
            duration = source_info.duration

        if effects and source != original:
            dry = work / "original.wav"
            previous = work / "previous.wav"
            shutil.copyfile(source, dry)
            if original.is_file():
                os.replace(original, previous)
            try:
                os.replace(dry, original)
                os.replace(rendered, path)
            except OSError:
                if previous.exists():
                    os.replace(previous, original)
                else:
                    original.unlink(missing_ok=True)
                raise
        else:
            os.replace(rendered, path)
        if replacement is not None and not effects:
            original.unlink(missing_ok=True)
        return duration
