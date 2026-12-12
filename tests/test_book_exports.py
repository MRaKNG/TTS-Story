"""Regression coverage for chapter markers and EPUB audio synchronization."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

import numpy as np
from PIL import Image
import soundfile as sf

import app as app_module
from src.audio_merger import AudioMerger, _find_ffmpeg


@unittest.skipUnless(_find_ffmpeg(), "FFmpeg is required for audiobook export tests")
class BookExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_long_m4b_has_chapter_marks_and_cover(self):
        ffmpeg = Path(_find_ffmpeg())
        ffprobe = ffmpeg.with_name("ffprobe" + ffmpeg.suffix)
        if not ffprobe.is_file():
            self.skipTest("FFprobe is required to inspect M4B chapters")
        long_chapter = self.root / "long.wav"
        short_chapter = self.root / "short.wav"
        sf.write(long_chapter, np.zeros(530 * 8000, dtype=np.int16), 8000)
        sf.write(short_chapter, np.zeros((44100, 2), dtype=np.int16), 44100)
        cover = self.root / "cover.jpg"
        Image.new("RGB", (800, 800), "navy").save(cover)
        output = self.root / "book.m4b"
        titles = ["Глава #1; символ = \\", "Глава 2"]
        report = []
        AudioMerger().merge_to_m4b(
            [str(long_chapter), str(short_chapter)], str(output), [{"title": title} for title in titles],
            cover_art_path=str(cover), progress_callback=report.append,
        )
        result = json.loads(subprocess.check_output(
            [str(ffprobe), "-v", "error", "-show_chapters", "-show_streams", "-of", "json", str(output)],
            encoding="utf-8",
        ))
        self.assertEqual([chapter["tags"]["title"].rstrip() for chapter in result["chapters"]], titles)
        self.assertAlmostEqual(float(result["chapters"][1]["start_time"]), 530, places=1)
        self.assertTrue(any(stream["disposition"]["attached_pic"] for stream in result["streams"]))
        self.assertEqual(report[-1], 1)
        self.assertTrue(all(next_value >= value - 1e-12 for value, next_value in zip(report, report[1:])))

    def test_epub_download_contains_synchronized_fragments_and_survives_failed_retry(self):
        job = self.root / "saved-narration"
        job.mkdir()
        sf.write(job / "a.wav", np.zeros(24000, dtype=np.int16), 24000)
        sf.write(job / "b.wav", np.zeros(12000, dtype=np.int16), 24000)
        title = "Книга & текст"
        chapter = {"title": title, "chunk_files": ["a.wav", "b.wav"]}
        records = {
            "metadata": {"audiobook_title": title, "intro_silence_ms": 50, "inter_chunk_silence_ms": 100},
            "review_manifest": {"chapters": [chapter]},
            "chunks_metadata": {"chunks": [
                {"text": "Реплика <1>", "relative_file": "a.wav"},
                {"text": "Реплика 2", "relative_file": "b.wav"},
            ]},
        }
        for name, metadata in records.items():
            (job / f"{name}.json").write_text(json.dumps(metadata), encoding="utf-8")

        route = f"/api/download/{job.name}/epub"
        with patch.object(app_module, "OUTPUT_DIR", self.root):
            client = app_module.app.test_client()
            response = client.post(route, json={"language": "ru"})
            self.assertEqual(response.status_code, 200, response.json)
            response = client.get(route)
            try:
                self.assertEqual(response.mimetype, "application/epub+zip")
                self.assertIn("filename*=UTF-8''%D0", response.headers["Content-Disposition"])
                self.assertTrue(response.get_data())
            finally:
                response.close()

            epub = job / "book.epub"
            original = epub.read_bytes()
            with ZipFile(epub) as archive:
                self.assertEqual(archive.infolist()[0].filename, "mimetype")
                self.assertEqual(archive.infolist()[0].compress_type, ZIP_STORED)
                xhtml = ET.fromstring(archive.read("EPUB/chapter-0001.xhtml"))
                paragraphs = xhtml.findall(".//{http://www.w3.org/1999/xhtml}p")
                smil = ET.fromstring(archive.read("EPUB/chapter-0001.smil"))
                targets = smil.findall(".//{http://www.w3.org/ns/SMIL}text")
                clips = smil.findall(".//{http://www.w3.org/ns/SMIL}audio")
                self.assertEqual([element.text for element in paragraphs], ["Реплика <1>", "Реплика 2"])
                self.assertEqual([item.get("src") for item in targets], [
                    "chapter-0001.xhtml#fragment-1", "chapter-0001.xhtml#fragment-2",
                ])
                self.assertEqual([(clip.get("clipBegin"), clip.get("clipEnd")) for clip in clips], [
                    ("00:00:00.000", "00:00:01.150"), ("00:00:01.150", "00:00:01.650"),
                ])

            (job / "a.wav").unlink()
            response = client.post(route, json={"language": "ru"})
            self.assertEqual(response.status_code, 400, response.json)
            self.assertEqual(epub.read_bytes(), original)
