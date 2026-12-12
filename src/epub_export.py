"""Build EPUB 3 Media Overlays from the saved narration fragments of a library item."""

import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import numpy as np
import soundfile as sf

from .audio_merger import AudioMerger, _win_long_path

XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
INVALID_XML_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(value):
    return INVALID_XML_TEXT.sub("", str(value or "")).strip()


def _clock(milliseconds):
    seconds, fraction = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}"


def _file_signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _read_fragments(job_dir, resolve_file):
    manifest_path = resolve_file(job_dir, "review_manifest.json")
    text_path = resolve_file(job_dir, "chunks_metadata.json")
    try:
        signatures = {path: _file_signature(path) for path in (manifest_path, text_path)}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        saved_text = json.loads(text_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError("This item needs saved narration text and audio fragments for the EPUB export.") from error

    texts = {
        chunk["relative_file"].replace("\\", "/"): _xml_text(chunk.get("text"))
        for chunk in saved_text.get("chunks", []) if chunk.get("relative_file")
    }
    chapters = []
    for index, chapter in enumerate(manifest.get("chapters") or [], start=1):
        title = _xml_text(chapter.get("title")) or f"Chapter {index}"
        fragments = []
        for relative in chapter.get("chunk_files") or []:
            relative = relative.replace("\\", "/")
            path = resolve_file(job_dir, relative)
            text = texts.get(relative)
            if not text or not path.is_file():
                raise ValueError(f"Missing narration text or audio in {title} ({path.name}).")
            signatures[path] = _file_signature(path)
            fragments.append((text, path))
        if not fragments:
            raise ValueError(f"No narration fragments saved for {title}.")
        compiled = None
        if filename := chapter.get("output_filename"):
            compiled = resolve_file(job_dir, (Path(chapter.get("chapter_dir") or ".") / filename)
                                    .as_posix().replace("\\", "/"))
        chapters.append((title, fragments, compiled))
    if not chapters:
        raise ValueError("No narration chapters were saved for this item.")
    return chapters, signatures


def _compiled_mp3(chapter_file, fragments, layouts, metadata, signatures):
    """Reuse a current chapter MP3 when its decoded timeline matches the saved PCM."""
    if not chapter_file or chapter_file.suffix.lower() != ".mp3" or not chapter_file.is_file():
        return None
    if any(metadata.get(key) for key in ("intro_silence_ms", "inter_chunk_silence_ms", "acx_compliance")):
        return None
    if len({(info.samplerate, info.channels) for info in layouts}) != 1:
        return None
    current = _file_signature(chapter_file)
    if current[1] < max(signatures[path][1] for _, path in fragments):
        return None
    try:
        duration = sf.info(_win_long_path(chapter_file)).duration
    except (OSError, RuntimeError):
        return None

    boundaries = [0]
    frames = 0
    sample_rate = layouts[0].samplerate
    for layout in layouts:
        if layout.frames <= 0:
            return None
        frames += layout.frames
        boundaries.append(round(1000 * frames / sample_rate))
    if abs(duration - frames / sample_rate) > 0.01:
        return None
    if any(start >= end for start, end in zip(boundaries, boundaries[1:])):
        return None
    # Some decoder builds report the last MP3 sample before the nominal final boundary.
    boundaries[-1] = min(boundaries[-1], int(duration * 1000))
    if boundaries[-1] <= boundaries[-2]:
        return None
    signatures[chapter_file] = current
    return boundaries


def _render_audio(fragments, layouts, audio_file, metadata):
    """Measure fragment boundaries in the PCM stream used to encode the EPUB audio."""
    wav_file = audio_file.with_suffix(".wav")
    sample_rate = layouts[0].samplerate
    # MPEG audio uses a fixed set of sample rates. Use a standard rate for other PCM sources.
    if sample_rate not in (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000):
        sample_rate = 44100
    channels = max(layout.channels for layout in layouts)
    intro_ms = max(0, int(metadata.get("intro_silence_ms") or 0))
    gap_ms = max(0, int(metadata.get("inter_chunk_silence_ms") or 0))
    boundaries = [0]

    with sf.SoundFile(_win_long_path(wav_file), mode="w", format="RF64", subtype="PCM_24",
                      samplerate=sample_rate, channels=channels) as output:
        if intro_ms:
            output.write(np.zeros((round(intro_ms * sample_rate / 1000), channels), dtype="float32"))
        for index, (_, path) in enumerate(fragments):
            if index:
                # The pause belongs to the previous fragment so playback is continuous.
                boundaries.append(round(output.tell() * 1000 / sample_rate))
            with sf.SoundFile(_win_long_path(path)) as source:
                if source.frames <= 0 or source.channels not in (1, 2):
                    raise ValueError(f"Invalid narration audio in {path.name}.")

                if source.samplerate == sample_rate:
                    for block in source.blocks(blocksize=65536, dtype="float32", always_2d=True):
                        output.write(np.broadcast_to(block, (len(block), channels)))
                else:
                    from math import gcd
                    from scipy.signal import resample_poly

                    divisor = gcd(sample_rate, source.samplerate)
                    pcm = resample_poly(source.read(dtype="float32", always_2d=True),
                                        sample_rate // divisor, source.samplerate // divisor, axis=0)
                    output.write(np.broadcast_to(pcm, (len(pcm), channels)))
            if gap_ms and index < len(fragments) - 1:
                output.write(np.zeros((round(gap_ms * sample_rate / 1000), channels), dtype="float32"))
        boundaries.append(round(output.tell() * 1000 / sample_rate))

    if any(start >= end for start, end in zip(boundaries, boundaries[1:])):
        raise ValueError("A narration fragment is too short to synchronize.")
    AudioMerger(
        bitrate_kbps=metadata.get("output_bitrate_kbps") or 128,
        acx_compliance=metadata.get("acx_compliance", False),
    ).merge_wav_files([str(wav_file)], str(audio_file), format="mp3")
    return boundaries


def _xhtml(title, language):
    document = ET.Element("html", {"xmlns": XHTML_NS, "xmlns:epub": EPUB_NS,
                                  "xml:lang": language, "lang": language})
    head = ET.SubElement(document, "head")
    ET.SubElement(head, "title").text = title
    return document, head, ET.SubElement(document, "body")


def _chapter_documents(stem, title, language, fragments, boundaries):
    document, head, body = _xhtml(title, language)
    ET.SubElement(head, "link", {"rel": "stylesheet", "href": "book.css"})
    overlay = ET.Element("smil", {"xmlns": "http://www.w3.org/ns/SMIL", "version": "3.0"})
    overlay_body = ET.SubElement(overlay, "body")

    title_is_narrated = fragments[0][0] == title
    if not title_is_narrated:
        ET.SubElement(body, "h1").text = title
    for index, ((text, _), start, end) in enumerate(zip(fragments, boundaries, boundaries[1:]), start=1):
        anchor = f"fragment-{index}"
        tag = "h1" if index == 1 and title_is_narrated else "p"
        ET.SubElement(body, tag, {"id": anchor}).text = text
        pair = ET.SubElement(overlay_body, "par")
        ET.SubElement(pair, "text", {"src": f"{stem}.xhtml#{anchor}"})
        ET.SubElement(pair, "audio", {
            "src": f"{stem}.mp3", "clipBegin": _clock(start), "clipEnd": _clock(end),
        })
    return document, overlay


def export_epub(job_dir, output_path, metadata, language, resolve_file, progress_callback):
    """Write a complete EPUB to a temporary path and publish it when all chapters succeed."""
    if not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", language):
        raise ValueError("Enter an EPUB language code such as ru, en or en-US.")
    chapters, signatures = _read_fragments(job_dir, resolve_file)
    title = _xml_text(metadata.get("audiobook_title") or metadata.get("collection_title")) or chapters[0][0]
    container = b'''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="EPUB/book.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>'''
    package = ET.Element("package", {"xmlns": "http://www.idpf.org/2007/opf",
                                    "version": "3.0", "unique-identifier": "book-id"})
    opf_meta = ET.SubElement(package, "metadata", {"xmlns:dc": "http://purl.org/dc/elements/1.1/"})
    ET.SubElement(opf_meta, "dc:identifier", {"id": "book-id"}).text = f"urn:uuid:{uuid5(NAMESPACE_URL, 'tts-story:' + job_dir.name)}"
    ET.SubElement(opf_meta, "dc:title").text = title
    ET.SubElement(opf_meta, "dc:language").text = language
    if author := _xml_text(metadata.get("audiobook_author")):
        ET.SubElement(opf_meta, "dc:creator").text = author
    ET.SubElement(opf_meta, "meta", {"property": "dcterms:modified"}).text = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ET.SubElement(opf_meta, "meta", {"property": "media:active-class"}).text = "narrating"
    total_duration = ET.SubElement(opf_meta, "meta", {"property": "media:duration"})
    manifest = ET.SubElement(package, "manifest")
    ET.SubElement(manifest, "item", {"id": "nav", "href": "nav.xhtml",
                                    "media-type": "application/xhtml+xml", "properties": "nav"})
    ET.SubElement(manifest, "item", {"id": "css", "href": "book.css", "media-type": "text/css"})
    spine = ET.SubElement(package, "spine")
    navigation, _, body = _xhtml(title, language)
    toc = ET.SubElement(body, "nav", {"epub:type": "toc", "id": "toc"})
    ET.SubElement(toc, "h1").text = title
    toc_list = ET.SubElement(toc, "ol")

    def add_xml(archive, name, tree):
        archive.writestr(f"EPUB/{name}", ET.tostring(tree, encoding="utf-8", xml_declaration=True))

    total_ms = 0
    with tempfile.TemporaryDirectory(prefix=".epub-", dir=job_dir) as temp:
        work = Path(temp)
        result = work / "book.epub"
        audio_file = work / "chapter.mp3"
        with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
            archive.writestr("META-INF/container.xml", container)
            archive.writestr("EPUB/book.css", "p { white-space: pre-line; } .narrating { background: #ffe580; color: #222; }")
            for index, (chapter_title, fragments, compiled) in enumerate(chapters, start=1):
                stem = f"chapter-{index:04d}"
                layouts = [sf.info(_win_long_path(path)) for _, path in fragments]
                boundaries = _compiled_mp3(compiled, fragments, layouts, metadata, signatures)
                media = compiled
                if boundaries is None:
                    boundaries = _render_audio(fragments, layouts, audio_file, metadata)
                    media = audio_file
                document, overlay = _chapter_documents(stem, chapter_title, language, fragments, boundaries)
                add_xml(archive, f"{stem}.xhtml", document)
                add_xml(archive, f"{stem}.smil", overlay)
                archive.write(media, f"EPUB/{stem}.mp3", compress_type=ZIP_STORED)
                if media == audio_file:
                    audio_file.unlink()
                entries = (
                    (stem, "xhtml", "application/xhtml+xml", {"media-overlay": f"{stem}-overlay"}),
                    (f"{stem}-overlay", "smil", "application/smil+xml", {}),
                    (f"{stem}-audio", "mp3", "audio/mpeg", {}),
                )
                for item_id, extension, media_type, attrs in entries:
                    ET.SubElement(manifest, "item", {"id": item_id, "href": f"{stem}.{extension}",
                                                      "media-type": media_type, **attrs})
                ET.SubElement(spine, "itemref", {"idref": stem})
                entry = ET.SubElement(toc_list, "li")
                ET.SubElement(entry, "a", {"href": f"{stem}.xhtml"}).text = chapter_title
                ET.SubElement(opf_meta, "meta", {"property": "media:duration",
                                                "refines": f"#{stem}-overlay"}).text = _clock(boundaries[-1])
                total_ms += boundaries[-1]
                progress_callback(0.98 * index / len(chapters))
            total_duration.text = _clock(total_ms)
            add_xml(archive, "nav.xhtml", navigation)
            add_xml(archive, "book.opf", package)
        try:
            if any(_file_signature(path) != saved for path, saved in signatures.items()):
                raise ValueError("Narration changed while the EPUB was being built. Please export again.")
        except FileNotFoundError as error:
            raise ValueError("Narration changed while the EPUB was being built. Please export again.") from error
        result.replace(output_path)
    return title
