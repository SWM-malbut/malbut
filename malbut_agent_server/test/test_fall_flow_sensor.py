"""The VLM in the one fall check (SWM25-261): it reports, runs asked Cloud looks and
writes the fall rules' records. Fake Cloud and places, a real journal file; these are
unit tests, not robot checks."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest

from malbut_agent_server.adapters.outbound.sqlite_fall_journal import SqliteFallJournal
from malbut_agent_server.application.fall_flow_sensor import FallFlowSensor
from malbut_agent_server.application.fall_frame_buffer import FallFrameBuffer
from malbut_agent_server.domain.fall_monitoring import (
    ArrivalCheckReply, CandidateKind, CloudFallReply, CloudPersonFinding, CloudPersonRegion,
    DepartureCheckReply, FallCandidate, FallRuntimePolicy, PersonCheckReply, PostureCheckReply,
    RgbFrame, SensorSummary, SubjectCheckState, SubjectFrame, SubjectPose, VideoAssessment,
)
from malbut_agent_server.ports.cloud_fall import CloudFallProviderError

CONTRACT = json.loads((Path(__file__).resolve().parents[2]
                       / 'malbut_interfaces/contracts/fall_events.json').read_text())
BOX = (0.3, 0.5, 0.7, 0.9)
SPOT = (3.0, 1.0)
TORSO = (2.5, 0.5)


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class Cloud:
    execution_target = 'cloud'

    def __init__(self):
        self.calls = []
        self.reply = CloudFallReply(VideoAssessment.SUSPECTED_FALL, '바닥에 누워 있습니다.')
        self.arrival = ArrivalCheckReply('same_person', '회색 상의가 같습니다.')
        self.person = PersonCheckReply('person', '사람의 다리가 보입니다.')
        self.departure = DepartureCheckReply('person_walked', '일어나 걸어 나갔습니다.')
        self.posture = PostureCheckReply('floor', '바닥에 누워 있습니다.', 'fall')
        self.error = None

    async def _answer(self, name, request, value):
        self.calls.append((name, request))
        if self.error is not None:
            raise self.error
        return value

    async def analyze(self, request):
        return await self._answer('analyze', request, self.reply)

    async def check_arrival(self, request):
        return await self._answer('arrival', request, self.arrival)

    async def check_person(self, request):
        return await self._answer('person', request, self.person)

    async def check_departure(self, request):
        return await self._answer('departure', request, self.departure)

    async def check_posture(self, request):
        return await self._answer('posture', request, self.posture)


class Places:
    """Every box is at SPOT; the camera sits at the origin facing +x."""

    def __init__(self, height=0.0):
        self.height = height

    def locate_near(self, observed_at, box, *, tolerance_s=0.25):
        return SPOT

    def locate_body_near(self, observed_at, points, *, tolerance_s=0.25):
        return TORSO if len(points) >= 2 else None

    def locate(self, captured_at, box):
        return SPOT

    def locate3d(self, captured_at, box):
        return (*SPOT, self.height)

    def camera_near(self, observed_at, *, tolerance_s=0.25):
        return ((0.0, 0.0), (1.0, 0.0))

    def clear(self):
        pass


def policy():
    return FallRuntimePolicy.agreed(
        retry_interval_s=3, max_person_observation_age_s=2, clip_window_s=10,
        max_frame_age_s=2, max_calls_per_minute=20, max_incidents=10, max_images=12)


def frame(t):
    return RgbFrame(t, b'\xff\xd8test\xff\xd9')


@pytest.fixture
def robot(tmp_path):
    clock, cloud = Clock(), Cloud()
    journal = SqliteFallJournal(tmp_path / 'events.sqlite', device_id='robot',
                                wall_clock=lambda: 1_760_000_000.0)
    sensor = FallFlowSensor(
        device_id='robot', boot_id='boot-1', policy=policy(),
        buffer=FallFrameBuffer(retention_s=30, max_bytes=100000, max_frames=200),
        provider=cloud, journal=journal, clock=clock, place_locator=Places())
    sensor.configure(enabled=True, camera_enabled=True, cloud_consent=True, connected=True)
    yield sensor, clock, cloud, journal
    journal.close()


def advance(sensor, clock, seconds, step=0.5):
    end = clock.value + seconds
    while clock.value < end - 1e-9:
        clock.value = round(clock.value + step, 6)
        sensor.ingest_rgb(frame(clock.value))
        sensor.maintain_associations()


def messages(sensor, kind=None):
    return [m for m in sensor.drain_events() if kind is None or m['kind'] == kind]


def candidate(clock, kind=CandidateKind.ALREADY_DOWN, reason='pose_sustained_horizontal_posture'):
    return FallCandidate('c1:1', 'pose:1:a', 'yolo_pose', kind, clock.value,
                         evidence_started_at=clock.value - 1, pose_reason=reason)


def poses(sensor, clock, state=SubjectCheckState.SUSPECTED, box=BOX, key='pose:1:a'):
    sensor.ingest_subject_frame(SubjectFrame(
        clock.value, (SubjectPose(key, box, state, True, True),), 1.0, camera_stationary=True))


def look(sensor, what, **fields):
    sensor.apply(dict(action='look', what=what, look_id='look-' + what, **fields))
    asyncio.run(sensor.run_once())
    result, = messages(sensor, 'fall_look_result')
    return result


def stored(journal):
    return [json.loads(row['payload']) for row in journal._db.execute(
        'SELECT payload FROM incident_events ORDER BY sequence')]


def web_accepts(payload):
    """The web contract's checks that a robot can get wrong (fall-contract.ts)."""
    kind, reason = payload['eventKind'], payload['reason']
    assert kind in CONTRACT['eventKinds'] or kind == 'notification_requested', kind
    if kind in CONTRACT['reasonsByKind']:
        assert reason in CONTRACT['reasonsByKind'][kind], (kind, reason)
    if 'analysis' in payload:
        assert payload['analysis']['purpose'] in CONTRACT['analysisPurposes'][kind]
    if kind == 'notification_requested':
        assert CONTRACT['notificationReasons'][reason] == payload['notificationLevel']
        assert payload['state'] != 'resolved'
    if payload['state'] == 'resolved':  # A grouped alert may note an incident already closed.
        assert kind in ('incident_resolved', 'confirmation_completed', 'approach_returned',
                        'notification_grouped')
    assert payload['checkRound'] >= 1 and payload['evidenceRevision'] == payload['checkRound']


# ------------------------------------------------------------ sightings


def test_a_pose_candidate_is_reported_with_its_place_photo_and_view(robot):
    sensor, clock, _, _ = robot
    advance(sensor, clock, 2)
    poses(sensor, clock)
    messages(sensor)
    sighting_id = sensor.candidate(candidate(clock))
    sighting, = (m['sighting'] for m in messages(sensor, 'fall_sighting'))
    assert sighting['sighting_id'] == sighting_id and sighting['kind'] == 'lying'
    assert sighting['track'] == 'pose:1:a' and sighting['box'] == list(BOX)
    assert sighting['point'] == list(SPOT) and sighting['robot'] == [0.0, 0.0]
    assert sighting['photo'] is not None and sighting['fall_moment'] is None


def test_a_pose_person_is_placed_on_their_torso_never_the_box_centre(robot):
    """SWM25-267, 10-19 20:02: someone cut off at the image edge had the box centre on
    the wall behind. With torso keypoints the place is on the body; with none sure, no
    place (as no depth), never the box centre. An older detector: the box centre."""
    sensor, clock, _, _ = robot
    advance(sensor, clock, 2)
    pose = SubjectPose('pose:1:a', BOX, SubjectCheckState.SUSPECTED, True, True,
                       ((0.4, 0.6), (0.6, 0.6)))
    for torso, place in (((0.4, 0.6), (0.6, 0.6)), TORSO), ((), None), (None, SPOT):
        clock.value += 0.2
        sensor.ingest_subject_frame(SubjectFrame(
            clock.value, (replace(pose, torso=torso),), 1.0, camera_stationary=True))
        frame, = messages(sensor, 'fall_people')
        assert frame['people'][0]['point'] == (None if place is None else list(place))
        sensor.candidate(candidate(clock))
        sighting, = (m['sighting'] for m in messages(sensor, 'fall_sighting'))
        assert sighting['point'] == frame['people'][0]['point']


def test_a_fall_motion_keeps_its_moment_from_4_s_before_to_1_s_after(robot):
    sensor, clock, _, _ = robot
    advance(sensor, clock, 6)
    sensor.candidate(candidate(clock, CandidateKind.MOTION_SEEN, 'pose_rapid_posture_change'))
    sighting, = (m['sighting'] for m in messages(sensor, 'fall_sighting'))
    moment = sighting['fall_moment']
    assert sighting['kind'] == 'motion' and moment not in sensor._moments
    advance(sensor, clock, 1)
    frames = sensor._moments[moment].frames
    assert 1 < len(frames) <= 12 and frames[-1].captured_at <= clock.value


def test_people_in_view_and_standing_up_go_as_frames_not_sightings(robot):
    """SWM25-267: the Agent's person tracking decides who stood up, from the frames."""
    sensor, clock, _, _ = robot
    for _ in range(5):
        poses(sensor, clock)
        clock.value += 0.5
    poses(sensor, clock, SubjectCheckState.CLEAR)
    sent = messages(sensor)
    assert not [m for m in sent if m['kind'] == 'fall_sighting']
    assert [m['people'][0]['state'] for m in sent if m['kind'] == 'fall_people'][-2:] == [
        'suspected', 'clear']


def test_the_agents_person_numbers_name_the_people_boxes(robot):
    sensor, clock, _, journal = robot
    advance(sensor, clock, 4)
    sensor._sight('low', clock.value, box=BOX, point=SPOT, photo=True)
    sighting = messages(sensor, 'fall_sighting')[0]['sighting']
    record(sensor, 'incident_opened', 'pose_sustained_low_posture',
           sighting_id=sighting['sighting_id'])
    sensor.apply(dict(action='people', incidents={'i1': 'r1:P1'}))
    sensor.apply(dict(action='people', at=clock.value, tracks={'pose:1:a': 'r1:P1'}))
    assert sensor._incident('i1').person == 'r1:P1'
    assert sensor._people._who('pose:1:a', clock.value) == 'r1:P1'
    assert sensor._people._segments[('i1', 0)].target == 'r1:P1'  # The yellow box.
    with pytest.raises(ValueError):
        sensor.apply(dict(action='people', tracks={'pose:1:a': 'r1:P1'}))  # No time.


class NoDepth(Places):
    """Depth unreadable (under a table, black clothes): no map place for any box."""

    def locate_near(self, observed_at, box, *, tolerance_s=0.25):
        return None

    def locate_body_near(self, observed_at, points, *, tolerance_s=0.25):
        return None


def test_every_pose_frame_goes_to_the_agent_as_numbers_only(robot):
    """SWM25-267: who is where in each frame; the Agent decides who is the same person."""
    sensor, clock, _, _ = robot
    poses(sensor, clock)
    frame, = messages(sensor, 'fall_people')
    assert frame == dict(kind='fall_people', at=clock.value, view=0, stationary=True,
                         robot=[0.0, 0.0], people=[dict(track='pose:1:a', box=list(BOX),
                                                        point=list(SPOT), state='suspected')])
    clock.value += 0.2
    sensor.ingest_subject_frame(SubjectFrame(clock.value, (), 1.0, camera_stationary=False))
    frame, = messages(sensor, 'fall_people')
    assert frame['people'] == [] and frame['stationary'] is False  # Nobody in view is news too.
    assert frame['view'] == 1  # The robot started moving: boxes compare only within a view.
    sensor._place = NoDepth()
    clock.value += 0.2
    poses(sensor, clock, SubjectCheckState.CLEAR, key='pose:1:b')
    frame, = messages(sensor, 'fall_people')
    assert frame['people'] == [dict(track='pose:1:b', box=list(BOX), point=None, state='clear')]
    sensor.configure(enabled=False, camera_enabled=True, cloud_consent=True, connected=True)
    poses(sensor, clock)
    assert messages(sensor, 'fall_people') == []


def test_a_periodic_cloud_find_is_reported_but_not_one_resting_on_a_bed(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 4)
    finding = CloudPersonFinding(VideoAssessment.OBSERVED_FALL, CandidateKind.MOTION_SEEN,
                                 (CloudPersonRegion(0, BOX), CloudPersonRegion(1, BOX)))
    cloud.reply = CloudFallReply(VideoAssessment.OBSERVED_FALL, '넘어졌습니다.', (finding,))
    sensor._scan_anchor = clock.value - 61
    assert asyncio.run(sensor.run_once())
    sighting, = (m['sighting'] for m in messages(sensor, 'fall_sighting'))
    assert sighting['kind'] == 'cloud' and sighting['fall_moment'] in sensor._moments
    assert sensor._analyses[sighting['sighting_id']].purpose == 'crosscheck'
    sensor._place.height = 0.5
    cloud.reply = CloudFallReply(VideoAssessment.SUSPECTED_FALL, '누워 있습니다.', (
        CloudPersonFinding(VideoAssessment.SUSPECTED_FALL, CandidateKind.ALREADY_DOWN,
                           (CloudPersonRegion(0, BOX), CloudPersonRegion(1, BOX))),))
    advance(sensor, clock, 1)
    sensor._scan_anchor = clock.value - 61
    assert asyncio.run(sensor.run_once())
    assert messages(sensor, 'fall_sighting') == []  # 2026-10-09: on a bed, as before.


# ------------------------------------------------------------ asked looks


def test_the_first_filter_is_the_incident_cloud_check(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 4)
    result = look(sensor, 'filter', sighting_id='s1', track='pose:1:a')
    assert result['verdict'] == 'suspect' and result['sighting_id'] == 's1'
    assert cloud.calls[-1][1].purpose == 'incident'
    cloud.reply = CloudFallReply(VideoAssessment.NORMAL_ACTIVITY, '침대에 누워 쉬고 있습니다.')
    assert look(sensor, 'filter', sighting_id='s2')['verdict'] == 'ordinary'


def test_consent_off_answers_guard_without_a_cloud_call(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 2)
    sensor.configure(enabled=True, camera_enabled=True, cloud_consent=False, connected=True)
    sensor.apply(dict(action='look', what='arrival', look_id='l1', incident_id='i1'))
    result, = messages(sensor, 'fall_look_result')
    assert (result['verdict'], result['reason']) == ('guard', 'cloud_consent_missing')
    assert cloud.calls == []


def test_a_cloud_failure_is_failed_and_its_reason_kept(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 2)
    cloud.error = CloudFallProviderError('cloud_timeout')
    result = look(sensor, 'posture', incident_id='i1')
    assert (result['verdict'], result['reason']) == ('failed', 'cloud_timeout')


def test_arrival_compares_the_first_sight_or_asks_only_for_a_person(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 2)
    photo = sensor._sight('low', clock.value, box=BOX, photo=True)
    photo_id = messages(sensor, 'fall_sighting')[0]['sighting']['photo']
    assert photo
    result = look(sensor, 'arrival', incident_id='i1', before=photo_id, box=list(BOX))
    name, request = cloud.calls[-1]
    assert result['verdict'] == 'same_person' and name == 'arrival'
    assert request.before_box == BOX and len(request.after.frames) == 2
    cloud.person = PersonCheckReply('not_person', '사람이 없습니다.')
    assert look(sensor, 'arrival', incident_id='i1', before='lost')['verdict'] == 'gone'
    assert cloud.calls[-1][0] == 'person'


def test_what_left_needs_frames_of_the_spot_from_the_way(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 2)
    sensor._sight('low', clock.value, box=BOX, point=SPOT, photo=True)
    sighting = messages(sensor, 'fall_sighting')[0]['sighting']
    sensor.apply(dict(action='record', event='incident_opened', incident_id='i1',
                      sighting_id=sighting['sighting_id'], reason='pose_sustained_low_posture',
                      state='verifying', fall_seen=False, answer=None, check_round=1))
    assert look(sensor, 'departure', incident_id='i1',
                before=sighting['photo'])['verdict'] == 'not_seen'
    assert cloud.calls == []  # Nothing from the way yet: no Cloud call.
    advance(sensor, clock, 20)  # The spot is in view (straight ahead) once a second.
    result = look(sensor, 'departure', incident_id='i1', before=sighting['photo'])
    name, request = cloud.calls[-1]
    assert result['verdict'] == 'person_walked' and name == 'departure'
    assert 1 <= len(request.middle.frames) <= 12


def test_posture_sends_the_fall_moments_and_says_unknown_when_they_are_lost(robot):
    sensor, clock, cloud, _ = robot
    advance(sensor, clock, 6)
    sensor.candidate(candidate(clock, CandidateKind.MOTION_SEEN, 'pose_rapid_posture_change'))
    moment = messages(sensor, 'fall_sighting')[0]['sighting']['fall_moment']
    advance(sensor, clock, 2)
    result = look(sensor, 'posture', incident_id='i1', fall_moments=[moment])
    request = cloud.calls[-1][1]
    assert (result['verdict'], result['earlier']) == ('floor', 'fall')
    assert len(request.fall_moments) == 1 and len(request.window.frames) <= 3
    cloud.posture = PostureCheckReply('standing', '서 있습니다.')
    result = look(sensor, 'posture', incident_id='i1', fall_moments=['gone-after-restart'])
    assert result['earlier'] == 'unknown' and cloud.calls[-1][1].fall_moments == ()


# ------------------------------------------------------------ the journal


def record(sensor, event, reason=None, **fields):
    data = dict(action='record', event=event, incident_id='i1', reason=reason,
                state='verifying', fall_seen=False, answer=None, check_round=1)
    data.update(fields)
    sensor.apply(data)


def test_records_are_written_as_the_web_takes_them(robot):
    sensor, clock, cloud, journal = robot
    advance(sensor, clock, 4)
    sensor.set_running_missions(('patrol',))
    sensor._sight('low', clock.value, box=BOX, point=SPOT, photo=True)
    sighting = messages(sensor, 'fall_sighting')[0]['sighting']
    look(sensor, 'filter', sighting_id=sighting['sighting_id'])
    record(sensor, 'incident_opened', 'pose_sustained_low_posture',
           sighting_id=sighting['sighting_id'])
    record(sensor, 'analysis_completed', look_id='look-filter')
    record(sensor, 'approach_started')
    look(sensor, 'arrival', incident_id='i1', before=sighting['photo'])
    record(sensor, 'arrival_compared', 'same_person', look_id='look-arrival')
    record(sensor, 'posture_check_completed', 'on_floor', look_id='look-filter')  # Wrong look.
    sensor.apply(dict(action='notify', incident_id='i1', reason='person_may_differ',
                      level='check', state='verifying', fall_seen=False, answer=None,
                      check_round=1))
    record(sensor, 'confirmation_completed', 'resolved', state='resolved', answer='okay')
    record(sensor, 'incident_resolved', 'response_completed', state='resolved', answer='okay')
    rows = stored(journal)
    for payload in rows:
        web_accepts(payload)
    by_kind = {p['eventKind']: p for p in rows}
    assert by_kind['incident_opened']['bootId'] == 'boot-1'
    assert by_kind['analysis_completed']['analysis']['purpose'] == 'incident'
    assert by_kind['approach_started']['reason'] == 'patrol_stopped'
    assert by_kind['arrival_compared']['analysis']['purpose'] == 'arrival_check'
    assert 'analysis' not in by_kind['posture_check_completed']
    assert journal.open_flow_incidents() == []  # Closed.
    assert journal.pending() is not None and journal.clip_status()  # Uploads and the clip.


def test_a_recheck_reopens_and_the_round_goes_on_the_record(robot):
    sensor, clock, _, journal = robot
    record(sensor, 'incident_opened', 'cloud_crosscheck', sighting_id='unknown')
    record(sensor, 'incident_resolved', 'off_floor_verified', state='resolved')
    record(sensor, 'recheck_started', 'floor_recheck', check_round=2)
    open_, = journal.open_flow_incidents()
    assert open_['check_round'] == 2
    assert stored(journal)[-1]['checkRound'] == 2


def test_a_grouped_alert_is_written_as_the_web_takes_it(robot):
    """SWM25-267: an alert not sent because one of the same level just went from there."""
    sensor, _, _, journal = robot
    record(sensor, 'incident_opened', 'cloud_crosscheck', sighting_id='unknown')
    record(sensor, 'incident_resolved', 'response_completed', state='resolved', answer='okay')
    record(sensor, 'notification_grouped', 'confirmation_help_required', state='resolved',
           answer='okay')
    grouped = stored(journal)[-1]
    web_accepts(grouped)
    assert (grouped['eventKind'], grouped['notificationLevel']) == ('notification_grouped', None)


class Looks:
    """A fake appearance store: what was described, and a fixed similarity."""

    def __init__(self):
        self.observed, self.compared, self.paired, self.wanted = [], [], False, []
        self.seen = []

    def see(self, at, tracks):
        self.seen.append((at, tracks))

    def due(self, track, at):
        return True

    def ready(self, after):
        return self.paired

    def want(self, track, since):
        self.wanted.append((track, since))

    def observe(self, at, jpeg, people):
        self.observed.append((at, people))

    def compare(self, before, after):
        self.compared.append((before, after))
        return 0.512345


def test_people_in_view_are_described_and_comparisons_answered(robot):
    """SWM25-267 decision 10: numbers for the Agent's ReID split, nothing decided here."""
    sensor, clock, _, _ = robot
    sensor._appearance = looks = Looks()
    advance(sensor, clock, 1)
    poses(sensor, clock)
    assert looks.observed == [(clock.value, [('pose:1:a', BOX)])]
    assert looks.seen == [(clock.value, ['pose:1:a'])]  # Every frame, for the first look.
    messages(sensor)
    sensor.apply(dict(action='compare', request_id='r1', a=dict(track='pose:1:a', at=90.0),
                      b=dict(track='pose:1:b', at=clock.value)))
    assert messages(sensor, 'fall_appearance') == []  # Waits for its second look.
    assert looks.wanted == [('pose:1:b', clock.value)]  # Taken now, not on the round.
    looks.paired = True
    sensor.maintain_associations()
    answer, = messages(sensor, 'fall_appearance')
    assert answer == dict(kind='fall_appearance', request_id='r1', similarity=0.5123)
    assert looks.compared == [(('pose:1:a', 90.0), ('pose:1:b', clock.value))]
    sensor.apply(dict(action='compare', request_id='r3', a=dict(track='x', at=1.0),
                      b=dict(track='y', at=clock.value)))
    looks.paired = False
    advance(sensor, clock, 3.5)  # No second look in 3 s: answered with what there is.
    assert [m['request_id'] for m in messages(sensor, 'fall_appearance')] == ['r3']
    with pytest.raises(ValueError):
        sensor.apply(dict(action='compare', request_id='r2', a=dict(track='a'), b=None))


def test_a_dropped_candidate_stays_local(robot):
    sensor, _, _, journal = robot
    sensor.apply(dict(action='record', event='candidate_dropped', incident_id=None,
                      reason='reflection', sighting_id='s1'))
    assert stored(journal) == []
    assert journal._db.execute('SELECT count(*) FROM flow_notes').fetchone()[0] == 1


def test_an_unknown_record_or_state_is_refused(robot):
    sensor, _, _, _ = robot
    with pytest.raises(ValueError):
        record(sensor, 'incident_opened', state='closed')
    with pytest.raises(ValueError):
        sensor.apply(dict(action='record', event='drive_now', incident_id='i1'))


# ------------------------------------------------------------ restart and the guardian


def test_a_restarted_agent_gets_the_open_incidents_and_recent_suspicions(robot):
    sensor, clock, _, _ = robot
    advance(sensor, clock, 2)
    sensor._sight('low', clock.value, box=BOX, point=SPOT, photo=True)
    sighting = messages(sensor, 'fall_sighting')[0]['sighting']
    record(sensor, 'incident_opened', 'pose_sustained_low_posture',
           sighting_id=sighting['sighting_id'])
    sensor.apply(dict(action='flow_hello', flow=True))
    ready, = messages(sensor, 'flow_ready')
    incident, = ready['open_incidents']
    assert incident['incident_id'] == 'i1' and incident['first']['point'] == list(SPOT)
    assert [s['sighting_id'] for s in ready['recent']] == [sighting['sighting_id']]


def test_left_open_for_the_guardian_is_kept_for_a_restart_until_checked_again(robot):
    sensor, _, _, journal = robot
    record(sensor, 'incident_opened', 'cloud_crosscheck', sighting_id='unknown')
    sensor.apply(dict(action='left_open', incident_id='i1', who='person'))
    assert journal.open_flow_incidents()[0]['left'] == 'person'
    sensor.apply(dict(action='flow_hello', flow=True))
    incident, = messages(sensor, 'flow_ready')[0]['open_incidents']
    assert incident['left'] == 'person'
    record(sensor, 'recheck_started', 'person_seen_again', check_round=2)
    assert journal.open_flow_incidents()[0]['left'] is None
    with pytest.raises(ValueError):
        sensor.apply(dict(action='left_open', incident_id='i1', who='someone'))


def test_a_restarted_agent_hears_how_long_ago_each_open_incident_was_seen(robot):
    """SWM25-269: unseen for 30 minutes, someone at its place is a new incident."""
    sensor, clock, _, journal = robot
    wall = [1_760_000_000.0]
    journal._clock = lambda: wall[0]
    advance(sensor, clock, 2)
    sensor._sight('lying', clock.value, box=BOX, point=SPOT, photo=True)
    first = messages(sensor, 'fall_sighting')[0]['sighting']
    record(sensor, 'incident_opened', 'pose_sustained_horizontal_posture',
           sighting_id=first['sighting_id'])
    sensor.apply(dict(action='left_open', incident_id='i1', who='person'))
    wall[0] += 600.0
    sensor.apply(dict(action='flow_hello', flow=True))
    incident, = messages(sensor, 'flow_ready')[0]['open_incidents']
    assert incident['seen_ago'] == 600.0
    sensor._sight('lying', clock.value, box=BOX, point=SPOT, photo=True)
    again = messages(sensor, 'fall_sighting')[0]['sighting']
    sensor.apply(dict(action='link', sighting_id=again['sighting_id'], incident_id='i1'))
    wall[0] += 60.0
    sensor.apply(dict(action='flow_hello', flow=True))
    incident, = messages(sensor, 'flow_ready')[0]['open_incidents']
    assert incident['seen_ago'] == 60.0
    # Too soon to be a scene of its own (재감지 five minutes apart): seen all the same.
    clips = journal._db.execute('SELECT COUNT(*) FROM incident_clips').fetchone()[0]
    advance(sensor, clock, 120)
    sensor._sight('lying', clock.value, box=BOX, point=SPOT, photo=True)
    soon = messages(sensor, 'fall_sighting')[0]['sighting']
    sensor.apply(dict(action='link', sighting_id=soon['sighting_id'], incident_id='i1',
                      scene=False))
    assert journal._db.execute('SELECT COUNT(*) FROM incident_clips').fetchone()[0] == clips
    sensor.apply(dict(action='flow_hello', flow=True))
    incident, = messages(sensor, 'flow_ready')[0]['open_incidents']
    assert incident['seen_ago'] == 0.0
    with pytest.raises(ValueError):
        sensor.apply(dict(action='link', sighting_id=soon['sighting_id'], incident_id='i1',
                          scene='no'))


def test_a_guardian_close_is_passed_on_now_and_then(robot):
    sensor, clock, _, _ = robot
    record(sensor, 'incident_opened', 'cloud_crosscheck', sighting_id='unknown')
    sensor.close_by_guardian('i1')
    sensor.close_by_guardian('i1')
    sensor.close_by_guardian('someone-elses')
    assert messages(sensor) == [dict(kind='guardian_closed', incident_id='i1')]
    clock.value += 11
    sensor.close_by_guardian('i1')
    assert messages(sensor, 'guardian_closed')


# ------------------------------------------------------------ the local log (2026-10-18)


class Log:
    def __init__(self):
        self.rows = []

    def write(self, direction, data):
        self.rows.append((direction, data))


def test_what_goes_to_and_comes_from_the_rules_is_logged_with_the_torso_height(tmp_path):
    clock, cloud, log = Clock(), Cloud(), Log()
    sensor = FallFlowSensor(
        device_id='robot', boot_id='boot-1', policy=policy(),
        buffer=FallFrameBuffer(retention_s=30, max_bytes=100000, max_frames=200),
        provider=cloud, clock=clock, place_locator=Places(), flow_log=log)
    sensor.configure(enabled=True, camera_enabled=True, cloud_consent=True, connected=True)
    advance(sensor, clock, 2)
    poses(sensor, clock)
    messages(sensor)
    found = candidate(clock)
    height = SensorSummary(clock.value, floor_distance_m=0.214)  # Depth-measured torso.
    found = FallCandidate(found.candidate_id, found.subject_key, found.source, found.kind,
                          found.observed_at, sensors=height,
                          evidence_started_at=found.evidence_started_at,
                          pose_reason=found.pose_reason)
    sighting_id = sensor.candidate(found)
    sent, = (m['sighting'] for m in messages(sensor, 'fall_sighting'))
    assert sent['floor'] == 0.214 and sent['point'] == list(SPOT)
    logged = [data for direction, data in log.rows
              if direction == 'to_rules' and data['kind'] == 'fall_sighting'
              and data['sighting']['sighting_id'] == sighting_id]
    assert logged and logged[0]['sighting']['floor'] == 0.214
    decision = dict(action='link', sighting_id=sighting_id, incident_id='i-1')
    sensor.apply(decision)
    assert ('from_rules', decision) in log.rows
    # Each pose frame is in the log too: the person tracking can be replayed on a real day.
    assert [data['people'][0]['point'] for direction, data in log.rows
            if direction == 'to_rules' and data['kind'] == 'fall_people'] == [list(SPOT)]


# ------------------------------------------------------------ the check's video (SWM25-268)

WALL = 1_760_000_000.0


@pytest.fixture
def filmed(robot):
    sensor, clock, _, journal = robot
    sensor._wall_clock = lambda: clock.value + WALL  # Wall time = clock + WALL, exactly.
    return sensor, clock, journal


def ranges(journal):
    """The clips as the web gets them: seconds on the sensor clock, kinds, round."""
    from datetime import datetime
    out = []
    for row in journal._db.execute('SELECT payload FROM incident_clips ORDER BY segment_index'):
        clip = json.loads(row['payload'])
        at = [datetime.fromisoformat(clip[k].replace('Z', '+00:00')).timestamp() - WALL
              for k in ('startAt', 'endAt')]
        out.append((round(at[0], 3), round(at[1], 3), clip['anchorKinds'], clip.get('checkRound')))
    return out


def opened(sensor, clock):
    advance(sensor, clock, 4)
    sensor._sight('low', clock.value, box=BOX, point=SPOT, photo=True)
    sighting = messages(sensor, 'fall_sighting')[0]['sighting']
    record(sensor, 'incident_opened', 'pose_sustained_low_posture',
           sighting_id=sighting['sighting_id'])
    return sighting['at']


def mark(sensor, which, check_round=1):
    sensor.apply(dict(action='clip', incident_id='i1', mark=which, check_round=check_round))


def test_a_check_soon_after_the_suspicion_is_one_range_until_5_s_after_the_judgment(filmed):
    sensor, clock, journal = filmed
    at = opened(sensor, clock)
    advance(sensor, clock, 3)
    mark(sensor, 'start')
    advance(sensor, clock, 40)  # It grows while the robot works.
    assert ranges(journal)[0][1] >= clock.value
    mark(sensor, 'end')
    assert ranges(journal) == [(at - 10, clock.value + 5, ['pose_found_down', 'check'], 1)]


def test_after_a_wait_the_check_is_its_own_range_and_waits_are_left_out(filmed):
    sensor, clock, journal = filmed
    at = opened(sensor, clock)
    advance(sensor, clock, 80)  # 직접 움직이기 first: 발견 stays as it was.
    started = clock.value
    mark(sensor, 'start')
    advance(sensor, clock, 12)
    mark(sensor, 'pause')
    paused = clock.value
    advance(sensor, clock, 30)
    again = clock.value
    mark(sensor, 'start')
    advance(sensor, clock, 10)
    record(sensor, 'incident_resolved', 'off_floor_verified', state='resolved')  # No end mark.
    mark(sensor, 'end')
    first, check, rest = ranges(journal)
    assert first == (at - 10, at + 20, ['pose_found_down'], None)
    assert check[0] == started and paused <= check[1] <= paused + 5
    assert check[2:] == (['check'], 1)
    assert rest == (again, clock.value + 5, ['check'], 1)


def test_a_later_round_is_a_recheck_range_with_its_round(filmed):
    sensor, clock, journal = filmed
    opened(sensor, clock)
    mark(sensor, 'start')
    record(sensor, 'incident_resolved', 'off_floor_verified', state='resolved')
    advance(sensor, clock, 60)
    record(sensor, 'recheck_started', 'floor_recheck', check_round=2)
    mark(sensor, 'start', 2)
    advance(sensor, clock, 20)
    mark(sensor, 'end', 2)
    assert ranges(journal)[-1] == (clock.value - 20, clock.value + 5, ['recheck'], 2)
    with pytest.raises(ValueError):
        sensor.apply(dict(action='clip', incident_id='i1', mark='later', check_round=2))


def test_a_stuck_round_stops_growing_after_ten_minutes(filmed):
    sensor, clock, journal = filmed
    opened(sensor, clock)
    started = clock.value
    mark(sensor, 'start')
    advance(sensor, clock, 900, step=5)
    assert ranges(journal)[-1][1] <= started + 600 + 5


def test_check_mode_compare_answers_immediately_and_does_not_stall_on_gone_track(robot):
    from malbut_agent_server.application.fall_appearance import FallAppearance

    sensor, clock, _, _ = robot

    class Image:
        shape = (480, 640, 3)

    vectors = iter([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0], [0.0, 1.0]])
    sensor._appearance = FallAppearance(
        encode=lambda _img, boxes: [next(vectors)] * len(boxes),
        decode=lambda _jpeg: Image(),
    )
    advance(sensor, clock, 1)
    poses(sensor, clock, key='pose:1:a')
    linked_at = clock.value
    # Collect initial pair (t+0.5, t+1.5) and a later pair (t+6.0, t+7.0).
    for dt in (0.6, 1.0, 4.5, 1.0):
        advance(sensor, clock, dt)
        poses(sensor, clock, key='pose:1:a')
    last_seen = clock.value
    messages(sensor)

    # Check mode matches the earlier and latest pairs immediately without 3 s wait.
    sensor.apply(dict(action='compare', mode='check', request_id='chk-1',
                      a=dict(track='pose:1:a', at=linked_at),
                      b=dict(track='pose:1:a', at=last_seen)))
    reply, = messages(sensor, 'fall_appearance')
    assert reply == dict(kind='fall_appearance', request_id='chk-1', similarity=0.0)

    # A gone track without pairs answers None immediately instead of stalling 3 s.
    sensor.apply(dict(action='compare', mode='check', request_id='chk-gone',
                      a=dict(track='pose:1:a', at=linked_at),
                      b=dict(track='pose:1:gone', at=linked_at + 1.0)))
    gone_reply, = messages(sensor, 'fall_appearance')
    assert gone_reply == dict(kind='fall_appearance', request_id='chk-gone', similarity=None)

    with pytest.raises(ValueError):
        sensor.apply(dict(action='compare', mode='bogus', request_id='chk-bad',
                          a=dict(track='a', at=1.0), b=dict(track='b', at=2.0)))


def test_restored_incident_link_keeps_original_boot_id_and_advances_people_revision(tmp_path):
    clock = Clock()
    journal = SqliteFallJournal(tmp_path / 'events.sqlite', device_id='robot',
                                wall_clock=lambda: 1_760_000_000.0)
    try:
        def make_sensor(boot_id):
            s = FallFlowSensor(
                device_id='robot', boot_id=boot_id, policy=policy(),
                buffer=FallFrameBuffer(retention_s=30, max_bytes=100000, max_frames=200),
                provider=Cloud(), journal=journal, clock=clock, place_locator=Places(),
                wall_clock=lambda: 1_760_000_000.0 + clock.value,
            )
            s.configure(enabled=True, camera_enabled=True, cloud_consent=True, connected=True)
            return s

        first_boot = make_sensor('boot-1')
        advance(first_boot, clock, 1)
        poses(first_boot, clock, key='pose:1:a')
        first_boot._sight('low', clock.value, track='pose:1:a', box=BOX, point=SPOT, photo=True)
        sighting = messages(first_boot, 'fall_sighting')[0]['sighting']
        record(first_boot, 'incident_opened', 'pose_sustained_low_posture',
               sighting_id=sighting['sighting_id'])
        advance(first_boot, clock, 25)
        first_boot.flush_people()
        initial_people = json.loads(journal.pending_people()['payload'])
        assert (initial_people['bootId'], initial_people['revision']) == ('boot-1', 1)

        # Simulate process restart with a new boot_id and empty in-memory incidents.
        second_boot = make_sensor('boot-2')
        advance(second_boot, clock, 1)
        poses(second_boot, clock, key='pose:2:a')
        second_boot._sight('low', clock.value, track='pose:2:a', box=BOX, point=SPOT, photo=True)
        sighting2 = messages(second_boot, 'fall_sighting')[0]['sighting']
        # action='link' must restore the persisted incident from SQLite (boot-1).
        second_boot.apply(dict(action='link', sighting_id=sighting2['sighting_id'],
                               incident_id='i1'))
        advance(second_boot, clock, 25)
        second_boot.flush_people()
        updated_people = json.loads(journal.pending_people()['payload'])
        assert updated_people['bootId'] == 'boot-1'
        assert updated_people['revision'] == 2
        assert journal.people_revision('i1', 0) == 2
    finally:
        journal.close()


def test_locally_blocked_provider_answers_immediately_without_rate_limit_starvation(tmp_path):
    clock = Clock()

    class BlockedCloud(Cloud):
        def __init__(self):
            super().__init__()
            self.blocked = 'cloud_payment_required'

        def blocked_reason(self):
            return self.blocked

    cloud = BlockedCloud()
    journal = SqliteFallJournal(tmp_path / 'events.sqlite', device_id='robot',
                                wall_clock=lambda: 1_760_000_000.0)
    try:
        tight = FallRuntimePolicy.agreed(
            retry_interval_s=3, max_person_observation_age_s=2, clip_window_s=10,
            max_frame_age_s=2, max_calls_per_minute=2, max_incidents=10, max_images=12)
        sensor = FallFlowSensor(
            device_id='robot', boot_id='boot-1', policy=tight,
            buffer=FallFrameBuffer(retention_s=30, max_bytes=100000, max_frames=200),
            provider=cloud, journal=journal, clock=clock, place_locator=Places())
        sensor.configure(enabled=True, camera_enabled=True, cloud_consent=True, connected=True)
        advance(sensor, clock, 3)

        # Even with max_calls_per_minute=2, ten locally blocked looks answer immediately
        # without touching the network or exhausting the HTTP call budget.
        for idx in range(10):
            res = look(sensor, 'filter', sighting_id=f's-{idx}')
            assert (res['verdict'], res['reason']) == ('failed', 'cloud_payment_required')
        assert cloud.calls == []
        assert len(sensor._calls) == 0

        # Periodic scan during local block also skips without burning rate-limit slots.
        sensor._scan_anchor = clock.value - 61
        assert asyncio.run(sensor.run_once()) is False
        assert len(sensor._calls) == 0

        # Once the block clears, the full rate-limit budget is immediately usable.
        cloud.blocked = None
        ok = look(sensor, 'filter', sighting_id='s-ok')
        assert ok['verdict'] == 'suspect' and len(cloud.calls) == 1
    finally:
        journal.close()


def test_disabled_reid_answers_compare_immediately_and_rate_limited_queue_prioritizes_incidents(
    robot,
):
    from malbut_agent_server.application.fall_appearance import FallAppearance

    sensor, clock, _, _ = robot
    sensor._appearance = FallAppearance(enabled=False)
    advance(sensor, clock, 2)
    messages(sensor)
    sensor.apply(dict(action='compare', request_id='r-instant',
                      a=dict(track='a', at=90.0), b=dict(track='b', at=clock.value)))
    reply, = messages(sensor, 'fall_appearance')
    assert reply == dict(kind='fall_appearance', request_id='r-instant', similarity=None)

    # Saturate per-minute budget and enqueue speculative crowd filters; an incident look
    # jumps ahead and overflowing crowd filters receive an explicit cloud_rate_limited reply.
    for _ in range(sensor.policy.max_calls_per_minute):
        sensor._calls.append(clock.value)
    for idx in range(sensor.policy.max_calls_per_minute):
        sensor.apply(dict(action='look', what='filter', look_id=f'f-{idx}',
                          sighting_id=f's-{idx}'))
    sensor.apply(dict(action='look', what='filter', look_id='f-overflow',
                      sighting_id='s-overflow'))
    overflow, = messages(sensor, 'fall_look_result')
    assert (overflow['look_id'], overflow['verdict'], overflow['reason']) == (
        'f-overflow', 'failed', 'cloud_rate_limited')
    sensor.apply(dict(action='look', what='posture', look_id='p-active', incident_id='i1'))
    assert sensor._looks[0].look_id == 'p-active'
