import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from src.audio_merger import AudioMerger, _find_ffmpeg
from src.library_audio_effects import normalize_review_fx, original_review_audio, render_review_fx, write_review_fx


class LibraryAudioEffectsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.chunk = self.folder / "chunk.wav"
        self.sample_rate = 24000
        time = np.arange(self.sample_rate) / self.sample_rate
        self.samples = 0.2 * np.sin(2 * np.pi * 440 * time)
        sf.write(self.chunk, self.samples, self.sample_rate)

    def test_preview_repeat_and_restore_use_the_same_source(self):
        source = self.chunk.read_bytes()
        effects = normalize_review_fx({
            "reverb": 30, "decay_ms": 1000, "echo": 14, "delay_ms": 125,
            "chorus": 12, "width": 140, "volume_db": -1.5,
        })
        preview, rate = render_review_fx(self.chunk, effects)
        self.assertEqual(preview.shape, (self.sample_rate, 2))
        self.assertFalse(np.allclose(preview[:, 0], preview[:, 1]))
        self.assertEqual(self.chunk.read_bytes(), source)
        self.assertEqual(write_review_fx(self.chunk, effects), 1.0)
        self.assertEqual(original_review_audio(self.chunk).read_bytes(), source)
        recorded, _ = sf.read(self.chunk, dtype="float32")
        np.testing.assert_allclose(recorded, preview, atol=1 / 32768)
        rendered_file = self.chunk.read_bytes()
        write_review_fx(self.chunk, effects)
        self.assertEqual(self.chunk.read_bytes(), rendered_file)
        write_review_fx(self.chunk, {})
        self.assertEqual(self.chunk.read_bytes(), source)
        self.assertEqual(rate, self.sample_rate)

    def test_regeneration_replaces_the_dry_take_and_reapplies_the_effect(self):
        effects = normalize_review_fx({"volume_db": -6})
        write_review_fx(self.chunk, effects)
        replacement = self.folder / "new.wav"
        sf.write(replacement, self.samples * 0.5, self.sample_rate)
        write_review_fx(self.chunk, effects, replacement=replacement)
        self.assertEqual(original_review_audio(self.chunk).read_bytes(), replacement.read_bytes())
        write_review_fx(self.chunk, {})
        self.assertEqual(self.chunk.read_bytes(), replacement.read_bytes())

    def test_failed_replace_keeps_the_current_take_and_its_original(self):
        effects = normalize_review_fx({"volume_db": -6})
        write_review_fx(self.chunk, effects)
        current = self.chunk.read_bytes()
        original = original_review_audio(self.chunk).read_bytes()
        new_take = self.folder / "new.wav"
        sf.write(new_take, self.samples * 0.5, self.sample_rate)
        from os import replace

        def guarded_replace(source, target):
            if target == self.chunk:
                raise PermissionError("Audio file is in use")
            return replace(source, target)

        with patch("src.library_audio_effects.os.replace", side_effect=guarded_replace):
            with self.assertRaises(PermissionError):
                write_review_fx(self.chunk, effects, replacement=new_take)
        self.assertEqual(self.chunk.read_bytes(), current)
        self.assertEqual(original_review_audio(self.chunk).read_bytes(), original)

    def test_mixed_mono_and_stereo_recompile_keeps_the_stereo_effect(self):
        ffmpeg = _find_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg not available")
        spoken = self.folder / "spoken.wav"
        sf.write(spoken, self.samples, self.sample_rate)
        write_review_fx(self.chunk, normalize_review_fx({"width": 140, "reverb": 30}))
        merged = self.folder / "chapter.wav"
        with patch("src.audio_merger._find_ffmpeg", return_value=str(ffmpeg)):
            AudioMerger().merge_wav_files([str(spoken), str(self.chunk)], str(merged), format="wav")
        audio, rate = sf.read(merged)
        self.assertEqual(audio.shape, (2 * self.sample_rate, 2))
        self.assertEqual(rate, self.sample_rate)
        np.testing.assert_array_equal(audio[: self.sample_rate, 0], audio[: self.sample_rate, 1])
        self.assertFalse(np.allclose(audio[self.sample_rate:, 0], audio[self.sample_rate:, 1]))

    @unittest.skipUnless(_find_ffmpeg(), "FFmpeg not available")
    def test_mono_chunks_with_different_rates_keep_duration_and_pitch(self):
        second = self.folder / "reader's voice.wav"
        sf.write(second, self.samples[::2], self.sample_rate // 2, subtype="FLOAT")
        merged = self.folder / "chapter.wav"
        AudioMerger().merge_wav_files([self.chunk, second], str(merged), format="wav")
        audio, rate = sf.read(merged)
        self.assertEqual(audio.shape, (2 * self.sample_rate,))
        self.assertEqual(rate, self.sample_rate)
        np.testing.assert_allclose(audio[rate + 100:-100], self.samples[100:-100], atol=0.001)

    @unittest.skipUnless(_find_ffmpeg(), "FFmpeg not available")
    def test_intro_does_not_add_an_extra_inter_chunk_gap(self):
        merged = self.folder / "chapter.wav"
        merger = AudioMerger(intro_silence_ms=50, inter_chunk_silence_ms=100)
        merger.merge_wav_files([self.chunk, self.chunk], str(merged), format="wav", cleanup_chunks=False)
        self.assertAlmostEqual(sf.info(merged).duration, 2.15, places=4)

    def test_invalid_ranges_are_rejected_before_rendering(self):
        for effects in ({"volume_db": float("inf")}, {"speed": -1}, {"highpass_hz": 800, "lowpass_hz": 600}):
            with self.subTest(effects=effects), self.assertRaises(ValueError):
                normalize_review_fx(effects)
