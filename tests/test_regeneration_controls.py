import app as module


def test_cancel_skips_queued_work_and_allows_new_work(monkeypatch):
    pending = []
    rendered = []
    monkeypatch.setattr(module, 'jobs', {'test': {'regen_tasks': {}}})
    monkeypatch.setattr(module, 'chunk_regen_controls', {})
    monkeypatch.setattr(module.chunk_regen_executor, 'submit', lambda task: pending.append(task))
    monkeypatch.setattr(module, '_perform_chunk_regeneration', lambda *a, **kw: rendered.append(a))
    module._schedule_chunk_regeneration('test', 'one', 'Hello')
    client = module.app.test_client()
    assert client.post('/api/library/test/regeneration-control', json={'action': 'pause'}).get_json()['paused']
    assert client.get('/api/library/test/regeneration-control').get_json()['paused']
    assert not client.post('/api/library/test/regeneration-control', json={'action': 'resume'}).get_json()['paused']
    response = client.post('/api/library/test/regeneration-control', json={'action': 'cancel'})
    assert response.status_code == 200
    assert module.jobs['test']['regen_tasks']['one']['status'] == 'cancelled'
    pending.pop(0)()
    assert rendered == []
    module._schedule_chunk_regeneration('test', 'two', 'Again')
    pending.pop(0)()
    assert len(rendered) == 1
    assert client.post('/api/library/test/regeneration-control', json={'action': 'invalid'}).status_code == 400


def test_cancel_keeps_running_chunk(monkeypatch):
    monkeypatch.setattr(module, 'jobs', {'test': {'regen_tasks': {'one': {'status': 'running'}, 'two': {'status': 'queued'}}}})
    monkeypatch.setattr(module, 'chunk_regen_controls', {})
    response = module.app.test_client().post('/api/library/test/regeneration-control', json={'action': 'cancel'})
    assert response.status_code == 200
    assert module.jobs['test']['regen_tasks']['one']['status'] == 'running'
    assert module.jobs['test']['regen_tasks']['two']['status'] == 'cancelled'


def test_fish_batch_limits_dispatch_and_retries_only_the_failed_request(monkeypatch, tmp_path):
    from src.review_regeneration import load_regeneration_tasks

    job_id = 'book'
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    chunks = [{'id': str(index), 'text': f'Old line {index}'} for index in range(7)]
    job = {'chunks': chunks, 'regen_tasks': {}, 'job_dir': str(job_dir), 'review_mode': True,
           'config_snapshot': {'tts_engine': 'fish_audio'}}
    pending = []
    rendered = []
    monkeypatch.setattr(module, 'OUTPUT_DIR', tmp_path)
    monkeypatch.setattr(module, 'jobs', {job_id: job})
    monkeypatch.setattr(module, 'chunk_regen_controls', {})
    monkeypatch.setattr(module, 'load_config', lambda: {'fish_audio_max_parallel': 4})
    monkeypatch.setattr(module.fish_chunk_regen_executor, 'submit', pending.append)

    def perform(job_id, chunk_id, text, **kwargs):
        rendered.append((chunk_id, text, kwargs['voice_override']))
        if chunk_id == '2' and len([entry for entry in rendered if entry[0] == '2']) == 1:
            raise RuntimeError('Test timeout')

    monkeypatch.setattr(module, '_perform_chunk_regeneration', perform)
    client = module.app.test_client()
    url = f'/api/jobs/{job_id}/review/regen-batch'
    requests = [{'chunk_id': chunk['id'], 'text': f"New line {chunk['id']}", 'voice': {'voice': 'new-id'}}
                for chunk in chunks]
    assert client.post(url, json={'chunks': requests}).status_code == 200
    assert len(pending) == 4
    pending.pop(0)()
    assert len(pending) == 4

    control = f'/api/library/{job_id}/regeneration-control'
    assert client.post(control, json={'action': 'pause'}).get_json()['paused']
    while pending:
        pending.pop(0)()
    assert [entry[0] for entry in rendered] == ['0']
    assert not client.post(control, json={'action': 'resume'}).get_json()['paused']
    while pending:
        pending.pop(0)()
    saved = load_regeneration_tasks(job_dir, {chunk['id'] for chunk in chunks})
    assert saved['2']['status'] == 'failed'
    assert saved['2']['error'] == 'Test timeout'

    before_retry = len(rendered)
    job['regen_tasks'] = saved
    assert client.post(url, json={'retry_chunk_ids': ['2']}).get_json()['chunk_ids'] == ['2']
    pending.pop(0)()
    assert rendered[before_retry:] == [('2', 'New line 2', {'voice': 'new-id'})]
    assert job['regen_tasks']['2']['status'] == 'completed'


def test_partial_utf8_journal_record_does_not_hide_the_next_result(tmp_path):
    from src.review_regeneration import append_regeneration_tasks, load_regeneration_tasks

    append_regeneration_tasks(tmp_path, {"a": {"status": "running", "text": "Первая"}})
    with (tmp_path / "review_regeneration.jsonl").open("ab") as journal:
        journal.write(b'{"b":{"text":"\xd0')
    append_regeneration_tasks(tmp_path, {"b": {"status": "completed"}, "old": {"status": "failed"}})
    restored = load_regeneration_tasks(tmp_path, {"a", "b"})
    assert restored == {"a": {"status": "queued", "text": "Первая"}, "b": {"status": "completed"}}


def test_duplicate_batch_is_rejected_before_any_work_is_queued(monkeypatch, tmp_path):
    job = {"job_dir": str(tmp_path), "review_mode": True, "chunks": [{"id": "one"}]}
    monkeypatch.setattr(module, "jobs", {"batch": job})
    client = module.app.test_client()
    line = {"chunk_id": "one", "text": "Replacement"}
    response = client.post("/api/jobs/batch/review/regen-batch", json={"chunks": [line, line]})
    assert response.status_code == 400
    assert "regen_tasks" not in job
    assert not list(tmp_path.iterdir())
    assert client.post("/api/jobs/batch/review/regen", json={"chunk_id": 7}).status_code == 400
    assert client.post("/api/library/batch/regeneration-control", json={"action": []}).status_code == 400


def test_fish_capacity_is_bounded_and_independent_from_local_inference(monkeypatch):
    from src.review_regeneration import fish_review_workers, reserve_regeneration_tasks

    assert fish_review_workers({"fish_audio_max_parallel": "invalid"}) == 1
    assert fish_review_workers({"fish_audio_max_parallel": 99}) == 5
    monkeypatch.setattr(module, "load_config", lambda: {"fish_audio_max_parallel": 2})
    config = module._hydrate_config_secrets({"tts_engine": "fish_audio", "fish_audio_max_parallel": 1})
    tasks = {i: {"engine": "fish_audio" if i < 4 else "kokoro", "status": "queued"} for i in range(6)}
    control = {"fish_workers": fish_review_workers(config)}
    assert [i for _, i, _ in reserve_regeneration_tasks(tasks, control)] == [0, 1, 4]
    assert reserve_regeneration_tasks(tasks, control) == []


def test_restart_refuses_during_library_render(monkeypatch):
    monkeypatch.setattr(module, "_engine_management_request_allowed", lambda **kw: True)
    monkeypatch.setenv("TTS_STORY_RESTARTABLE", "1")
    monkeypatch.setattr(module, "current_job_ids", set())
    monkeypatch.setattr(module, "current_job_id", None)
    monkeypatch.setattr(module, "ENGINE_INSTALL_JOBS", {})
    monkeypatch.setattr(module, "jobs", {"job": {"regen_tasks": {"a": {"status": "running"}}}})
    monkeypatch.setattr(module, "_exit_for_supervised_restart", lambda: None)
    response = module.app.test_client().post("/api/system/restart")
    assert response.status_code == 409
