"""
Audio Merger - Combines audio chunks into single file
"""
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4
from pydub import AudioSegment
import soundfile as sf
import numpy as np

from .system_tools import find_system_tool


def _win_long_path(path) -> str:
    """Return a Windows extended-length path string (\\\\?\\...) for paths that
    may exceed the 260-character MAX_PATH limit.  On non-Windows platforms the
    path is returned unchanged as a plain string."""
    p = str(path)
    if sys.platform != "win32":
        return p
    if p.startswith("\\\\?\\"):
        return p
    abs_path = os.path.abspath(p)
    if len(abs_path) >= 240:
        return "\\\\?\\" + abs_path
    return abs_path


def append_pcm(output: sf.SoundFile, path) -> None:
    """Append one narration fragment at the destination sample rate and channel count."""
    with sf.SoundFile(_win_long_path(path)) as source:
        if source.frames <= 0 or source.channels not in (1, 2) or source.channels > output.channels:
            raise ValueError(f"Invalid narration audio in {Path(path).name}.")
        if source.samplerate == output.samplerate:
            for block in source.blocks(blocksize=65536, dtype="float32", always_2d=True):
                output.write(np.broadcast_to(block, (len(block), output.channels)))
            return
        from scipy.signal import resample_poly

        divisor = math.gcd(output.samplerate, source.samplerate)
        pcm = resample_poly(source.read(dtype="float32", always_2d=True),
                            output.samplerate // divisor, source.samplerate // divisor, axis=0)
        output.write(np.broadcast_to(pcm, (len(pcm), output.channels)))


def _normalize_wav_inputs(input_files, target: Path) -> bool:
    """Make PCM input uniform before FFmpeg reads it through the concat demuxer."""
    if len(input_files) < 2 or not all(Path(file).suffix.lower() == ".wav" for file in input_files):
        return False
    layouts = [sf.info(_win_long_path(file)) for file in input_files]
    formats = {(layout.channels, layout.samplerate, layout.subtype) for layout in layouts}
    if len(formats) == 1:
        return False
    channels = max(layout.channels for layout in layouts)
    if channels > 2:
        raise ValueError("Mixed WAV formats require mono or stereo input.")
    sample_rate = max(layout.samplerate for layout in layouts)
    with sf.SoundFile(_win_long_path(target), mode="w", format="RF64", subtype="PCM_24",
                      samplerate=sample_rate, channels=channels) as output:
        for file in input_files:
            append_pcm(output, file)
    return True


# Configure pydub to find ffmpeg - prioritize local tools folder
def _find_ffmpeg():
    """Prefer native tools on POSIX and bundled tools on Windows."""
    if sys.platform != "win32":
        executable = find_system_tool("ffmpeg")
        if executable:
            return str(executable)
        env_ffmpeg = Path(sys.prefix) / "bin" / "ffmpeg"
        return str(env_ffmpeg) if env_ffmpeg.is_file() and os.access(env_ffmpeg, os.X_OK) else None

    # Priority paths to check BEFORE system PATH
    priority_paths = []

    # Check local tools folder FIRST (contains correct version from GitHub)
    script_dir = Path(__file__).resolve().parent.parent  # TTS-Story root
    local_ffmpeg = script_dir / "tools" / "ffmpeg" / "ffmpeg.exe"
    if local_ffmpeg.exists():
        print(f"[audio_merger] Found ffmpeg in local tools folder: {local_ffmpeg}")
        return str(local_ffmpeg)

    # Check for Pinokio installation by looking for pinokio folder structure
    # Pinokio apps are in: {pinokio_home}/api/{app_name}/
    # Structure: H:\...\pinokio\api\TTS-Story.git\src\audio_merger.py
    #            -> H:\...\pinokio\bin\miniconda\Library\bin\ffmpeg.exe
    if "pinokio" in str(script_dir).lower():
        # Walk up to find pinokio root
        current = script_dir
        while current.parent != current:
            if (current / "bin" / "miniconda" / "Library" / "bin" / "ffmpeg.exe").exists():
                priority_paths.append(current / "bin" / "miniconda" / "Library" / "bin" / "ffmpeg.exe")
                break
            if current.name.lower() == "pinokio":
                priority_paths.append(current / "bin" / "miniconda" / "Library" / "bin" / "ffmpeg.exe")
                break
            current = current.parent

    # Standard conda/venv paths
    priority_paths.extend([
        Path(sys.prefix) / "Library" / "bin" / "ffmpeg.exe",  # conda env on Windows
        Path.home() / "pinokio" / "bin" / "miniconda" / "Library" / "bin" / "ffmpeg.exe",
    ])
    
    for p in priority_paths:
        if p.exists():
            print(f"[audio_merger] Found ffmpeg at: {p}")
            return str(p)
    
    # Fall back to system PATH
    from pydub.utils import which
    system_ffmpeg = which("ffmpeg")
    if system_ffmpeg:
        print(f"[audio_merger] Using system ffmpeg: {system_ffmpeg}")
    return system_ffmpeg

# Set ffmpeg path for pydub at module load
_ffmpeg_path = _find_ffmpeg()
if _ffmpeg_path:
    AudioSegment.converter = _ffmpeg_path
    # Also set ffprobe path
    ffprobe_path = _ffmpeg_path.replace("ffmpeg", "ffprobe")
    if os.path.exists(ffprobe_path):
        AudioSegment.ffprobe = ffprobe_path


def _run_ffmpeg_progress(command, duration, on_progress, failure, *, cwd=None):
    """Stream progress while keeping stderr off the pipe, even for noisy inputs."""
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=errors,
                              encoding="utf-8", errors="replace") as process:
            last_value = -1
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                # Both historical out_time_ms and out_time_us contain microseconds.
                if key not in {"out_time_us", "out_time_ms"} or not value.isdigit() or duration <= 0:
                    continue
                timestamp = int(value)
                if on_progress and timestamp > last_value:
                    last_value = timestamp
                    on_progress(min(timestamp / 1_000_000 / duration, 1.0))
            code = process.wait()
            if code:
                end = errors.seek(0, os.SEEK_END)
                errors.seek(max(0, end - 8192))
                detail = errors.read().decode("utf-8", "replace").strip()
                raise RuntimeError(f"{failure}: {detail or f'exit code {code}'}")


class AudioMerger:
    """Merges audio files with crossfade and optional silence controls"""
    
    def __init__(
        self,
        crossfade_ms: int = 100,
        intro_silence_ms: int = 0,
        inter_chunk_silence_ms: int = 0,
        bitrate_kbps: Optional[int] = None,
        acx_compliance: bool = False,
    ):
        """
        Initialize audio merger
        
        Args:
            crossfade_ms: Crossfade duration in milliseconds
            intro_silence_ms: Silence to prepend before the first chunk
            inter_chunk_silence_ms: Silence inserted between sequential chunks
            acx_compliance: When True, enforce ACX audiobook standards:
                MP3 192kbps CBR, 44100Hz, loudnorm to -19dB integrated
                loudness (within ACX -23 to -18dB range), -3dBTP peak limit
        """
        self.crossfade_ms = crossfade_ms
        self.intro_silence_ms = max(0, intro_silence_ms)
        self.inter_chunk_silence_ms = max(0, inter_chunk_silence_ms)
        self.acx_compliance = bool(acx_compliance)
        self.bitrate_kbps = None
        if bitrate_kbps:
            self.bitrate_kbps = max(32, min(int(bitrate_kbps), 512))
        
    def merge_wav_files(
        self,
        input_files: List[str],
        output_path: str,
        format: str = "mp3",
        cleanup_chunks: bool = True,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> str:
        """
        Merge WAV files using pydub
        
        Args:
            input_files: List of input WAV file paths
            output_path: Output file path
            format: Output format ("mp3", "wav", "ogg")
            cleanup_chunks: Whether to delete WAV chunks after merging
            
        Returns:
            Path to merged audio file
        """
        if not input_files:
            raise ValueError("No input files provided")
            
        logging.info(f"Merging {len(input_files)} audio files")
        
        # Verify all input files exist
        for f in input_files:
            if not os.path.exists(f):
                raise FileNotFoundError(f"Input file not found: {f}")
            file_size = os.path.getsize(f)
            logging.info(f"Input file: {f} ({file_size} bytes)")
        
        expanded_files = list(input_files)
        silence_files: List[str] = []
        output_path = Path(output_path)

        try:
            for stale_path in output_path.parent.glob(f"{output_path.stem}.*_silence*.wav"):
                try:
                    stale_path.unlink()
                except Exception:
                    pass
        except Exception:
            pass

        def _make_silence_wav(duration_ms: int, label: str) -> Optional[str]:
            if duration_ms <= 0:
                return None
            try:
                info = sf.info(str(input_files[0]))
                sample_rate = int(info.samplerate or 24000)
            except Exception:
                sample_rate = 24000
            total_samples = int(sample_rate * (duration_ms / 1000.0))
            if total_samples <= 0:
                return None
            silence = np.zeros(total_samples, dtype=np.float32)
            silence_path = output_path.with_suffix(f".{label}_silence_{duration_ms}ms.wav")
            sf.write(str(silence_path), silence, sample_rate)
            silence_files.append(str(silence_path))
            return str(silence_path)

        intro_silence = _make_silence_wav(self.intro_silence_ms, "intro")
        segment_silence = _make_silence_wav(self.inter_chunk_silence_ms, "segment")

        if segment_silence and len(expanded_files) > 1:
            interleaved: List[str] = []
            for idx, file_path in enumerate(expanded_files):
                interleaved.append(file_path)
                if idx < len(expanded_files) - 1:
                    interleaved.append(segment_silence)
            expanded_files = interleaved

        if intro_silence:
            expanded_files.insert(0, intro_silence)

        try:
            if not self._merge_with_ffmpeg(expanded_files, output_path, format, progress_callback):
                raise RuntimeError("ffmpeg merge failed; ensure ffmpeg is installed and accessible")

            output_size = output_path.stat().st_size if output_path.exists() else 0
            logging.info(f"Merged audio saved to {output_path} ({output_size} bytes)")
            if cleanup_chunks:
                logging.info(f"Cleaning up {len(input_files)} WAV chunks")
                for file_path in input_files:
                    try:
                        if os.path.exists(file_path):
                            os.remove(file_path)
                            logging.debug(f"Deleted chunk: {file_path}")
                    except Exception as e:
                        logging.warning(f"Failed to delete chunk {file_path}: {e}")
                logging.info("Cleanup complete")
            return str(output_path)
        finally:
            for silence_path in silence_files:
                try:
                    if os.path.exists(silence_path):
                        os.remove(silence_path)
                except Exception:
                    pass

    def _merge_with_ffmpeg(
        self,
        input_files: List[str],
        output_path: str,
        format: str,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> bool:
        ffmpeg_path = _find_ffmpeg()
        if not ffmpeg_path:
            logging.warning("ffmpeg not found; falling back to pydub merge")
            return False

        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        list_file = output_path.with_suffix(".concat.txt")
        normalized_input = output_path.parent / f".merge-pcm-{uuid4().hex}.wav"
        try:
            concat_files = [normalized_input] if _normalize_wav_inputs(input_files, normalized_input) else input_files
            with list_file.open("w", encoding="utf-8") as handle:
                for file_path in concat_files:
                    path = Path(file_path).resolve().as_posix().replace("'", "'\\''")
                    handle.write(f"file '{path}'\n")

            codec_args = []
            filter_args = []
            fmt = format.lower()

            if self.acx_compliance:
                # ACX standards: MP3 192kbps CBR, 44.1kHz, loudnorm targeting
                # -19dB integrated (center of ACX -23 to -18dB window).
                # TP target is set to -3.5dBTP (tighter than the -3dB ACX limit)
                # and a hard alimiter at -3dB follows to guarantee peaks never
                # overshoot — loudnorm alone can exceed its TP target by ~0.1dB.
                # Gaussian noise at ~-70dBFS mixed in to avoid "dead silence"
                # analyzer warnings. The noise floor sits around -70dB — well
                # below ACX's -60dB requirement and inaudible to listeners.
                filter_args = [
                    "-filter_complex",
                    (
                        "[0:a]loudnorm=I=-19:TP=-3.5:LRA=7:print_format=none,"
                        "alimiter=level_in=1:level_out=1:limit=0.708:attack=5:release=50:level=disabled,"
                        "aresample=44100[main];"
                        "anoisesrc=r=44100:color=white:amplitude=0.000316[noise];"
                        "[main][noise]amix=inputs=2:weights=1 0.000316:normalize=0:duration=shortest[out]"
                    ),
                    "-map", "[out]",
                ]
                codec_args = [
                    "-c:a", "libmp3lame",
                    "-b:a", "192k",
                ]
            elif fmt == "mp3":
                codec_args = ["-c:a", "libmp3lame"]
                if self.bitrate_kbps:
                    codec_args += ["-b:a", f"{self.bitrate_kbps}k"]
            elif fmt == "ogg":
                codec_args = ["-c:a", "libvorbis"]
            elif fmt == "wav":
                codec_args = ["-c:a", "pcm_s16le"]
            else:
                codec_args = ["-c:a", "aac"]

            cmd = [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                _win_long_path(list_file),
                *filter_args,
                *codec_args,
                "-y",
                _win_long_path(output_path),
            ]

            logging.info(f"Merging with ffmpeg concat: {output_path}")
            if progress_callback:
                try:
                    progress_callback(0.0)
                except Exception:
                    pass

            import subprocess
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                logging.error("ffmpeg concat failed: %s", result.stderr.strip())
                return False
            if progress_callback:
                try:
                    progress_callback(1.0)
                except Exception:
                    pass
            return True
        except Exception as exc:
            logging.error("ffmpeg concat failed with error: %s", exc, exc_info=True)
            return False
        finally:
            try:
                list_file.unlink(missing_ok=True)
                normalized_input.unlink(missing_ok=True)
            except Exception:
                pass
        
    def merge_numpy_arrays(
        self,
        audio_arrays: List[np.ndarray],
        sample_rate: int = 24000,
        output_path: str = None
    ) -> np.ndarray:
        """
        Merge numpy audio arrays
        
        Args:
            audio_arrays: List of audio arrays
            sample_rate: Sample rate
            output_path: Optional output path
            
        Returns:
            Merged audio array
        """
        if not audio_arrays:
            raise ValueError("No audio arrays provided")
            
        logging.info(f"Merging {len(audio_arrays)} audio arrays")
        
        # Simple concatenation for numpy arrays
        merged = np.concatenate(audio_arrays)
        
        # Save if output path provided
        if output_path:
            sf.write(output_path, merged, sample_rate)
            logging.info(f"Merged audio saved to {output_path}")
            
        return merged
        
    def convert_format(
        self,
        input_path: str,
        output_path: str,
        format: str = "mp3",
        bitrate: str = "192k"
    ):
        """
        Convert audio file format
        
        Args:
            input_path: Input file path
            output_path: Output file path
            format: Output format
            bitrate: Bitrate for compressed formats
        """
        logging.info(f"Converting {input_path} to {format}")
        
        audio = AudioSegment.from_file(input_path)
        audio.export(
            output_path,
            format=format,
            bitrate=bitrate
        )
        
        logging.info(f"Converted audio saved to {output_path}")
        
    def get_duration(self, file_path: str) -> float:
        """
        Get audio duration in seconds
        
        Args:
            file_path: Audio file path
            
        Returns:
            Duration in seconds
        """
        audio = AudioSegment.from_file(file_path)
        return len(audio) / 1000.0
        
    def normalize_audio(
        self,
        input_path: str,
        output_path: str,
        target_dBFS: float = -20.0
    ):
        """
        Normalize audio levels
        
        Args:
            input_path: Input file path
            output_path: Output file path
            target_dBFS: Target loudness in dBFS
        """
        logging.info(f"Normalizing audio to {target_dBFS} dBFS")
        
        audio = AudioSegment.from_file(input_path)
        
        # Calculate change needed
        change_in_dBFS = target_dBFS - audio.dBFS
        
        # Apply normalization
        normalized = audio.apply_gain(change_in_dBFS)
        
        # Export
        normalized.export(output_path, format="wav")
        logging.info(f"Normalized audio saved to {output_path}")

    def _encode_chapter_to_aac(
        self,
        input_file: str,
        output_file: Path,
        bitrate_kbps: int,
        acx_compliance: bool,
        ffmpeg_path: str,
        duration_seconds: float = 0.0,
        progress_callback: Optional[Callable[[float], None]] = None,
        channels: Optional[int] = None,
    ) -> None:
        """Encode a single chapter to AAC format with live FFmpeg progress."""
        cmd = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-nostats",
            "-threads",
            "0",
            "-i",
            _win_long_path(input_file),
            "-c:a",
            "aac",
            "-b:a",
            f"{bitrate_kbps}k",
        ]

        if channels is not None:
            cmd.extend(["-map", "0:a:0", "-ar", "44100", "-ac", str(channels)])

        if acx_compliance:
            # Apply loudnorm, aresample, and alimiter during parallel encoding
            # This reduces the filter complexity in the final merge
            cmd.extend([
                "-af",
                "loudnorm=I=-19:TP=-3.5:LRA=7:print_format=none,alimiter=level_in=1:level_out=1:limit=0.708:attack=5:release=50:level=disabled,aresample=44100"
            ])

        cmd.extend(["-f", "ipod", "-y", _win_long_path(output_file)])
        _run_ffmpeg_progress(
            cmd, duration_seconds,
            (lambda ratio: progress_callback(min(ratio, 0.99))) if progress_callback else None,
            f"FFmpeg AAC encoding failed for {Path(input_file).name}",
        )
        if not output_file.exists() or output_file.stat().st_size <= 0:
            raise RuntimeError(
                f"FFmpeg reported success but did not create AAC output for {Path(input_file).name}"
            )
        if progress_callback:
            progress_callback(1.0)

    def merge_to_m4b(
        self,
        input_files: List[str],
        output_path: str,
        chapter_metadata: List[Dict[str, Any]],
        bitrate_kbps: int = 128,
        acx_compliance: bool = False,
        cover_art_path: Optional[str] = None,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> str:
        """Encode chapters in parallel, then mux audio, chapter markers and cover together."""
        if not input_files or len(input_files) != len(chapter_metadata):
            raise ValueError("M4B export requires an audio file for every chapter")

        ffmpeg = _find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("FFmpeg is required for M4B export")
        ffprobe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        if not ffprobe.is_file():
            ffprobe = find_system_tool("ffprobe")
        if not ffprobe:
            raise RuntimeError("FFprobe is required to measure M4B chapter durations")

        def probe(file, entries):
            result = subprocess.run(
                [str(ffprobe), "-v", "error", "-select_streams", "a:0",
                 "-show_entries", entries, "-of", "json", _win_long_path(file)],
                capture_output=True, encoding="utf-8", errors="replace",
            )
            if result.returncode:
                raise RuntimeError(f"Could not read {Path(file).name}: {result.stderr.strip()}")
            return json.loads(result.stdout)

        def audio_info(file):
            info = probe(file, "format=duration:stream=channels")
            duration = float(info.get("format", {}).get("duration") or 0)
            streams = info.get("streams") or []
            if not streams or not math.isfinite(duration) or duration <= 0:
                raise ValueError(f"No measurable audio in {Path(file).name}")
            return duration, streams[0]["channels"]

        output_path = Path(output_path).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        measured = [audio_info(file) for file in input_files]
        input_durations, channel_counts = zip(*measured)
        channels = 1 if max(channel_counts) == 1 else 2
        total_seconds = sum(input_durations)

        def report(progress):
            if progress_callback:
                try:
                    progress_callback(progress)
                except Exception:
                    logging.debug("M4B progress callback failed", exc_info=True)

        with tempfile.TemporaryDirectory(prefix=".m4b-", dir=output_path.parent) as temp:
            work = Path(temp)
            encoded = [work / f"chapter-{index}.m4a" for index in range(len(input_files))]
            encode_progress = [0.0] * len(input_files)
            progress_lock = Lock()

            def encode(index, source):
                def update(ratio):
                    with progress_lock:
                        encode_progress[index] = input_durations[index] * ratio
                        report(0.5 * sum(encode_progress) / total_seconds)

                self._encode_chapter_to_aac(
                    source, encoded[index], bitrate_kbps, acx_compliance, ffmpeg,
                    input_durations[index], update, channels=channels,
                )

            max_workers = min(len(input_files), max(1, (os.cpu_count() or 2) - 1))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(encode, index, file) for index, file in enumerate(input_files)]
                for future in futures:
                    future.result()

            # An explicit concat duration makes each marker land on its input boundary.
            durations = [audio_info(file)[0] for file in encoded]
            concat_file = work / "audio.txt"
            chapter_file = work / "chapters.txt"
            cursor = 0.0
            with concat_file.open("w", encoding="utf-8", newline="\n") as concat, chapter_file.open("w", encoding="utf-8", newline="\n") as tags:
                tags.write(";FFMETADATA1\n")
                for index, (file, duration, chapter) in enumerate(zip(encoded, durations, chapter_metadata), start=1):
                    concat.write(f"file '{file.name}'\nduration {duration:.6f}\n")
                    title = str(chapter.get("title") or f"Chapter {index}").replace("\r", " ").replace("\n", " ")
                    # FFmetadata treats a backslash immediately before a newline as continuation.
                    if title.endswith(chr(92)):
                        title += " "
                    title = "".join("\\" + char if char in "\\=;#" else char for char in title)
                    start_ms = round(cursor * 1000)
                    cursor += duration
                    tags.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start_ms}\nEND={round(cursor * 1000)}\ntitle={title}\n")

            result_file = work / "book.m4b"
            command = [
                ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
                "-f", "concat", "-safe", "0", "-i", concat_file.name,
                "-f", "ffmetadata", "-i", chapter_file.name,
            ]
            if cover_art_path:
                command.extend(["-i", _win_long_path(Path(cover_art_path).resolve())])
            if acx_compliance:
                command.extend([
                    "-filter_complex",
                    "anoisesrc=r=44100:color=white:amplitude=0.000316[noise];"
                    "[0:a][noise]amix=inputs=2:weights=1 0.000316:normalize=0:duration=shortest[out]",
                    "-map", "[out]", "-c:a", "aac", "-b:a", f"{bitrate_kbps}k",
                ])
            else:
                command.extend(["-map", "0:a:0", "-c:a", "copy"])
            if cover_art_path:
                command.extend(["-map", "2:v:0", "-c:v", "mjpeg", "-disposition:v", "attached_pic"])
            # FFmpeg's automatic timescale can overflow the QuickTime track on long chapters.
            command.extend(["-map_metadata", "1", "-map_chapters", "1", "-movie_timescale", "1000",
                            "-movflags", "+faststart", "-f", "mp4", "-y", result_file.name])

            report(0.5)
            _run_ffmpeg_progress(
                command, cursor, lambda ratio: report(0.5 + 0.45 * ratio),
                "FFmpeg could not build M4B", cwd=work,
            )

            markers = probe(result_file, "chapter=start_time,end_time:chapter_tags=title").get("chapters", [])
            if len(markers) != len(chapter_metadata) or any(
                float(marker["end_time"]) <= float(marker["start_time"]) or not marker.get("tags", {}).get("title")
                for marker in markers
            ):
                raise RuntimeError("FFmpeg did not write valid chapter markers to the M4B")
            result_file.replace(output_path)
        report(1.0)
        return str(output_path)


def apply_chunk_silence(
    input_path: str,
    output_path: str,
    leading_ms: int = 0,
    trailing_ms: int = 0,
):
    """
    Apply leading and trailing silence to an individual audio chunk.

    Args:
        input_path: Input file path
        output_path: Output file path
        leading_ms: Leading silence in milliseconds
        trailing_ms: Trailing silence in milliseconds
    """
    if leading_ms <= 0 and trailing_ms <= 0:
        # No silence needed, just copy the file
        import shutil
        shutil.copy(input_path, output_path)
        return

    logging.info(f"Applying chunk silence: leading={leading_ms}ms, trailing={trailing_ms}ms")

    audio = AudioSegment.from_file(input_path)

    # Add leading silence if specified
    if leading_ms > 0:
        leading_silence = AudioSegment.silent(duration=leading_ms)
        audio = leading_silence + audio

    # Add trailing silence if specified
    if trailing_ms > 0:
        trailing_silence = AudioSegment.silent(duration=trailing_ms)
        audio = audio + trailing_silence

    # Export
    audio.export(output_path, format="wav")
    logging.info(f"Silence applied, saved to {output_path}")


def get_audio_duration(file_path: str) -> float:
    """
    Get the duration of an audio file in seconds (module-level helper).

    Args:
        file_path: Path to audio file

    Returns:
        Duration in seconds
    """
    audio = AudioSegment.from_file(file_path)
    return len(audio) / 1000.0  # pydub returns milliseconds
