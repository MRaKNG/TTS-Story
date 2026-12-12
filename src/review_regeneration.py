"""Persist Library regeneration requests and results with each recording."""

import json
import logging
from pathlib import Path


_JOURNAL_NAME = "review_regeneration.jsonl"


def append_regeneration_tasks(job_dir: Path, tasks: dict) -> None:
    if not tasks:
        return
    with (job_dir / _JOURNAL_NAME).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(tasks, ensure_ascii=False) + "\n")


def load_regeneration_tasks(job_dir: Path, valid_chunk_ids: set) -> dict:
    journal_path = job_dir / _JOURNAL_NAME
    tasks = {}
    if journal_path.is_file():
        with journal_path.open(encoding="utf-8") as journal:
            for line in journal:
                try:
                    records = json.loads(line)
                except json.JSONDecodeError:
                    logging.warning("Ignoring an incomplete Library regeneration journal entry in %s", job_dir)
                    continue
                if isinstance(records, dict):
                    tasks.update((key, value) for key, value in records.items()
                                 if key in valid_chunk_ids and isinstance(value, dict))
    for task in tasks.values():
        if task.get("status") == "running":
            task["status"] = "queued"
    return tasks
