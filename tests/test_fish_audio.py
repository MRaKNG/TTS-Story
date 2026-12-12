import base64
import io
import queue
import subprocess
import threading
import uuid
import wave
from pathlib import Path

import msgpack
import pytest
import requests

import app as story
from src.engines import fish_audio_engine as fish
from src.system_tools import find_system_tool


def sample_wav(seconds=0.1):
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\x23\x07\xe7\xf8" * int(12000 * seconds))
    return output.getvalue()


class ResponseStub:
    def __init__(self, status=200, content=None, headers=None):
        self.status_code = status
        self.content = sample_wav() if content is None else content
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, chunk_size):
        yield self.content


def make_engine(tmp_path, transport, **settings):
    return fish.FishAudioEngine(
        {"fish_audio_api_key": uuid.uuid4().hex, **settings},
        prompt_dir=tmp_path, transcript_lookup=lambda path: "",
        request_func=transport, sleep_func=lambda _: None,
    )


def test_native_auth_header_and_voice_id(tmp_path):
    calls = []

    def transport(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return ResponseStub()

    engine = make_engine(tmp_path, transport, fish_audio_speed=1.1)
    engine.check_connection()
    audio = engine.generate_audio("Добрый вечер.", voice="existing-voice-id", speed=1.2,
                                  voice_options={"delivery_instruction": "шёпотом"})
    assert audio[:4] == b"RIFF"
    method, url, params = calls[0]
    assert (method, url) == ("GET", "https://api.fish.audio/apikey/self")
    assert params["headers"]["Authorization"].startswith("Bearer ")
    assert "model" not in params["headers"]
    method, url, params = calls[1]
    assert (method, url) == ("POST", "https://api.fish.audio/v1/tts")
    assert params["headers"]["model"] == "s3-pro-free"
    assert params["allow_redirects"] is False
    assert params["json"] == {
        "text": "[whispering] Добрый вечер.", "format": "wav", "reference_id": "existing-voice-id",
        "latency": "normal", "prosody": {"speed": pytest.approx(1.32)},
    }


@pytest.mark.parametrize("given,expected", [
    ("шёпот", "whispering"), ("крик", "shouting"), ("смех", "laughing"),
    ("страх", "scared"), ("гнев", "angry"), ("печаль", "sad"),
    ("сарказм", "sarcastic"), ("удивление", "surprised"),
    ("спокойное повествование", "calm narration"), ("with restrained hope", "with restrained hope"),
])
def test_delivery_cues_are_encoded_separately(given, expected):
    manuscript = "Да. [Вставка] <whisper>"
    assert fish._direct_text(manuscript, given, "s3-pro-free") == f"[{expected}] Да. ⟦Вставка⟧ ‹whisper›"
    assert manuscript == "Да. [Вставка] <whisper>"


def test_inline_reference_requires_transcript_and_library_path(tmp_path):
    calls = []

    def transport(_method, _url, **kwargs):
        calls.append(kwargs)
        return ResponseStub()

    voice = sample_wav()
    (tmp_path / "designed.wav").write_bytes(voice)
    engine = make_engine(tmp_path, transport)
    with pytest.raises(fish.FishAudioError, match="exact transcript"):
        engine.generate_audio("Фраза.", audio_prompt_path="designed.wav")
    with pytest.raises(fish.FishAudioError, match="library"):
        engine.generate_audio("Фраза.", audio_prompt_path=str(tmp_path / "designed.wav"))
    with pytest.raises(fish.FishAudioError, match="reference recording"):
        engine.generate_audio("Фраза.", voice_options={"fish_audio_source": "sample"})
    assert not calls

    engine.generate_audio("Фраза.", voice="old-id", audio_prompt_path="designed.wav",
                          voice_options={"prompt_text": "Текст образца."})
    assert calls[0]["headers"]["Content-Type"] == "application/msgpack"
    payload = msgpack.unpackb(calls[0]["data"], raw=False)
    assert payload["references"] == [{"audio": voice, "text": "Текст образца."}]
    assert "reference_id" not in payload


@pytest.mark.parametrize("extension", ["m4a", "ogg"])
def test_imported_voice_prompt_is_converted_to_a_supported_reference(tmp_path, extension):
    ffmpeg = find_system_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is required for imported audio conversion.")
    path = tmp_path / f"imported.{extension}"
    subprocess.run(
        [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", str(path)],
        input=sample_wav(), capture_output=True, check=True,
    )
    calls = []

    def transport(*args, **kwargs):
        calls.append(msgpack.unpackb(kwargs["data"], raw=False))
        return ResponseStub()

    engine = make_engine(tmp_path, transport)
    engine.generate_audio("Проверка.", audio_prompt_path=path.name, voice_options={"prompt_text": "Sample."})
    assert calls[0]["references"][0]["audio"][:4] == b"RIFF"
    assert calls[0]["references"][0]["text"] == "Sample."


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422, 302])
def test_permanent_errors_are_safe_and_not_retried(tmp_path, status):
    calls = []

    def transport(*args, **kwargs):
        calls.append(kwargs)
        return ResponseStub(status, b"Echoed user secret and reference audio")

    engine = make_engine(tmp_path, transport)
    with pytest.raises(fish.FishAudioError) as failure:
        engine.generate_audio("Текст.")
    assert failure.value.status == status
    assert "secret" not in str(failure.value)
    assert len(calls) == 1
    assert calls[0]["headers"]["model"] == "s3-pro-free"


def test_retries_network_timeout_and_server_failure_on_same_model(tmp_path):
    calls = []
    responses = iter([requests.Timeout("confidential"), ResponseStub(503), ResponseStub()])
    delays = []

    def transport(_method, _url, **kwargs):
        calls.append(kwargs)
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    engine = make_engine(tmp_path, transport)
    engine._sleep = delays.append
    engine.generate_audio("Проверка.")
    assert [call["headers"]["model"] for call in calls] == ["s3-pro-free"] * 3
    assert sum(delays) == 3.0
    assert calls[0]["timeout"] == (10, 120)


@pytest.mark.parametrize("status,retries,count", [(402, 2, 1), (429, 2, 3), (429, 0, 1)])
def test_quota_and_rate_limits_never_switch_models(tmp_path, status, retries, count):
    calls = []

    def transport(*args, **kwargs):
        calls.append(kwargs["headers"]["model"])
        return ResponseStub(status)

    engine = make_engine(tmp_path, transport, fish_audio_max_retries=retries)
    with pytest.raises(fish.FishAudioLimit) as failure:
        engine.generate_audio("Лимит.")
    assert failure.value.status == status
    assert calls == ["s3-pro-free"] * count


@pytest.mark.parametrize("format,content", [("wav", b""), ("wav", b"error"), ("pcm", b"\x10")])
def test_rejects_empty_or_invalid_audio(tmp_path, format, content):
    engine = make_engine(tmp_path, lambda *args, **kwargs: ResponseStub(content=content), fish_audio_format=format)
    with pytest.raises(fish.FishAudioError, match="empty or unreadable"):
        engine.generate_audio("Проверка.")


def test_api_pcm_is_converted_to_exportable_wav(tmp_path):
    calls = []
    raw = b"\x12\x04" * 2400

    def transport(*args, **kwargs):
        calls.append(kwargs["json"])
        return ResponseStub(content=raw)

    engine = make_engine(tmp_path, transport, fish_audio_format="pcm")
    audio = engine.generate_audio("Проверка PCM.")
    with wave.open(io.BytesIO(audio), "rb") as result:
        assert result.getframerate() == 24000
        assert result.getnframes() == 2400
    assert calls[0]["format"] == "pcm" and calls[0]["sample_rate"] == 24000


@pytest.mark.parametrize("format,encoder", [("mp3", "mp3"), ("opus", "opus")])
def test_compressed_api_formats_use_the_existing_wav_pipeline(tmp_path, format, encoder):
    ffmpeg = find_system_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is required for compressed output.")
    audio = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
         "-f", encoder, "pipe:1"],
        input=sample_wav(), capture_output=True, check=True,
    ).stdout
    engine = make_engine(tmp_path, lambda *args, **kwargs: ResponseStub(content=audio), fish_audio_format=format)
    assert engine.generate_audio("Проверка формата.")[:4] == b"RIFF"


def test_paid_or_unknown_model_requires_model_specific_opt_in(tmp_path):
    for model in ["s3-pro", "custom-model"]:
        with pytest.raises(fish.FishAudioError, match="Free Only"):
            make_engine(tmp_path, None, fish_audio_model=model, fish_audio_paid_model_ack=model)
        with pytest.raises(fish.FishAudioError, match="Confirm possible"):
            make_engine(tmp_path, None, fish_audio_model=model, fish_audio_free_only=False,
                        fish_audio_paid_model_ack="other-model")
        engine = make_engine(tmp_path, None, fish_audio_model=model, fish_audio_free_only=False,
                             fish_audio_paid_model_ack=model)
        assert engine.model == model


def test_parallel_results_survive_limit_even_after_out_of_order_success(tmp_path):
    calls = []
    second_started = threading.Event()
    successful = False

    def transport(_method, _url, **kwargs):
        text = kwargs["json"]["text"]
        calls.append(text)
        if text == "Первый." and not successful:
            assert second_started.wait(5)
            return ResponseStub(429)
        if text == "Второй.":
            second_started.set()
        return ResponseStub()

    engine = make_engine(tmp_path, transport, fish_audio_max_parallel=2, fish_audio_max_retries=0)
    segments = [{"speaker": "narrator", "chunks": ["Первый.", "Второй.", "Третий."]}]
    callbacks = []

    def run():
        return engine.generate_batch(segments, {}, tmp_path / "checkpoints", parallel_workers=2,
                                     checkpoint_indices=[10, 11, 12], chunk_cb=lambda i, *_: callbacks.append(i))

    with pytest.raises(fish.FishAudioLimit):
        run()
    assert not callbacks
    assert sorted(calls) == sorted(["Первый.", "Второй."])
    assert len(list((tmp_path / "checkpoints").glob("*.wav"))) == 1
    successful = True
    engine._gate.retry_at = 0
    assert len(run()) == 3
    assert calls.count("Второй.") == 1 and calls.count("Первый.") == 2
    assert callbacks == [0, 1, 2]


@pytest.fixture
def app_stubs(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    storage = tmp_path / "prompts"
    storage.mkdir()
    monkeypatch.setattr(story, "CONFIG_FILE", config_path)
    monkeypatch.setattr(story, "OUTPUT_DIR", tmp_path / "audio")
    monkeypatch.setattr(story, "VOICE_PROMPT_DIR", storage)
    monkeypatch.setattr(story, "CHATTERBOX_VOICE_REGISTRY", tmp_path / "voices.json")
    monkeypatch.setattr(story, "_voice_prompt_transcript_cache", None)
    monkeypatch.setattr(story, "jobs", {})
    monkeypatch.setattr(story, "pause_flags", {})
    monkeypatch.setattr(story, "cancel_flags", {})
    monkeypatch.setattr(story, "cancel_events", {})
    monkeypatch.setattr(story, "tts_engine_instances", {})
    monkeypatch.setattr(story, "engine_config_signatures", {})
    monkeypatch.setattr(story, "job_queue", queue.Queue())
    monkeypatch.setattr(story, "start_worker_thread", lambda: None)
    monkeypatch.setattr(story, "JOBS_DATA_DIR", tmp_path / "jobs")
    monkeypatch.setattr(story, "JOBS_DB_PATH", tmp_path / "jobs.db")
    story._init_jobs_db()
    key = uuid.uuid4().hex
    story.save_config({"fish_audio_api_key": key, "fish_audio_max_retries": 0})
    return story.app.test_client(), key


def test_flask_settings_keep_key_private_and_enforce_spending(app_stubs, monkeypatch):
    client, key = app_stubs
    monkeypatch.setattr(fish.requests, "request", lambda *a, **k: ResponseStub(content=b"{}"))
    settings = client.get("/api/settings").get_json()["settings"]
    assert settings["fish_audio_key_configured"]
    assert settings["fish_audio_api_key"] == ""
    assert key not in str(story._redact_config_secrets(story.load_config()))
    assert client.post("/api/fish-audio/test-connection").status_code == 200
    assert client.post("/api/settings", json={"fish_audio_model": "s3-pro"}).status_code == 400
    assert client.post("/api/settings", json={"fish_audio_model": "custom", "fish_audio_free_only": False}).status_code == 400
    assert story.load_config()["fish_audio_model"] == "s3-pro-free"
    assert client.post("/api/settings", json={"fish_audio_base_url": "https://example.test"}).status_code == 200
    assert not story.load_config()["fish_audio_api_key"]


@pytest.mark.parametrize("pause_kind", ["quota", "manual"])
@pytest.mark.parametrize("provider", ["native", "openrouter"])
def test_qwen_sample_two_speaker_job_pause_resume_and_regeneration(app_stubs, monkeypatch, pause_kind, provider):
    client, key = app_stubs
    openrouter = provider == "openrouter"
    expected_url = "https://openrouter.ai/api/v1/audio/speech" if openrouter else "https://api.fish.audio/v1/tts"
    expected_model = "fish-audio/s3-pro:free" if openrouter else "s3-pro-free"
    text_field = "input" if openrouter else "text"
    voice_field = "voice" if openrouter else "reference_id"
    if openrouter:
        key = uuid.uuid4().hex
        assert client.post("/api/settings", json={
            "fish_audio_provider": provider, "fish_audio_openrouter_api_key": key,
        }).status_code == 200
        settings = client.get("/api/settings").get_json()["settings"]
        assert settings["fish_audio_openrouter_key_configured"]
        assert settings["fish_audio_openrouter_api_key"] == ""
        assert key not in str(story._redact_config_secrets(story.load_config()))
        assert client.post("/api/fish-audio/test-connection", json={
            "fish_audio_expected_provider": "native",
        }).status_code == 409
    reference_text = "Слова из эталонной записи."
    saved = story._save_voice_design_payload({
        "name": "Design Voice", "text": reference_text, "language": "Russian",
        "cleanup_applied": True, "audio_base64": base64.b64encode(sample_wav(12)).decode(),
    })
    reference_name = saved["prompt_path"]
    calls = []
    interrupted = False

    def transport(method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == f"Bearer {key}"
        if method == "GET":
            assert url == "https://openrouter.ai/api/v1/key"
            return ResponseStub(content=b"{}")
        assert url == expected_url
        payload = msgpack.unpackb(kwargs["data"], raw=False) if "data" in kwargs else kwargs["json"]
        model = payload["model"] if openrouter else kwargs["headers"]["model"]
        if openrouter:
            assert "model" not in kwargs["headers"]
            assert payload["response_format"] == "mp3"
            assert payload["provider"] == {"only": ["fish-audio"]}
        calls.append((model, payload))
        if not interrupted:
            if pause_kind == "quota" and payload.get(voice_field) == "hosted-character":
                return ResponseStub(429)
            if pause_kind == "manual" and payload[text_field] == "[whispering] Ночь опустилась.":
                assert client.post(f"/api/jobs/{job_id}/pause").status_code == 200
        return ResponseStub()

    monkeypatch.setattr(fish.requests, "request", transport)
    if openrouter:
        assert client.post("/api/fish-audio/test-connection", json={
            "fish_audio_expected_provider": provider,
        }).status_code == 200
    source = "[direction]шёпот[/direction][narrator]Ночь опустилась.[/narrator]\n"
    source += "[direction]удивление[/direction][hero]Ты вернулся![/hero]"
    assignments = {
        "narrator": {"audio_prompt_path": reference_name, "extra": {"fish_audio_source": "sample"}},
        "hero": {"voice": "hosted-character", "extra": {"fish_audio_source": "id"}},
    }
    preview = client.post("/api/preview", json={
        "tts_engine": "fish_audio", "text": "Проверка.", "audio_prompt_path": reference_name,
        "extra": {"delivery_instruction": "печаль"},
    })
    assert preview.status_code == 200
    assert calls.pop()[1][text_field] == "[sad] Проверка."
    result = client.post("/api/generate", json={
        "text": source, "tts_engine": "fish_audio", "voice_assignments": assignments,
        "review_mode": True, "output_format": "wav",
    })
    assert result.status_code == 200, result.get_json()
    job_id = result.get_json()["job_id"]
    entry = story.jobs[job_id]
    other_provider = "native" if openrouter else "openrouter"
    story.jobs["other-provider"] = {"engine": "fish_audio", "status": "queued",
                                   "config_snapshot": {"fish_audio_provider": other_provider}}
    story._run_queued_job(story.job_queue.get_nowait())
    assert entry["status"] == "paused"
    assert story.jobs["other-provider"]["status"] == "queued"
    if pause_kind == "quota":
        assert "429" in entry["error"]
    else:
        assert len(calls) == 1
    assert entry["processed_chunks"] == 1
    first = Path(entry["chunks"][0]["file_path"])
    original_audio = first.read_bytes()
    assert key not in (Path(entry["job_dir"]) / "job.log").read_text(encoding="utf-8")
    assert calls[0][1][text_field] == "[whispering] Ночь опустилась."
    if openrouter:
        parts = calls[0][1]["input_references"]
        assert parts[0]["input_audio"]["data"].startswith("data:audio/wav;base64,UklGR")
        assert parts[1] == {"type": "text", "text": reference_text}
        assert voice_field not in calls[0][1]
    else:
        assert calls[0][1]["references"][0]["text"] == reference_text
    interrupted = True
    engine = story.get_tts_engine("fish_audio")
    engine._gate.retry_at = 0
    assert client.post(f"/api/jobs/{job_id}/resume").status_code == 200
    story._run_queued_job(story.job_queue.get_nowait())
    assert entry["status"] == "completed"
    assert [c["text"] for c in entry["chunks"]] == ["Ночь опустилась.", "Ты вернулся!"]
    assert first.read_bytes() == original_audio
    assert len(calls) == (3 if pause_kind == "quota" else 2)
    assert calls[-1][1][text_field] == "[surprised] Ты вернулся!"
    assert calls[-1][1][voice_field] == "hosted-character"
    assert all(model == expected_model for model, _ in calls)
    assert client.get(f"/api/download/{job_id}").status_code == 200

    story._perform_chunk_regeneration(job_id, entry["chunks"][0]["id"], "Уже поздно.",
                                      delivery_instruction="сарказм")
    assert calls[-1][1][text_field] == "[sarcastic] Уже поздно."
    if openrouter:
        assert calls[-1][1]["input_references"][1]["text"] == reference_text
    else:
        assert calls[-1][1]["references"][0]["text"] == reference_text



def test_ready_chapters_can_be_played_edited_and_resumed(app_stubs, monkeypatch):
    client, _ = app_stubs
    details_url = ""
    calls = []

    def transport(_method, _url, **kwargs):
        text = kwargs["json"]["text"]
        calls.append(text)
        if "Глава II. " in text and len(calls) == 2:
            response = client.get(details_url)
            job = response.get_json()["job"]
            assert job["status"] == "processing"
            assert [chapter["index"] for chapter in job["working_chapters"]] == [0]
            assert client.post(f"/api/jobs/{job_id}/pause").status_code == 200
        return ResponseStub()

    monkeypatch.setattr(fish.requests, "request", transport)

    class InlineRegeneration:
        def submit(self, function):
            function()

    monkeypatch.setattr(story, "fish_chunk_regen_executor", InlineRegeneration())
    response = client.post("/api/generate", json={
        "tts_engine": "fish_audio", "review_mode": True, "split_by_chapter": True,
        "output_format": "wav", "generate_full_story": True, "section_headings": ["chapter"],
        "text": "Глава I. Рассвет\nЗажглись фонари.\n\n"
                "Глава II. Утро\nОткрылось окно.\n\nГлава III. Полдень\nНачался дождь.",
    })
    assert response.status_code == 200, response.get_json()
    job_id = response.get_json()["job_id"]
    details_url = f"/api/jobs/{job_id}/details?include_text=0"
    story._run_queued_job(story.job_queue.get_nowait())
    details = client.get(details_url).get_json()["job"]
    assert details["status"] == "paused"
    chapter = details["working_chapters"][0]
    job_dir = Path(story.jobs[job_id]["job_dir"])
    assert (job_dir / chapter["relative_path"]).read_bytes().startswith(b"RIFF")
    assert (job_dir / "working_chapters.json").is_file()
    assert not (job_dir / "full_story.wav").exists()

    chunks = client.get(f"/api/jobs/{job_id}/chunks?chapter_index=0").get_json()["chunks"]
    assert len(chunks) == 1
    response = client.post(f"/api/jobs/{job_id}/review/regen", json={
        "chunk_id": chunks[0]["id"], "text": "Утро началось с дождя.",
    })
    assert response.status_code == 200
    refreshed = client.get(details_url).get_json()["job"]["working_chapters"][0]
    assert refreshed["revision"] != chapter["revision"]
    assert client.post(f"/api/jobs/{job_id}/resume").status_code == 200
    story._run_queued_job(story.job_queue.get_nowait())
    assert client.get(details_url).get_json()["job"]["status"] == "completed"
    assert (job_dir / "full_story.wav").is_file()
    assert "Утро началось с дождя." in calls
    assert sum("Зажглись фонари." in text for text in calls) == 1


def test_automatic_working_parts_preserve_speaker_delivery_and_words():
    source = "[direction]whispering[/direction][narrator]" + " ".join(["слово"] * 130) + "[/narrator]"
    hierarchy = story._audio_sections(source, ["chapter"], 50)
    assert hierarchy["automatic"]
    assert len(hierarchy["sections"]) == 3
    segments = [seg for chapter in hierarchy["sections"]
                for seg in story.TextProcessor().process_text(chapter["content"])]
    assert sum(len(seg["text"].split()) for seg in segments) == 130
    assert all(seg["speaker"] == "narrator" and seg["delivery_instruction"] == "whispering" for seg in segments)


def test_quota_blocked_regenerations_resume_without_holding_the_worker(monkeypatch):
    pending = []
    calls = []
    monkeypatch.setattr(story, "jobs", {"fish": {"regen_tasks": {}}, "other": {"regen_tasks": {}}})
    monkeypatch.setattr(story, "chunk_regen_controls", {})
    monkeypatch.setattr(story.chunk_regen_executor, "submit", pending.append)
    monkeypatch.setattr(story.fish_chunk_regen_executor, "submit", pending.append)

    def perform(job_id, chunk_id, *args, **kwargs):
        calls.append((job_id, chunk_id))
        if calls == [("fish", "first")]:
            raise fish.FishAudioLimit("Rate limit reached.", 429)

    monkeypatch.setattr(story, "_perform_chunk_regeneration", perform)
    story._schedule_chunk_regeneration("fish", "first", "First.", engine_override="fish_audio")
    story._schedule_chunk_regeneration("fish", "second", "Second.", engine_override="fish_audio")
    story._schedule_chunk_regeneration("other", "other", "Other.")
    while pending:
        pending.pop(0)()
    assert calls == [("fish", "first"), ("other", "other")]
    client = story.app.test_client()
    control = client.get("/api/library/fish/regeneration-control").get_json()
    assert control["paused"] and control["message"] == "Rate limit reached."
    assert not client.post("/api/library/fish/regeneration-control", json={"action": "resume"}).get_json()["paused"]
    while pending:
        pending.pop(0)()
    assert calls[-2:] == [("fish", "first"), ("fish", "second")]
    assert all(task["status"] == "completed" for task in story.jobs["fish"]["regen_tasks"].values())
