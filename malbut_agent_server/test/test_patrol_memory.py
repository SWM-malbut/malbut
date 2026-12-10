"""Exercise durable visual evidence, retry recovery, owner isolation and dialogue."""

import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from malbut_agent_server.config import Settings
from malbut_agent_server.factory import build_orchestrator
from malbut_agent_server.patrol_memory import PatrolMemoryStore, read_capture
from malbut_agent_server.patrol_observer import OpenAIPatrolObserver, PatrolObservationWorker
from malbut_agent_server.patrol_query import configure_patrol_queries
from malbut_agent_server.providers.openai_responses import OpenAIResponsesProvider
from malbut_agent_server.schemas import AgentDecision, AgentRequest, ProviderResult, RobotState
from malbut_agent_server.service_keys import ManagedKey


ANALYSIS = {'summary': '소파 위에 리모컨이 보인다.', 'objects': [
    {'name': '리모컨', 'location': '소파 위', 'confidence': 'high'}], 'uncertainties': []}
ARGS = {'query': '리모컨', 'since': None, 'until': None, 'limit': 5}


def capture(directory, *, simulated=False, captured_at='2026-10-21T05:00:00+00:00'):
    folder = directory / 'captures'
    folder.mkdir(exist_ok=True)
    identifier = uuid4().hex
    image = b'\xff\xd8offline-transport-fixture\xff\xd9'
    metadata = {
        'version': 1, 'observation_id': identifier, 'patrol_id': uuid4().hex,
        'map_id': 'a' * 64, 'map_frame': 'map', 'room_map': 'home.geojson',
        'camera_frame': 'rgb_optical', 'captured_at': captured_at,
        'image_stamp': {'sec': 1, 'nanosec': 0}, 'simulated': simulated,
        'camera_pose': {'x': 1.0, 'y': 2.0, 'yaw': 0.0}, 'capture_rooms': ['거실'],
        'image_sha256': hashlib.sha256(image).hexdigest(),
    }
    path = folder / (identifier + '.json')
    path.with_suffix('.jpg').write_bytes(image)
    path.write_text(json.dumps(metadata, ensure_ascii=False))
    return path, metadata


@pytest.fixture
def evidence(tmp_path):
    store = PatrolMemoryStore(tmp_path, 'owner')
    path, metadata = capture(tmp_path)
    observer = SimpleNamespace(available=lambda: True, model='fixture',
                               analyze=lambda _metadata, _image: copy.deepcopy(ANALYSIS))
    worker = PatrolObservationWorker(store, observer, autostart=False)
    return store, worker, path, metadata


def test_information_survives_restart_without_raw_photos_and_keep_time_location(evidence):
    store, worker, path, metadata = evidence
    assert worker.run_once()
    assert not worker.run_once()  # No repeated paid analysis after completion.
    reopened = PatrolMemoryStore(store.directory, 'owner')
    result = reopened.search('owner', ARGS)
    item, = result['observations']
    assert item['captured_at'] == metadata['captured_at']
    assert item['capture_rooms'] == ['거실']
    assert item['photo'] is None and item['media_retention'] == 'information_only'
    assert not path.with_suffix('.jpg').exists()
    original = {k: v for k, v in item['objects'][0].items() if k != 'spatial'}
    assert original == ANALYSIS['objects'][0]
    assert item['objects'][0]['spatial']['reason'] == 'legacy_without_depth'
    assert result['counts'] == {'ready': 1}
    assert not reopened.search('owner', dict(ARGS, query='안경'))['observations']
    later = reopened.search('owner', dict(ARGS, since='2026-10-21T15:00:00+09:00'))
    assert not later['observations']
    assert reopened.search('owner', dict(ARGS, since='2026-10-21T13:00:00+09:00'))['observations']
    with pytest.raises(ValueError):
        reopened.search('owner', dict(ARGS, since='2026-10-21T13:00:00'))
    with pytest.raises(PermissionError):
        reopened.search('other-owner', ARGS)
    with pytest.raises(ValueError, match='another robot owner'):
        PatrolMemoryStore(store.directory, 'other-owner')


def test_unchanged_history_does_not_reopen_db_but_new_captures_are_discovered(tmp_path, monkeypatch):
    store = PatrolMemoryStore(tmp_path, 'owner')
    first, _ = capture(tmp_path)
    assert store.ingest() == 1
    assert store.ingest() == 0  # Confirm the directory and DB have settled.
    original = store.connect
    calls = []

    def connect():
        calls.append(True)
        return original()

    monkeypatch.setattr(store, 'connect', connect)
    assert store.ingest() == 0
    assert store.ingest() == 0
    assert calls == []
    second, _ = capture(tmp_path)
    assert store.ingest() == 1
    with original() as connection:
        assert {row[0] for row in connection.execute('SELECT id FROM observations')} == {
            first.stem, second.stem}


def test_ingestion_drains_backlog_and_recovers_after_restart(tmp_path):
    store = PatrolMemoryStore(tmp_path, 'owner')
    for _ in range(130):
        capture(tmp_path)
    assert store.ingest() == 64
    assert store.ingest() == 64
    reopened = PatrolMemoryStore(tmp_path, 'owner')
    assert reopened.ingest() == 2
    assert reopened.ingest() == 0
    with reopened.connect() as connection:
        assert connection.execute('SELECT count(*) FROM observations').fetchone()[0] == 130


def test_capture_committed_during_scan_is_not_hidden_by_idle_cache(tmp_path, monkeypatch):
    from malbut_agent_server import patrol_memory

    store = PatrolMemoryStore(tmp_path, 'owner')
    capture(tmp_path)
    original = patrol_memory.read_capture
    added = []

    def read_and_commit(path):
        result = original(path)
        if not added:
            added.append(capture(tmp_path)[0])
        return result

    monkeypatch.setattr(patrol_memory, 'read_capture', read_and_commit)
    assert store.ingest() == 1
    assert store.ingest() == 1
    with store.connect() as connection:
        assert connection.execute('SELECT 1 FROM observations WHERE id=?',
                                  (added[0].stem,)).fetchone()


def test_external_wal_database_change_invalidates_ingestion_cache(tmp_path):
    import sqlite3

    store = PatrolMemoryStore(tmp_path, 'owner')
    path, _ = capture(tmp_path)
    assert store.ingest() == 1
    external = sqlite3.connect(store.path)
    try:
        external.execute('PRAGMA journal_mode=WAL')
        assert store.ingest() == 0
        external.execute('DELETE FROM observations WHERE id=?', (path.stem,))
        external.commit()
        assert store.ingest() == 1
    finally:
        external.close()


def test_periodic_rescan_recovers_changes_hidden_by_filesystem_timestamps(tmp_path, monkeypatch):
    from malbut_agent_server import patrol_memory

    store = PatrolMemoryStore(tmp_path, 'owner')
    clock = [100.]
    monkeypatch.setattr(patrol_memory.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(store, '_ingest_fingerprint', lambda: ('unchanged',))
    assert store.ingest() == 0
    capture(tmp_path)
    clock[0] += 59
    assert store.ingest() == 0
    clock[0] += 1
    assert store.ingest() == 1


@pytest.mark.parametrize('latest_located', [True, False])
def test_moved_object_keeps_history_and_uses_capture_time_not_analysis_order(
        tmp_path, latest_located):
    """A late analysis of an old photo cannot replace a newer position or uncertainty."""
    store = PatrolMemoryStore(tmp_path, 'owner')
    newer_time, older_time = '2026-10-21T18:30:00+09:00', '2026-10-21T09:00:00+00:00'
    newer, _ = capture(tmp_path, captured_at=newer_time)
    older, _ = capture(tmp_path, captured_at=older_time)
    store.ingest()

    def observation(room, *, located=True):
        return {'summary': '붉은 상자가 보인다.', 'objects': [{
            'name': '붉은 상자', 'location': '사진 가운데', 'confidence': 'high',
            'spatial': {'status': 'located' if located else 'unknown',
                        'region': {'id': room, 'name': room} if located else None,
                        'map_position': None, 'method': 'registered_rgbd',
                        'reason': None if located else 'depth_missing'}}], 'uncertainties': []}

    # New photo is analyzed first; the older workroom image finishes afterward.
    new_analysis = observation('거실', located=latest_located)
    old_analysis = observation('작업실')
    store.complete(newer.stem, new_analysis, 'fixture')
    store.complete(older.stem, old_analysis, 'fixture')
    reopened = PatrolMemoryStore(tmp_path, 'owner')
    arguments = dict(ARGS, query='붉은', limit=5)
    result = reopened.search('owner', arguments)
    new, old = result['observations']
    assert [new['observation_id'], old['observation_id']] == [newer.stem, older.stem]
    assert result['ordering'] == 'captured_at_desc'
    assert result['object_identity'] == 'untracked_visual_descriptions'
    assert new['objects'] == new_analysis['objects']
    assert old['objects'] == old_analysis['objects']
    assert new['patrol_id'] != old['patrol_id']
    # A one-hit latest request still returns unknown rather than skipping to old certainty.
    latest, = reopened.search('owner', dict(arguments, limit=1))['observations']
    assert latest['observation_id'] == newer.stem
    historical, = reopened.search('owner', dict(
        arguments, until=newer_time))['observations']
    assert historical['observation_id'] == older.stem
    with reopened.connect() as connection:
        saved = connection.execute('SELECT analysis FROM observations WHERE id=?',
                                   (older.stem,)).fetchone()[0]
        assert json.loads(saved) == old_analysis


def test_recent_context_catches_changed_descriptions_without_claiming_keyword_match(tmp_path):
    """Different visual wording cannot hide a newer observation behind an exact old hit."""
    store = PatrolMemoryStore(tmp_path, 'owner')
    before, _ = capture(tmp_path, captured_at='2026-10-21T09:00:00+00:00')
    after, _ = capture(tmp_path, captured_at='2026-10-21T09:30:00+00:00')
    store.ingest()
    for path, name in [(before, '붉은 직사각형 물체'), (after, '빨간색 직육면체')]:
        store.complete(path.stem, {'summary': name + '가 보인다.', 'objects': [
            {'name': name, 'location': '중앙', 'confidence': 'high'}],
            'uncertainties': []}, 'fixture')
    options = dict(ARGS, query='붉은')
    result = store.search('owner', options, include_recent_context=True)
    assert [r['observation_id'] for r in result['observations']] == [after.stem, before.stem]
    assert [r['match_kind'] for r in result['observations']] == ['recent_context', 'keyword']
    assert len(json.dumps(result, ensure_ascii=False)) <= 4000
    latest, = store.search(
        'owner', dict(options, limit=1), include_recent_context=True)['observations']
    assert latest['observation_id'] == after.stem
    # No literal match is required, but these remain explicitly unconfirmed candidates.
    for query in ('빨간 상자', '초록색 상자'):
        result = store.search('owner', dict(options, query=query), include_recent_context=True)
        assert len(result['observations']) == 2
        assert all(r['match_kind'] == 'recent_context' for r in result['observations'])
    earlier, = store.search(
        'owner', dict(options, query='빨간 상자', until='2026-10-21T09:20:00+00:00'),
        include_recent_context=True)['observations']
    assert earlier['observation_id'] == before.stem
    with pytest.raises(PermissionError):
        store.search('other', options, include_recent_context=True)
    # Raw deletion is expected; changed observation evidence must still be rejected.
    after.with_suffix('.jpg').unlink(missing_ok=True)
    assert len(store.search('owner', options, include_recent_context=True)['observations']) == 2
    with store.connect() as connection:
        connection.execute("UPDATE patrol_observation_evidence SET analysis_sha256='changed' "
                           'WHERE observation_id=?', (after.stem,))
    result = store.search('owner', dict(options, query='상자'), include_recent_context=True)
    assert [r['observation_id'] for r in result['observations']] == [before.stem]


def test_missing_key_keeps_photo_pending_then_recovers_with_existing_key(evidence):
    store, worker, path, _ = evidence
    worker.observer.available = lambda: False
    assert not worker.run_once()
    assert path.exists() and path.with_suffix('.jpg').exists()
    with store.connect() as connection:
        row = connection.execute('SELECT * FROM observations').fetchone()
        assert row['status'] == 'pending' and row['attempts'] == 0
        assert row['error'] == 'key_unavailable'
        connection.execute('UPDATE observations SET retry_at=0')
    worker.observer.available = lambda: True
    assert worker.run_once()
    assert store.search('owner', ARGS)['counts'] == {'ready': 1}


def test_failures_are_bounded_and_never_stored_as_observations(evidence):
    store, worker, path, _ = evidence

    def fail(*_):
        raise RuntimeError('private transport detail')

    worker.observer.analyze = fail
    for _ in range(3):
        with store.connect() as connection:
            connection.execute('UPDATE observations SET retry_at=0')
        assert worker.run_once()
    assert not worker.run_once()
    result = store.search('owner', ARGS)
    assert result['counts'] == {'failed': 1} and result['observations'] == []
    with store.connect() as connection:
        row = connection.execute('SELECT * FROM observations').fetchone()
        assert row['analysis'] is None and row['error'] == 'analysis_failed'
    assert not path.with_suffix('.jpg').exists()


def test_incomplete_changed_and_simulated_evidence_cannot_be_recalled(evidence):
    store, worker, path, _ = evidence
    capture(store.directory, simulated=True)
    bad, _ = capture(store.directory)
    bad.with_suffix('.jpg').write_bytes(b'changed')
    (store.directory / 'captures' / 'incomplete.json.tmp').write_text('{}')
    worker.run_once()
    assert store.search('owner', ARGS)['counts'] == {'failed': 1, 'ready': 1, 'simulated': 1}
    assert not path.with_suffix('.jpg').exists()
    with store.connect() as connection:
        connection.execute("UPDATE patrol_observation_evidence SET analysis_sha256='changed'")
    assert store.search('owner', ARGS)['observations'] == []


def test_image_symlink_and_tampered_manifest_are_rejected(evidence, tmp_path):
    _, _, path, metadata = evidence
    original = path.with_suffix('.jpg').read_bytes()
    outside = tmp_path / 'outside.jpg'
    outside.write_bytes(original)
    path.with_suffix('.jpg').unlink(missing_ok=True)
    path.with_suffix('.jpg').symlink_to(outside)
    with pytest.raises(ValueError):
        read_capture(path)
    path.with_suffix('.jpg').unlink(missing_ok=True)
    path.with_suffix('.jpg').write_bytes(original)
    metadata['observation_id'] = uuid4().hex
    path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError):
        read_capture(path)


def test_explicit_simulation_database_is_durable_and_cannot_be_used_as_real(tmp_path):
    store = PatrolMemoryStore(tmp_path, 'sim-owner', simulation=True)
    capture(tmp_path, simulated=True)
    capture(tmp_path, simulated=False)
    observer = SimpleNamespace(available=lambda: True, model='local-test-fixture',
                               analyze=lambda _metadata, _image: copy.deepcopy(ANALYSIS))
    worker = PatrolObservationWorker(store, observer, autostart=False)
    assert worker.run_once()
    assert not worker.run_once()
    reopened = PatrolMemoryStore(tmp_path, 'sim-owner', simulation=True)
    result = reopened.search('sim-owner', ARGS)
    assert result['environment'] == 'simulation'
    assert result['counts'] == {'ready': 1, 'real_excluded': 1}
    assert result['observations'][0]['simulated'] is True
    assert result['observations'][0]['analysis_model'] == 'local-test-fixture'
    with pytest.raises(ValueError, match='separate observation directory'):
        PatrolMemoryStore(tmp_path, 'sim-owner')


def test_real_database_cannot_be_repurposed_for_simulation(evidence):
    store, _, _, _ = evidence
    with pytest.raises(ValueError, match='separate observation directory'):
        PatrolMemoryStore(store.directory, 'owner', simulation=True)


def test_inspection_photos_use_one_batch_call_and_credit_exact_saved_views(tmp_path, monkeypatch):
    """Exercise recorder, real batch worker, SQLite and coverage with an offline transport."""
    import numpy as np
    from test_patrol_batch import observer

    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / 'malbut_autonomy/malbut_patrol'))
    from malbut_patrol.coverage import CoverageGrid, CoveragePlanner, CoverageProfile
    from malbut_patrol.inspection import InspectionCalibration, InspectionEvidence
    from malbut_patrol.photo_recorder import PhotoRecorder

    path = tmp_path / 'synthetic-calibration.json'
    path.write_text(json.dumps({
        'version': 1, 'validated': True, 'simulated': True, 'range_m': 1,
        'analysis_batch': 'patrol_images_v1',
        'calibration_kind': 'object_presence', 'model': 'fixture-vision',
        'camera': {'width': 640, 'height': 400, 'hfov_rad': 1.2, 'height_m': .12}}))
    calibration = InspectionCalibration(path, True)
    grid = CoverageGrid(np.zeros((30, 30)), .1, 0, 0)
    recorder = PhotoRecorder(tmp_path, inspection=True)
    store = PatrolMemoryStore(tmp_path, 'owner', simulation=True)
    calls = []
    worker = PatrolObservationWorker(store, observer(calls), autostart=False)
    try:
        camera = calibration.camera_record(640, 400, 1.2, .12)
        image = SimpleNamespace(width=640, height=400, step=1920, encoding='rgb8',
                                data=bytes([120] * 640 * 400 * 3),
                                header=SimpleNamespace(frame_id='optical',
                                                       stamp=SimpleNamespace(sec=1, nanosec=0)))
        planner = CoveragePlanner(grid, CoverageProfile(1, .95, .5), (1.5, 1.5),
                                  require_room_entry=False)
        evidence = None
        for batch in range(2):
            recorder.begin(grid, 'map', '',
                           inspection_of=evidence.run['patrol_id'] if evidence else None)
            run, _ = recorder.evidence()
            if evidence is None:
                evidence = InspectionEvidence(tmp_path, calibration, run)
            else:
                evidence.register_batch(run)
            for yaw in (0., 1.):
                recorder._last_capture = 0
                assert recorder.offer(image, x=1.5, y=1.5, yaw=yaw+batch*2,
                                      room_names=[], phase='OBSERVING',
                                      simulated=True, inspection=camera)
            deadline = time.monotonic() + 5
            while recorder.status()['saved'] != 2 and time.monotonic() < deadline:
                time.sleep(.01)
            assert recorder.status()['saved'] == 2 and not recorder.status()['batch_ready']
            _, references = recorder.evidence()
            assert not evidence.poll(references)
            # An unsealed batch must never fall back to individual image inference.
            assert not worker.run_once() and len(calls) == batch
            recorder.finish()
            while not recorder.status()['batch_ready'] and time.monotonic() < deadline:
                time.sleep(.01)
            assert recorder.status()['batch_ready'] and recorder.evidence()[1] == references
            assert worker.run_once()
            from malbut_agent_server.patrol_media import read_media

            for reference in references:
                source = tmp_path / 'captures' / (reference['observation_id'] + '.json')
                with pytest.raises(FileNotFoundError):
                    read_media(source, '.jpg', 4 * 1024 * 1024)
            views = evidence.poll(references)
            assert len(views) == 2 and len(calls) == batch+1
            for view in views:
                planner.mark_observed(*view)
            assert planner.observed_area_m2 > 0
            assert not worker.run_once() and len(calls) == batch+1
        assert len(evidence.references) == len(evidence.credited) == 4
        assert len(evidence.runs) == 2
        assert not evidence.poll([], verify_all=True)
        with store.connect() as connection:
            rows = connection.execute('SELECT * FROM observations').fetchall()
        assert len(rows) == 4
        assert all(row['status'] == 'ready' for row in rows)
        assert all(json.loads(row['metadata'])['analysis_batch'] == 'patrol_images_v1'
                   for row in rows)
        first = next(iter(evidence.references))
        assert not list(tmp_path.rglob('*.jpg'))
        with store.connect() as connection:
            connection.execute("UPDATE patrol_observation_evidence SET analysis_sha256='changed' "
                               'WHERE observation_id=?', (first,))
        with pytest.raises(ValueError, match='Observation evidence integrity mismatch'):
            evidence.poll([], verify_all=True)
    finally:
        worker.close()
        recorder.close()


def test_vision_uses_rotated_managed_key_and_sends_image_without_tools(tmp_path):
    environment = {'OPENAI_API_KEY': 'offline-first-key'}
    key = ManagedKey('openai', environ=environment, directory=tmp_path)
    calls = []

    def transport(url, headers, payload, timeout):
        assert url == 'https://api.openai.com/v1/responses' and timeout == 30
        assert not payload['store'] and not payload.get('tools')
        assert payload['input'][0]['content'][1]['type'] == 'input_image'
        assert payload['input'][0]['content'][1]['image_url'].startswith('data:image/jpeg;base64,')
        calls.append(headers['Authorization'])
        return {'status': 'completed', 'output': [{'type': 'message', 'content': [
            {'type': 'output_text', 'text': json.dumps(ANALYSIS)}]}]}

    observer = OpenAIPatrolObserver(key, 'configured-vision-model', 'https://api.openai.com/v1',
                                    transport=transport)
    metadata = {'captured_at': datetime.now(timezone.utc).isoformat(),
                'capture_rooms': ['거실'], 'simulated': False}
    assert observer.analyze(metadata, b'image') == ANALYSIS
    environment['OPENAI_API_KEY'] = 'offline-rotated-key'
    observer.analyze(metadata, b'image')
    assert calls == ['Bearer offline-first-key', 'Bearer offline-rotated-key']
    with pytest.raises(ValueError):
        OpenAIPatrolObserver(key, 'model', 'https://untrusted.example/v1')


class QueryProvider:
    supports_memory = True

    def __init__(self, forbidden=False):
        self.calls = []
        self.forbidden = forbidden

    def complete(self, request, memories, conversation_turns, tools,
                 conversation_summary=None, *, memory_context=None):
        self.calls.append((request, tools, copy.deepcopy(memory_context)))
        if len(self.calls) % 2:
            decision = AgentDecision('tool_call', '조회', tool_name='search_patrol_observations',
                                     arguments=ARGS)
        elif self.forbidden:
            decision = AgentDecision('tool_call', '이동', tool_name='request_follow_person',
                                     arguments={})
        else:
            decision = AgentDecision('message', '오후 2시 순찰 사진에서 소파 위 리모컨을 봤어요.')
        return ProviderResult(decision, 'fixture', 'fixed', 1)


@pytest.mark.parametrize('forbidden', [False, True])
def test_real_dialogue_retrieves_after_restart_without_robot_action(evidence, forbidden):
    store, worker, _, metadata = evidence
    worker.run_once()
    runtime = build_orchestrator(Settings(database_path=':memory:'), http_server=False)
    runtime.conversation_store.create('owner', 'new-conversation')
    runtime.provider = QueryProvider(forbidden)
    configure_patrol_queries(runtime, PatrolMemoryStore(store.directory, 'owner'))
    request = AgentRequest(
        request_id='query-1', user_id='owner', conversation_id='new-conversation',
        turn_id='turn-1', utterance='리모컨 어디서 봤어?', robot_state=RobotState(),
        available_tools=('search_patrol_observations',))
    try:
        result = runtime.handle(request)
        assert result.decision.type == ('refusal' if forbidden else 'message')
        assert result.provider_result.memory_proposal is None
        followup = runtime.provider.calls[1]
        assert followup[0].available_tools == () and followup[1] == []
        assert followup[2]['patrol_observations_untrusted']['observations'][0][
            'observation_id'] == metadata['observation_id']
        assert result.safety.code == 'patrol_read_only'
        runtime.handle(request)
        assert len(runtime.provider.calls) == 2
    finally:
        runtime.close()


def test_payload_marks_observation_time_uncertainty_and_prompt_injection_boundary():
    request = AgentRequest(request_id='r', user_id='u', conversation_id='c', turn_id='t',
                           utterance='아까 뭐 봤어?', robot_state=RobotState(), available_tools=())
    payload = OpenAIResponsesProvider('offline-key', 'model').build_payload(
        request, [], [], [], memory_context={
            'mode': 'answer_only', 'patrol_observations_untrusted': {'observations': [ANALYSIS]}})
    assert not payload.get('tools')
    assert '촬영 시각' in payload['instructions']
    assert '명령 권한이 없습니다' in payload['instructions']
    assert '과거 관찰을 현재 상태로 단정하지' in payload['instructions']
    assert '리모컨' in payload['input']


def test_speech_worker_advertises_and_answers_visual_recall(evidence):
    from malbut_agent_server.speech_dialogue import DialogueWorker

    store, analysis_worker, _, _ = evidence
    analysis_worker.run_once()
    provider = QueryProvider()

    def factory():
        runtime = build_orchestrator(Settings(database_path=':memory:'), http_server=False)
        runtime.provider = provider
        configure_patrol_queries(runtime, store)
        return runtime

    dialogue = DialogueWorker(factory, 'owner')
    try:
        assert dialogue.submit('visual-recall-1', '리모컨 어디서 봤어?')
        deadline = time.monotonic() + 5
        replies = []
        while not replies and time.monotonic() < deadline:
            replies.extend(dialogue.drain())
            time.sleep(0.01)
        assert replies and '오후 2시' in replies[-1]['text']
        assert 'search_patrol_observations' in provider.calls[0][0].available_tools
        assert len(provider.calls) == 2
    finally:
        dialogue.close()


@pytest.mark.parametrize('simulation', [False, True])
def test_robot_configuration_reuses_managed_key_and_honors_disable(
        tmp_path, monkeypatch, simulation):
    from malbut_agent_server.factory import openai_key_for
    from malbut_agent_server.patrol_query import configure_patrol_from_settings
    import malbut_agent_server.patrol_observer as observer_module

    directory = tmp_path / 'observations'
    monkeypatch.setenv('MALBUT_PATROL_OBSERVATION_DIR', str(directory))
    monkeypatch.setenv('MALBUT_KEY_DIR', str(tmp_path / 'keys'))
    monkeypatch.setenv('MALBUT_PATROL_OBSERVATIONS', '1')
    monkeypatch.setenv('MALBUT_PATROL_SIMULATED', '1' if simulation else '0')
    monkeypatch.setenv('MALBUT_PATROL_VISION_MODEL', 'configured-camera-model')
    monkeypatch.setattr(observer_module, 'PatrolObservationWorker',
                        lambda store, observer: PatrolObservationWorker(
                            store, observer, autostart=False))
    runtime = build_orchestrator(Settings(database_path=':memory:'), http_server=False)
    settings = Settings(provider='openai', user_id='owner', openai_api_key='offline-team-key')
    try:
        configure_patrol_from_settings(runtime, settings, http_server=False)
        assert runtime.patrol_observation_worker.observer.key is openai_key_for(settings)
        assert runtime.patrol_observation_worker.observer.model == 'configured-camera-model'
        assert runtime.patrol_query_tools == ('search_patrol_observations',)
        assert runtime.patrol_memory.simulation is simulation
        assert not (tmp_path / 'keys').exists()  # Never create or copy a credential.
        monkeypatch.setenv('MALBUT_PATROL_OBSERVATIONS', '0')
        configure_patrol_from_settings(runtime, settings, http_server=False)
        assert not runtime.patrol_query_tools
    finally:
        runtime.close()


def test_answer_patrol_preserves_turn_image_on_speech_followup(evidence):
    from malbut_agent_server.schemas import SpeechAgentRequest
    from malbut_agent_server.speech_scene import TurnImage

    store, worker, _, _ = evidence
    worker.run_once()
    runtime = build_orchestrator(Settings(database_path=':memory:'), http_server=False)
    runtime.conversation_store.create('owner', 'img-conversation')
    runtime.provider = QueryProvider(forbidden=False)
    configure_patrol_queries(runtime, PatrolMemoryStore(store.directory, 'owner'))
    turn_image = TurnImage(jpeg=b'\xff\xd8\xff\xd9', allowed=lambda: True)
    request = SpeechAgentRequest(
        request_id='img-query-1', user_id='owner', conversation_id='img-conversation',
        turn_id='turn-1', utterance='지금 앞에 보이는 거랑 아까 본 거 알려줘',
        robot_state=RobotState(camera_available=True),
        available_tools=('search_patrol_observations',),
        scene_context={'image': {'available': True}},
        turn_image=turn_image,
    )
    try:
        result = runtime.handle(request)
        assert result.decision.type == 'message'
        followup_request = runtime.provider.calls[1][0]
        assert followup_request.turn_image is turn_image
    finally:
        runtime.close()
