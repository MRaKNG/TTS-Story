"""Validate, schedule and persist Library regeneration requests."""

from __future__ import annotations

from datetime import datetime
import re
import json
import logging
from pathlib import Path


_JOURNAL_NAME = "review_regeneration.jsonl"
FISH_REVIEW_MAX_PARALLEL = 5


def fish_review_workers(config: dict) -> int:
    try:
        return max(1, min(FISH_REVIEW_MAX_PARALLEL, int(config.get("fish_audio_max_parallel", 1))))
    except (ValueError, TypeError, OverflowError):
        return 1


def normalize_voice_payload(raw_payload: dict | None) -> dict | None:
    if not isinstance(raw_payload, dict):
        return None
    cleaned = {}
    for key, value in raw_payload.items():
        if value is None:
            continue
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed:
                continue
            cleaned[key] = trimmed
            continue
        cleaned[key] = value
    return cleaned or None


def validate_review_emotion_strength(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError("Emotion strength must be a number between 0 and 1.")
    return float(value)


def build_regeneration_tasks(job: dict, requests: list, *, retry: bool) -> dict:
    """Validate the entire batch before changing the queue or writing the journal."""
    default_engine = (job.get("config_snapshot") or {}).get("tts_engine")
    tasks = job.get("regen_tasks", {})
    valid_chunks = {chunk.get("id"): chunk for chunk in job.get("chunks") or []}
    queued = {}
    requested_at = datetime.now().isoformat()
    for request_data in requests:
        chunk_id = request_data.get("chunk_id")
        if not isinstance(chunk_id, str) or not chunk_id.strip():
            raise ValueError("A chunk ID is required.")
        if chunk_id in queued:
            raise ValueError(f"Chunk {chunk_id} was selected more than once.")
        previous = tasks.get(chunk_id) or {}
        chunk = valid_chunks.get(chunk_id) or {}
        if job.get("chunks") is not None and not chunk:
            raise ValueError("Chunk not found.")
        if previous.get("status") in {"queued", "running"}:
            raise ValueError(f"Chunk {chunk_id} is already in the regeneration queue.")
        if retry:
            if previous.get("status") not in {"failed", "cancelled"}:
                raise ValueError(f"Chunk {chunk_id} has no failed or cancelled request to retry.")
            request_data = {**previous, "text": previous.get("text") or chunk.get("text")}
        text = request_data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Chunk {chunk_id} does not have text to regenerate.")
        engine = request_data.get("engine")
        if isinstance(engine, str):
            engine = engine.strip()
        engine = engine or default_engine or chunk.get("engine")
        if engine is not None and not isinstance(engine, str):
            raise ValueError("The engine name must be text.")
        engine = engine.strip().lower() if engine else None
        strength = request_data.get("emotion_strength")
        if strength is not None:
            strength = validate_review_emotion_strength(strength)
            if engine != "index_tts":
                raise ValueError("Emotion strength override is supported only by IndexTTS.")
        direction = request_data.get("delivery_instruction")
        if direction is not None and (not isinstance(direction, str) or re.search(r"\[/?(?:direction|emotion)\]", direction, re.IGNORECASE)):
            raise ValueError("Enter voice direction without [direction] tags.")

        queued[chunk_id] = {
            "status": "queued", "requested_at": requested_at, "error": None,
            "text": text.strip(), "voice": normalize_voice_payload(request_data.get("voice")),
            "engine": engine, "delivery_instruction": direction, "emotion_strength": strength,
        }
    return queued


def reserve_regeneration_tasks(tasks: dict, control: dict) -> list:
    """Reserve independent Fish and local slots while the caller owns the queue lock."""
    work = []
    dispatched = control.setdefault("dispatched", {})
    slots = {
        True: control.get("fish_workers", 1) - sum(task.get("engine") == "fish_audio" for task in dispatched.values()),
        False: 1 - sum(task.get("engine") != "fish_audio" for task in dispatched.values()),
    }
    for chunk_id, task in tasks.items():
        if not any(count > 0 for count in slots.values()):
            break
        if task.get("status") != "queued" or chunk_id in dispatched:
            continue
        fish = task.get("engine") == "fish_audio"
        if slots[fish] <= 0:
            continue
        slots[fish] -= 1
        dispatched[chunk_id] = task
        work.append((fish, chunk_id, task))
    return work


def append_regeneration_tasks(job_dir: Path, tasks: dict) -> None:
    if not tasks:
        return
    record = json.dumps(tasks, ensure_ascii=False).encode("utf-8") + b"\n"
    with (job_dir / _JOURNAL_NAME).open("a+b") as journal:
        # A crash can leave a partial JSON object, even halfway through a UTF-8 character.
        if journal.tell():
            journal.seek(-1, 2)
            if journal.read(1) != b"\n":
                journal.write(b"\n")
        journal.write(record)


def load_regeneration_tasks(job_dir: Path, valid_chunk_ids: set) -> dict:
    journal_path = job_dir / _JOURNAL_NAME
    tasks = {}
    if journal_path.is_file():
        with journal_path.open("rb") as journal:
            for line in journal:
                try:
                    records = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logging.warning("Ignoring an incomplete Library regeneration journal entry in %s", job_dir)
                    continue
                if isinstance(records, dict):
                    tasks.update((key, value) for key, value in records.items()
                                 if key in valid_chunk_ids and isinstance(value, dict))
    for task in tasks.values():
        if task.get("status") == "running":
            task["status"] = "queued"
    return tasks
