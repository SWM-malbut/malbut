"""The unified fall check (SWM25-261) on the 18 cases walked through on 2026-10-17
(~/fall-refactor-cases-20261017.md) and on each design decision. Pure: a fake
clock, no ROS, no Cloud; these are unit tests, not robot checks."""

import math

import pytest

from malbut_agent_server.fall_rules.fall_flow import (
    FORGET_S, POSTURE_AGAIN_S, RECHECK_S, REDETECT_S, WAIT_ALERT_S, WAIT_LIMIT_S, FallFlow, Incident,
    Memory, Sighting,
)
from malbut_agent_server.fall_rules.person_tracker import (
    REID_WAIT_S, SHORT_GONE_S, Frame, Observation,
)

SPOT = (3.0, 0.0)
FROM = (0.0, 0.0)


class Robot:
    def __init__(self, *, approach_enabled=True):
        self.flow = FallFlow(approach_enabled=approach_enabled)
        self.now = 0.0
        self._n = 0
        self.log = []

    def wait(self, seconds):
        self.now += seconds
        self.flow.tick(self.now)
        return self.take()

    def take(self):
        out = self.flow.drain()
        self.log.extend(out)
        return out

    def see(self, kind='low', **fields):
        self._n += 1
        fields.setdefault('point', SPOT)
        fields.setdefault('robot', FROM)
        fields.setdefault('photo', f'p{self._n}')
        s = Sighting(f's{self._n}', self.now, kind, **fields)
        self.flow.sighted(s, self.now)
        return s, self.take()

    def frame(self, *people, view=0):
        """A pose frame from the VLM (``fall_people``): who is in view, numbers only."""
        self.flow.people(Frame(self.now, view, tuple(people)), self.now)
        return self.take()

    def filter(self, s, *verdicts):
        out = []
        for i, verdict in enumerate(verdicts):
            if i:
                out += self.wait(3.0)
            self.flow.filter_answered(s.sighting_id, verdict, self.now)
            out += self.take()
        return out

    def open(self, kind='low', **fields):
        """A suspicion that passes the first filter; returns its incident id."""
        s, _ = self.see(kind, **fields)
        if kind != 'cloud':
            self.filter(s, 'suspect')
        return self.active()

    def active(self):
        return self.flow.status()['incident_id']

    def drive(self, purpose, outcome='arrived'):
        self.flow.drive_done(self.active(), purpose, outcome, self.now)
        return self.take()

    def arrival(self, verdict):
        self.flow.arrival_answered(self.active(), verdict, self.now)
        return self.take()

    def posture(self, *answers):
        out = []
        for i, (verdict, earlier) in enumerate(answers):
            if i:
                out += self.wait(POSTURE_AGAIN_S)
            self.flow.posture_answered(self.active(), verdict, earlier, self.now)
            out += self.take()
        return out

    def ask(self, answer):
        incident = self.active()
        self.flow.asked(incident, answer, self.now)
        return self.take()

    def only(self):
        incident, = self.flow.incidents.values()
        return incident

    def to_posture(self, compare='same_person'):
        """Approach, compare on arrival, move for the whole body."""
        self.drive('approach')
        self.arrival(compare)
        return self.drive('view')


def person(track='t1', point=SPOT, box=None, state='unknown'):
    return Observation(track, box, point, state)


def kinds(commands, kind):
    return [c for c in commands if c['kind'] == kind]


def looks(commands, what=None):
    return [c for c in kinds(commands, 'look') if what is None or c['what'] == what]


def drives(commands, purpose=None):
    return [c for c in kinds(commands, 'drive') if purpose is None or c['purpose'] == purpose]


def notices(commands):
    return [(c['reason'], c['level']) for c in kinds(commands, 'notify')]


def records(commands, event):
    return [c['reason'] for c in kinds(commands, 'record') if c['event'] == event]


# ------------------------------------------------------------ the 18 cases


def test_case01_a_bag_is_dropped_twice_and_then_remembered_by_its_track():
    robot = Robot()
    s, out = robot.see(track='bag-1')
    assert looks(out, 'filter') and looks(out)[0]['ordinary_drops'] is True
    out = robot.filter(s, 'not_person', 'not_person')
    assert looks(out, 'filter') and records(out, 'candidate_dropped') == ['not_person']
    assert robot.active() is None
    _, out = robot.see(track='bag-1')
    assert out == []  # The same track is not filtered again.


def test_case01_a_bag_that_passes_the_filter_is_closed_on_arrival_as_the_same_object():
    robot = Robot()
    robot.open(track='bag-1')
    robot.drive('approach')
    out = robot.arrival('same_object')
    assert records(out, 'incident_resolved') == ['not_a_person']
    assert drives(out, 'return')  # Closed without a question: go back.


def test_case02_a_fall_seen_on_the_floor_is_asked_even_when_cloud_says_self():
    robot = Robot()
    s, out = robot.see('motion', track='t1', fall_moment='fall-1')
    assert looks(out, 'filter')[0]['ordinary_drops'] is False  # Never dropped as ordinary.
    robot.filter(s, 'suspect')
    out = robot.to_posture()
    assert looks(out, 'posture')[0]['fall_moments'] == ('fall-1',)
    out = robot.posture(('floor_active', 'self'))
    assert drives(out, 'closer')  # Decision A: on the floor after a fall, always ask.
    out = robot.drive('closer')
    assert kinds(out, 'ask')


def test_case02_after_a_fall_up_again_is_closed_only_when_cloud_saw_a_controlled_move():
    asked = Robot()
    asked.open('motion', track='t1', fall_moment='fall-1')
    asked.to_posture()
    assert drives(asked.posture(('standing', 'fall')), 'closer')
    closed = Robot()
    closed.open('motion', track='t1', fall_moment='fall-1')
    closed.to_posture()
    out = closed.posture(('furniture', 'self'), ('furniture', 'self'))
    assert records(out, 'incident_resolved') == ['off_floor_verified']


def test_case03_an_object_is_remembered_while_in_view_and_filtered_again_once_out_of_it():
    # SWM25-267 (design decision 6): an object by its person number while it stays in view;
    # a new YOLO track for the same pile in view is still the pile.
    robot = Robot()
    s, _ = robot.see(track='pile-1')
    robot.filter(s, 'not_person', 'not_person')
    _, out = robot.see(track='pile-2')
    assert not looks(out)
    robot.wait(SHORT_GONE_S + 1)  # Out of view (the robot moved): forgotten.
    _, out = robot.see(track='pile-3')
    assert looks(out, 'filter')


def test_case04_someone_resting_on_a_bed_is_filtered_and_not_checked_every_30_minutes():
    robot = Robot()
    s, _ = robot.see(track='t1', on_floor=False)
    robot.filter(s, 'ordinary', 'ordinary')
    assert not looks(robot.frame(person('t1')))
    for _ in range(4):  # Stays in view for an hour: no recheck off the floor (decision G).
        robot.frame(person('t1'))
        assert not looks(robot.wait(RECHECK_S / 2))


def test_case05_one_person_seen_as_two_tracks_is_one_incident():
    robot = Robot()
    first = robot.open(track='t1', point=(3.0, 0.0))
    _, out = robot.see(track='t2', point=(3.4, 0.2))
    assert robot.active() == first and records(out, 'incident_opened') == []
    assert len(robot.flow.incidents) == 1


def test_case06_a_certain_person_on_the_bed_edge_still_gets_the_whole_body_look():
    robot = Robot()
    robot.open(track='t1')
    out = robot.to_posture()
    assert looks(out, 'posture')
    out = robot.posture(('furniture', None), ('furniture', None))
    assert records(out, 'incident_resolved') == ['off_floor_verified'] and drives(out, 'return')
    assert not kinds(out, 'ask')


def test_case07_not_reaching_the_circle_still_compares_from_where_it_got_to():
    robot = Robot()
    robot.open(track='t1')
    out = robot.drive('approach', 'failed')
    assert looks(out, 'arrival')
    robot.arrival('person_unsure')
    out = robot.drive('view', 'failed')
    assert looks(out, 'arrival')  # Compared again with the whole body in view.
    out = robot.arrival('person_unsure')
    assert notices(out) == [] and looks(out, 'posture')  # Unsure is not "different" (B).
    out = robot.posture(('unclear', None))
    assert drives(out, 'closer')


def test_case08_closed_on_a_chair_then_lying_on_the_floor_starts_again():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('furniture', None), ('furniture', None))
    robot.wait(120)
    _, out = robot.see('lying', track='t1')
    assert looks(out, 'filter')  # Decision F: a new suspicion, filtered afresh.


def test_case09_a_cloud_finding_on_the_same_fall_joins_its_incident():
    robot = Robot()
    first = robot.open(track='t1')
    _, out = robot.see('cloud', point=(3.3, 0.1))
    assert records(out, 'incident_opened') == [] and robot.active() == first


def test_case10_an_unclear_posture_is_asked():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    assert drives(robot.posture(('unclear', None)), 'closer')


def test_case11_a_wrong_view_on_arrival_looks_again_from_where_it_was_first_seen():
    robot = Robot()
    robot.open(track='t1', robot=(0.0, 4.0))
    robot.drive('approach')
    out = robot.arrival('gone')  # 10-12 22:33: Cloud took another place for the spot.
    reverify, = drives(out, 'reverify')
    assert reverify['from_point'] == (0.0, 4.0)
    assert reverify['standoff'] == pytest.approx(math.dist((0.0, 4.0), SPOT))
    out = robot.drive('reverify')
    assert looks(out, 'arrival')
    out = robot.arrival('same_person')
    assert drives(out, 'view')


def test_case12_no_question_possible_is_an_urgent_alert():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    out = robot.ask('failed')
    assert notices(out) == [('robot_could_not_confirm', 'urgent')]
    assert robot.only().idle == 'person'


def test_case13_a_reflection_is_dropped_and_never_approached():
    robot = Robot()
    s, _ = robot.see(track='mirror-1')
    out = robot.filter(s, 'reflection', 'reflection')
    assert not drives(robot.log)
    assert records(out, 'candidate_dropped') == ['reflection']


def test_case14_floor_activity_closes_and_is_checked_again_every_30_minutes():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    out = robot.posture(('floor_active', None), ('floor_active', None))
    assert records(out, 'incident_resolved') == ['floor_activity_verified']
    robot.wait(RECHECK_S - 60)
    robot.frame(person('t1'))  # Still in view (the VLM keeps reporting it).
    out = robot.wait(60)
    assert records(out, 'recheck_started') == ['floor_recheck'] and not drives(out)
    assert looks(out, 'arrival')  # Still there? From where it stands first (SWM25-269).
    assert drives(robot.arrival('same_person'), 'approach')


def test_case15_a_minute_of_waiting_alerts_then_goes_late_and_reports_the_close():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'manual_drive', robot.now)
    assert records(robot.take(), 'check_waiting') == ['manual_drive']
    assert robot.flow.status()['step'] == 'wait'
    out = robot.wait(WAIT_ALERT_S)
    assert notices(out) == [('robot_could_not_confirm', 'urgent')]
    assert robot.flow.status()['purpose'] == 'revisit'
    robot.to_posture()
    out = robot.posture(('standing', None), ('standing', None))
    assert ('closed_after_alert', 'info') in notices(out)  # Decision B.


def test_case15_a_different_person_found_late_is_checked_and_the_incident_stays_open():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    out = robot.arrival('different_person')
    assert notices(out) == [('person_may_differ', 'check')] and drives(out, 'view')
    robot.drive('view')
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    assert robot.only().state == 'open'  # The first person is still unknown.


def test_case16_stop_and_help_during_a_check():
    stop = Robot()
    stop.open(track='t1')
    stop.flow.voice('stop', stop.now)
    out = stop.take()
    assert kinds(out, 'stop') and notices(out) == [('check_stopped_by_user', 'check')]
    assert records(out, 'check_stopped') == ['user_stop'] and stop.active() is None
    helped = Robot()
    helped.open(track='t1')
    helped.flow.voice('help', helped.now)
    assert notices(helped.take()) == [('help_requested', 'urgent')]


def test_case17_okay_on_the_floor_is_checked_again_after_30_minutes():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    out = robot.ask('okay')
    assert records(out, 'incident_resolved') == ['response_completed']
    assert not drives(out, 'return')
    robot.wait(RECHECK_S - 60)
    robot.frame(person('t1'))
    out = robot.wait(60)
    assert records(out, 'recheck_started') == ['floor_recheck']


def okay_on_the_floor_30_minutes_ago(robot, track='t1'):
    """Okay on the floor, then the 30-minute recheck's first look; returns its incident."""
    incident = robot.open(track=track)
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.wait(RECHECK_S - 60)
    robot.frame(person(track))
    out = robot.wait(60)
    assert records(out, 'recheck_started') == ['floor_recheck'] and looks(out, 'arrival')
    return incident


def test_the_30_minute_recheck_sees_the_spot_empty_from_where_it_stands_and_stays():
    """10-20 15:49 (SWM25-269): the one who said okay had left; the robot drove there,
    could not reach where it first saw them and alerted "could not see the spot"."""
    robot = Robot()
    incident = okay_on_the_floor_30_minutes_ago(robot)
    robot.log.clear()
    out = robot.arrival('gone')
    assert not drives(out) and not notices(out)  # Not even a way back: it never left.
    assert records(out, 'incident_resolved') == ['left_the_spot']
    assert robot.flow.incidents[incident].state == 'closed' and robot.flow.memory == []
    s, out = robot.see('lying', track='t1')  # Down there again later: a new suspicion.
    assert looks(out, 'filter')


def test_someone_else_there_at_the_30_minute_recheck_is_an_incident_of_their_own():
    robot = Robot()
    incident = okay_on_the_floor_30_minutes_ago(robot)
    robot.log.clear()
    out = robot.arrival('different_person')
    assert not drives(out) and not notices(out)  # Not "maybe someone else" on the old one.
    assert records(out, 'incident_resolved') == ['left_the_spot']
    s, out = robot.see('lying', track='t9', point=(3.1, 0.0))
    robot.filter(s, 'suspect')
    assert robot.active() not in (None, incident) and drives(robot.log, 'approach')


def test_the_30_minute_recheck_still_goes_when_they_are_there_or_not_seen_from_here():
    for verdict in ('same_person', 'person_unsure', 'not_visible', 'failed'):
        robot = Robot()
        okay_on_the_floor_30_minutes_ago(robot)
        assert drives(robot.arrival(verdict), 'approach'), verdict


def test_an_empty_spot_after_driving_on_the_30_minute_recheck_closes_without_an_alert():
    robot = Robot()
    incident = okay_on_the_floor_30_minutes_ago(robot)
    robot.arrival('not_visible')
    robot.log.clear()
    robot.drive('approach')
    out = robot.arrival('gone')
    assert not drives(out, 'reverify') and not notices(out)
    assert records(out, 'incident_resolved') == ['left_the_spot'] and drives(out, 'return')
    assert robot.flow.incidents[incident].state == 'closed'


def test_on_a_first_check_an_empty_spot_is_still_looked_at_again_from_where_first_seen():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    assert drives(robot.arrival('gone'), 'reverify')


def test_case18_a_pet_that_left_is_closed_after_looking_again_and_reviewing_the_way():
    robot = Robot()
    robot.open(track='dog')
    robot.drive('approach')
    robot.arrival('gone')
    robot.drive('reverify')
    out = robot.arrival('gone')
    assert looks(out, 'departure')
    robot.flow.departure_answered(robot.active(), 'animal_left', robot.now)
    out = robot.take()
    assert records(out, 'incident_resolved') == ['not_a_person'] and drives(out, 'return')


def test_case18_leaving_unseen_stays_open_and_tells_the_guardian():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('gone')
    robot.drive('reverify')
    robot.arrival('gone')
    robot.flow.departure_answered(robot.active(), 'not_seen', robot.now)
    assert notices(robot.take()) == [('left_unseen', 'check')]
    assert robot.only().idle == 'nobody'


# ------------------------------------------------------------ design decisions


def test_a_suspicion_that_cannot_be_told_apart_is_checked_separately():
    # SWM25-267 (decision 4): it no longer joins "the latest incident" (10-17 decision A).
    robot = Robot()
    robot.open(track='t1', point=None, box=(0.1, 0.1, 0.4, 0.8), view=1)
    _, out = robot.see(point=None, box=(0.6, 0.1, 0.9, 0.8), view=2)  # Robot moved, no place.
    assert looks(out, 'filter') and not kinds(out, 'link') and len(robot.flow.incidents) == 1


def test_another_place_on_the_map_is_another_person():
    robot = Robot()
    robot.open(track='t1', point=(3.0, 0.0))
    s, out = robot.see(track='t2', point=(6.0, 0.0))
    assert looks(out, 'filter')


def test_a_fall_while_being_checked_joins_that_check():
    robot = Robot()
    robot.open(track='t1', fall_moment='fall-1')
    robot.drive('approach')
    _, out = robot.see('motion', track='t1', fall_moment='fall-2')
    assert [c['kind'] for c in out] == ['link']
    assert robot.only().fall_moments == ['fall-1', 'fall-2']
    _, out = robot.see('motion', track='t1', fall_moment='fall-3')
    assert robot.only().fall_moments == ['fall-1', 'fall-3']  # First and last.


def test_a_fall_after_a_close_opens_a_new_incident():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('furniture', None), ('furniture', None))
    _, out = robot.see('motion', track='t1', fall_moment='fall-9')
    assert looks(out, 'filter') and not robot.flow.memory


def test_someone_seen_where_nobody_was_verified_is_checked_again():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('not_visible')
    robot.drive('reverify', 'failed')
    assert robot.only().idle == 'nobody'
    _, out = robot.see(track='t5')
    assert drives(out, 'approach') and robot.flow.status()['purpose'] == 'again'


def test_a_person_left_open_for_help_is_not_visited_again():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    out = robot.ask('help')
    assert [c['who'] for c in kinds(out, 'left_open')] == ['person']  # Kept for a restart.
    _, out = robot.see(track='t1')
    assert not drives(out) and robot.active() is None


def test_incidents_are_checked_one_at_a_time_in_order():
    robot = Robot()
    first = robot.open(track='t1', point=(3.0, 0.0))
    s, _ = robot.see(track='t2', point=(8.0, 0.0))
    out = robot.filter(s, 'suspect')
    assert not drives(out) and robot.active() == first
    robot.to_posture()
    out = robot.posture(('standing', None), ('standing', None))
    approach, = drives(out, 'approach')
    assert approach['target'] == (8.0, 0.0)


def test_after_a_restart_open_incidents_are_checked_from_the_start():
    flow = FallFlow()
    s = Sighting('s1', 0.0, 'low', track='t1', point=SPOT, robot=FROM)
    incident = Incident('i7', s, None, 0.0, place=SPOT, step='posture')
    flow.restore([incident], 5.0)
    out = flow.drain()
    assert flow.status()['incident_id'] == 'i7' and drives(out, 'approach')
    assert flow.status()['purpose'] == 'restart'
    assert records(out, 'recheck_started') == ['agent_restart'] and incident.check_round == 2


def test_after_a_restart_an_incident_left_for_the_guardian_stays_open_unchecked():
    """10-17 22:19: left for the guardian after "help", then checked at every start."""
    flow = FallFlow()
    left = Incident('i7', Sighting('s1', 0.0, 'low', track='t1', point=SPOT, robot=FROM),
                    None, 0.0, place=SPOT, idle='person')
    cut = Incident('i8', Sighting('s2', 0.0, 'low', track='t2', point=(8.0, 0.0), robot=FROM),
                   None, 0.0, place=(8.0, 0.0), step='posture')
    flow.restore([left, cut], 5.0)
    out = flow.drain()
    assert records(out, 'recheck_started') == ['agent_restart']  # Only the one cut off.
    assert flow.status()['incident_id'] == 'i8' and not notices(out)
    assert (left.state, left.step, left.idle, left.check_round) == ('open', 'open', 'person', 1)


def test_someone_unseen_for_30_minutes_is_forgotten():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('furniture', None), ('furniture', None))
    robot.wait(FORGET_S)
    assert robot.flow.memory == []


def test_the_two_posture_looks_must_agree_to_close():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    out = robot.posture(('furniture', None), ('floor_active', None))
    assert drives(out, 'closer')


def test_a_failed_filter_opens_the_incident():
    robot = Robot()
    s, _ = robot.see(track='t1')
    out = robot.filter(s, 'failed')
    assert records(out, 'incident_opened') and drives(out, 'approach')


def test_a_consent_or_connection_guard_opens_without_a_move_or_question():
    robot = Robot()
    s, _ = robot.see(track='t1')
    out = robot.filter(s, 'guard')
    assert records(out, 'incident_opened') and not drives(out) and robot.active() is None


def test_without_a_map_place_it_looks_and_asks_from_where_it_is():
    robot = Robot()
    robot.open(track='t1', point=None)
    assert looks(robot.log, 'posture') and not drives(robot.log)
    out = robot.posture(('floor', None))
    assert kinds(out, 'ask')


def test_ten_minutes_of_waiting_stops_trying():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'busy', robot.now)
    robot.wait(WAIT_ALERT_S)
    out = robot.wait(WAIT_LIMIT_S)
    assert kinds(out, 'stop') and robot.active() is None


def test_a_guardian_close_stops_the_check_quietly():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.guardian_closed(incident, robot.now)
    out = robot.take()
    assert kinds(out, 'stop') and records(out, 'incident_resolved') == ['guardian_closed']
    assert not notices(out) and not drives(out, 'return')


# ------------------------------------------------------------ the web record (4-3)


def record(commands, event):
    found = [c for c in kinds(commands, 'record') if c['event'] == event]
    assert len(found) == 1, (event, found)
    return found[0]


def test_records_carry_the_web_state_round_and_answer():
    robot = Robot()
    s, _ = robot.see('motion', track='t1', fall_moment='fall-1')
    look = looks(robot.log, 'filter')[0]['look_id']
    robot.flow.filter_answered(s.sighting_id, 'suspect', robot.now, look_id=look)
    out = robot.take()
    opened = record(out, 'incident_opened')
    assert opened['reason'] == 'pose_rapid_posture_change'
    assert opened['sighting_id'] == s.sighting_id
    assert (opened['state'], opened['fall_seen'], opened['check_round']) == ('verifying', True, 1)
    assert record(out, 'analysis_completed')['look_id'] == look  # The filter's explanation.
    assert record(out, 'approach_started')['reason'] is None
    robot.to_posture()
    robot.posture(('floor', 'fall'))
    assert record(robot.log, 'fall_moment_reviewed')['reason'] == 'fall'
    robot.drive('closer')
    out = robot.ask('help')
    done = record(out, 'confirmation_completed')
    assert (done['state'], done['answer']) == ('help_required', 'help_request')
    alert, = kinds(out, 'notify')
    assert (alert['reason'], alert['state'], alert['answer']) == (
        'confirmation_help_required', 'help_required', 'help_request')


def test_a_stale_look_answer_is_ignored():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.flow.arrival_answered(robot.active(), 'gone', robot.now, look_id='old-look')
    assert robot.take() == [] and robot.only().step == 'compare'


def test_okay_after_a_seen_fall_tells_the_guardian_and_closes():
    robot = Robot()
    robot.open('motion', track='t1', fall_moment='fall-1')
    robot.to_posture()
    robot.posture(('standing', 'fall'))
    robot.drive('closer')
    out = robot.ask('okay')
    assert notices(out) == [('fall_observed_person_okay', 'info')]
    assert record(out, 'confirmation_completed')['state'] == 'resolved'
    order = [c['kind'] for c in out if c['kind'] in ('notify', 'record')]
    assert order[:2] == ['notify', 'record']


def test_closed_after_an_alert_is_told_while_still_open():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'busy', robot.now)
    robot.wait(WAIT_ALERT_S)
    robot.flow.resumed(incident, robot.now)
    robot.to_posture()
    out = robot.posture(('furniture', None), ('furniture', None))
    alert = [c for c in kinds(out, 'notify') if c['reason'] == 'closed_after_alert'][0]
    assert alert['state'] != 'resolved'  # The web refuses a notice on a resolved state.
    assert out.index(alert) < out.index(record(out, 'incident_resolved'))


def test_a_minute_of_waiting_goes_back_and_starts_again_then_ten_minutes_stop():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('same_person')
    robot.flow.blocked(incident, 'manual_drive', robot.now)  # The view drive is refused.
    out = robot.wait(WAIT_ALERT_S)
    assert record(out, 'check_not_confirmed')['reason'] == 'waited_manual_drive'
    assert drives(out, 'approach') and not records(out, 'approach_started')
    robot.wait(30)
    robot.flow.resumed(incident, robot.now)  # The drive back starts.
    assert record(robot.take(), 'revisit_started')['reason'] == 'manual_drive'
    robot.flow.blocked(incident, 'manual_drive', robot.now)  # Refused again later.
    out = robot.wait(WAIT_LIMIT_S - WAIT_ALERT_S - 30)
    assert kinds(out, 'stop') and record(out, 'agent_check_failed')['reason'] == 'time_limit'
    assert robot.active() is None  # Ten minutes of waiting in all, not per wait.


def test_a_helper_standing_where_someone_else_was_keeps_it_open():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('different_person')
    robot.drive('view')
    out = robot.posture(('standing', None), ('standing', None))
    assert not records(out, 'incident_resolved') and not kinds(out, 'ask')
    assert robot.only().idle == 'nobody' and robot.only().state == 'open'


def test_consent_off_during_the_check_stops_without_a_question():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.flow.arrival_answered(robot.active(), 'guard', robot.now, reason='cloud_consent_missing')
    out = robot.take()
    assert records(out, 'analysis_unavailable') == ['cloud_consent_missing']
    assert not kinds(out, 'ask') and robot.only().idle == 'person' and robot.active() is None


def test_a_person_seen_walking_away_closes_as_left_the_spot():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('gone')
    robot.drive('reverify')
    robot.arrival('gone')
    robot.flow.departure_answered(robot.active(), 'person_walked', robot.now)
    assert records(robot.take(), 'incident_resolved') == ['left_the_spot']


def test_a_guardian_close_after_the_robot_closed_it_stops_rechecking():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    incident = robot.only().incident_id
    robot.flow.guardian_closed(incident, robot.now)
    assert records(robot.take(), 'incident_resolved') == ['guardian_closed']
    robot.flow.guardian_closed(incident, robot.now)  # The web repeats the list.
    assert robot.take() == []
    robot.frame(person('t1'))
    assert not records(robot.wait(RECHECK_S), 'recheck_started')  # 목업 31번.


def test_a_recheck_is_a_new_round_that_alerts_again():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'busy', robot.now)
    robot.wait(WAIT_ALERT_S)
    robot.flow.resumed(incident, robot.now)
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.frame(person('t1'))  # In view while being asked.
    robot.wait(RECHECK_S - 60)
    robot.frame(person('t1'))
    out = robot.wait(60)
    started = record(out, 'recheck_started')
    assert (started['reason'], started['check_round'], started['state']) == (
        'floor_recheck', 2, 'verifying')
    robot.flow.blocked(incident, 'busy', robot.now)
    out = robot.wait(WAIT_ALERT_S)
    alert, = kinds(out, 'notify')
    assert (alert['reason'], alert['check_round']) == ('robot_could_not_confirm', 2)  # Decision B.


@pytest.mark.parametrize('during_check', [False, True])
def test_help_after_a_wait_alert_is_sent_even_at_the_same_level(during_check):
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'busy', robot.now)
    assert notices(robot.wait(WAIT_ALERT_S)) == [('robot_could_not_confirm', 'urgent')]
    if during_check:
        robot.flow.voice('help', robot.now)
        out = robot.take()
        reason = 'help_requested'
    else:
        robot.flow.resumed(incident, robot.now)
        robot.to_posture()
        robot.posture(('floor', None))
        robot.drive('closer')
        out = robot.ask('help')
        reason = 'confirmation_help_required'
    alert, = kinds(out, 'notify')
    assert (alert['reason'], alert['level'], alert['state'], alert['answer']) == (
        reason, 'urgent', 'help_required', 'help_request')
    assert not records(out, 'notification_grouped')


def test_a_new_round_can_repeat_an_alert_within_the_place_grouping_window():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'busy', robot.now)
    for _ in range(int(WAIT_ALERT_S / 2)):
        out = robot.wait(2)
        robot.frame(person('t1', state='suspected'))
    assert notices(out) == [('robot_could_not_confirm', 'urgent')]
    robot.flow.resumed(incident, robot.now)
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.frame(person('t1', state='suspected'))
    robot.now += 0.2
    assert records(robot.frame(person('t1', state='clear')), 'recheck_started') == ['stood_up']
    robot.flow.blocked(incident, 'busy', robot.now)
    out = robot.wait(WAIT_ALERT_S)
    alert, = kinds(out, 'notify')
    assert (alert['reason'], alert['check_round']) == ('robot_could_not_confirm', 2)
    assert not records(out, 'notification_grouped')


def test_a_suspicion_joining_an_incident_extends_its_clip():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.drive('approach')
    s, out = robot.see('lying', track='t1')
    assert kinds(out, 'link') == [
        dict(kind='link', sighting_id=s.sighting_id, incident_id=incident)]
    assert not kinds(robot.frame(person('t1')), 'link')  # Being in view is not clip evidence.


def test_a_suspicion_after_the_check_is_a_scene_only_five_minutes_after_the_last():
    """11-17 10:36: still lying, seen again by Cloud 30 s after the check: 재감지 1회."""
    robot = Robot()
    incident = robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('help_request')  # The check ends; the incident stays open for the guardian.

    def link(seconds, **fields):
        robot.wait(seconds)
        s, out = robot.see('cloud', **fields)
        command, = kinds(out, 'link')
        assert (command['sighting_id'], command['incident_id']) == (s.sighting_id, incident)
        return command.get('scene', True)

    assert link(30) is False                 # Joins the incident, counts as seen: no scene.
    assert link(REDETECT_S - 31) is False
    assert link(1) is True                   # Five minutes after the check ended.
    assert link(60) is False                 # And five minutes after that one.
    assert link(REDETECT_S - 60) is True


def test_someone_merely_in_view_does_not_move_the_incidents_place():
    # 4-4 replay, bed 10-10 20:43: a box 1 m off moved the place; the next Cloud find at
    # the first spot then opened a second incident for the same person.
    robot = Robot()
    robot.open('cloud', point=(2.0, 1.2))
    robot.drive('approach')
    robot.frame(person('t7', (1.3, 0.6)))
    assert robot.only().place == (2.0, 1.2)
    _, out = robot.see('cloud', point=(2.0, 1.2))
    assert records(out, 'incident_opened') == [] and len(robot.flow.incidents) == 1


def test_still_unsure_with_the_whole_body_goes_on_as_the_same_person():
    # The user, 2026-10-17 (B): only legs at first sight is common; no alert, not kept open.
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.arrival('person_unsure')
    robot.drive('view')
    out = robot.arrival('person_unsure')
    assert not notices(out) and looks(out, 'posture') and not robot.only().keep_open
    out = robot.posture(('furniture', None), ('furniture', None))
    assert records(out, 'incident_resolved') == ['off_floor_verified']


# ------------------------------------------------------------ the same person (2026-10-18)
# 10-17 21:31~22:22 on the robot: 사람1 under a table and 사람2 beside the robot ended up in one
# incident for half an hour (~/.local/share/malbut-evaluations/ids-20261017).

LEFT, RIGHT = (0.16, 0.24, 0.42, 0.49), (0.40, 0.0, 1.0, 0.56)  # 사람1 and 사람2 on screen


def test_a_track_seen_again_long_after_where_someone_else_is_is_not_trusted():
    robot = Robot()
    robot.open(track='t1', point=None, box=LEFT, view=1)
    robot.wait(11.0)
    # The same number long after, where 사람2 is: maybe someone else, checked separately.
    _, out = robot.see(track='t1', point=None, box=RIGHT, view=1)
    assert looks(out, 'filter') and len(robot.flow.incidents) == 1


def test_the_10_17_layout_is_two_incidents():
    """사람1 under the table, then 사람2 on the floor beside the robot (ids-20261017)."""
    robot = Robot()
    first = robot.open(track='a', point=None, box=LEFT, view=1)
    robot.frame(person('a', None, LEFT), view=1)
    robot.frame(person('a', None, LEFT), person('b', None, RIGHT), view=1)
    s, out = robot.see(track='b', point=None, box=RIGHT, view=1)
    assert looks(out, 'filter') and not kinds(out, 'link')
    robot.filter(s, 'suspect')
    assert len(robot.flow.incidents) == 2 and first in robot.flow.incidents
    second = next(i for i in robot.flow.incidents.values() if i.incident_id != first)
    assert second.person != robot.flow.incidents[first].person and not second.uncertain


def test_depth_back_moves_what_the_new_number_had_to_that_person():
    """Design decision 2: a suspicion while uncertain was checked separately under a new
    number; depth back at the person's last place, it is theirs again."""
    robot = Robot()
    robot.flow.tracker.reid = False
    for _ in range(5):
        robot.frame(person('a', (3.0, 1.0), LEFT))
        robot.now += 0.2
    robot.now += 1.0
    nudged = (0.36, 0.24, 0.62, 0.49)  # Overlaps LEFT a little, no depth.
    for _ in range(3):  # Seen in three frames: it counts.
        robot.frame(person('b', None, nudged))
        robot.now += 0.2
    s, out = robot.see(track='b', point=None, box=nudged)
    assert looks(out, 'filter')
    robot.filter(s, 'suspect')
    incident = robot.only()
    retired = incident.person
    assert incident.uncertain and retired != robot.flow.tracker.person_of('a')
    out = robot.frame(person('b', (3.2, 1.0), nudged))
    assert incident.person != retired and incident.person == robot.flow.tracker.person_of('b')
    assert {'kind': 'people', 'incidents': {incident.incident_id: incident.person}} in out


def test_a_track_handed_to_someone_far_away_does_not_join_the_first_incident():
    robot = Robot()
    robot.open(track='95bd', point=(3.0, 1.0))
    robot.frame(person('95bd', (3.0, 1.0)))
    robot.now += 0.2
    _, out = robot.see(track='95bd', point=(0.6, 0.0))  # 10-17 21:50: YOLO gave it to 사람2.
    assert looks(out, 'filter') and not kinds(out, 'link')


def test_a_fall_while_two_are_too_close_is_checked_separately_once():
    robot = Robot()
    first = robot.open(track='a', point=(3.0, 1.0))
    for _ in range(3):  # Too close, seen in three frames: uncertain.
        robot.frame(person('a', (3.0, 1.0)), person('b', (3.3, 1.0)))
        robot.now += 0.2
    s, out = robot.see(track='b', point=(3.3, 1.0))
    assert looks(out, 'filter') and not kinds(out, 'link')
    robot.filter(s, 'suspect')
    separate = next(i for i in robot.flow.incidents.values() if i.incident_id != first)
    assert separate.uncertain
    _, out = robot.see(track='b', point=(3.3, 1.0))  # At once: seen, not a scene of its own.
    assert kinds(out, 'link') == [dict(kind='link', sighting_id=out[0]['sighting_id'],
                                       incident_id=separate.incident_id, scene=False)]
    assert len(robot.flow.incidents) == 2  # One more, not one per suspicion.


def test_someone_who_lies_down_next_to_a_filtered_object_is_not_taken_for_it():
    robot = Robot()
    s, _ = robot.see(track='bag', point=(3.0, 1.0))
    robot.filter(s, 'not_person', 'not_person')
    for step in range(10):  # Someone walks up to the bag.
        robot.now += 0.2
        robot.frame(person('bag', (3.0, 1.0)), person('walk', (3.0, 3.0 - step * 0.2)))
    robot.wait(0.2)
    _, out = robot.see(track='walk', point=(3.0, 1.2))
    assert looks(out, 'filter')


def test_standing_up_after_a_close_on_the_floor_checks_again():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.frame(person('t1', state='suspected'))
    robot.now += 0.2
    out = robot.frame(person('t1', state='clear'))
    assert records(out, 'recheck_started') == ['stood_up'] and not drives(out)
    assert looks(out, 'arrival')  # From where it stands first (SWM25-269).


def test_standing_up_cut_off_at_the_top_after_okay_on_the_floor_checks_again():
    """10-20 15:16 (SWM25-269): nobody came, and 30 minutes later it drove to an empty spot."""
    robot = Robot()
    incident = robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.frame(person('t1', state='suspected', box=(0.08, 0.08, 0.99, 0.63)))
    out = []
    for _ in range(12):
        robot.now += 0.2
        out += robot.frame(person('t1', point=None, box=(0.08, 0.0, 0.23, 0.48)))
    assert records(out, 'recheck_started') == ['stood_up'] and robot.active() == incident
    robot.log.clear()
    out = robot.arrival('gone')  # Walked off by now: closed where it stands, no alert.
    assert records(out, 'incident_resolved') == ['left_the_spot']
    assert not drives(out) and not notices(out)
    assert not records(robot.wait(RECHECK_S), 'recheck_started')  # No 30-minute visit.


def test_standing_up_seen_still_at_the_spot_is_looked_at_closer_and_closed_off_the_floor():
    robot = Robot()
    robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.frame(person('t1', state='suspected'))
    robot.now += 0.2
    robot.frame(person('t1', state='clear'))
    assert drives(robot.arrival('same_person'), 'approach')
    robot.drive('approach')
    robot.arrival('same_person')
    robot.drive('view')
    out = robot.posture(('standing', None), ('standing', None))
    assert records(out, 'incident_resolved') == ['off_floor_verified']


def test_the_vlm_is_told_who_each_track_is_and_whose_each_incident_is():
    robot = Robot()
    incident = robot.open(track='t1')
    bound, = [c for c in robot.log if c['kind'] == 'people' and 'incidents' in c]
    assert bound['incidents'] == {incident: robot.only().person}
    both = (person('t1'), person('t2', (6.0, 0.0)))
    tracks, = [c['tracks'] for c in robot.frame(*both) if c['kind'] == 'people']
    assert tracks['t1'] == robot.only().person and tracks['t2'] != tracks['t1']
    assert not kinds(robot.frame(*both), 'people')  # Only changes are told.


def test_after_a_restart_an_incident_is_bound_to_who_is_at_its_place():
    flow = FallFlow()
    s = Sighting('s1', 0.0, 'low', track='old', point=SPOT, robot=FROM)
    incident = Incident('i7', s, None, 0.0, place=SPOT)
    flow.restore([incident], 5.0)
    flow.drain()
    flow.people(Frame(6.0, 0, (person('new', (3.2, 0.0)),)), 6.0)
    out = flow.drain()
    assert incident.person is not None
    assert {'kind': 'people', 'incidents': {'i7': incident.person}} in out


def left_open(incident_id, idle, seen_at):
    """An incident restored after a restart, left open for the guardian."""
    s = Sighting(f'{incident_id}-first', 0.0, 'lying', track='old', point=SPOT, robot=FROM)
    return Incident(incident_id, s, None, 0.0, place=SPOT, idle=idle, seen_at=seen_at)


def test_after_a_restart_an_incident_unseen_for_30_minutes_takes_no_one_at_its_place():
    """10-20 15:14 (SWM25-269): lying down where the 10-19 22:32 (nobody) and 23:27 (person)
    incidents were left open joined them, so no incident of its own."""
    robot = Robot()
    robot.now = 100_000.0
    nobody = left_open('i1', 'nobody', robot.now - 60_000.0)
    person_ = left_open('i2', 'person', None)  # Kept before 10-20: not known.
    robot.flow.restore([nobody, person_], robot.now)
    robot.take()
    robot.frame(person('new', (3.2, 0.0)))
    assert nobody.person is None and person_.person is None
    s, out = robot.see('lying', track='new', point=(3.1, 0.0))
    assert not kinds(out, 'link') and not records(out, 'recheck_started')
    look, = looks(out, 'filter')  # Filtered as a suspicion of its own.
    robot.filter(s, 'suspect')
    assert robot.active() not in ('i1', 'i2') and drives(robot.log, 'approach')
    assert (nobody.state, nobody.idle, person_.state, person_.idle) == (
        'open', 'nobody', 'open', 'person')  # Still the guardian's to close.


def test_after_a_restart_an_incident_seen_within_30_minutes_takes_who_is_at_its_place():
    robot = Robot()
    robot.now = 100_000.0
    incident = left_open('i1', 'nobody', robot.now - (FORGET_S - 60.0))
    robot.flow.restore([incident], robot.now)
    robot.take()
    s, out = robot.see('lying', track='new', point=(3.1, 0.0))
    link, = kinds(out, 'link')
    assert (link['sighting_id'], link['incident_id']) == (s.sighting_id, 'i1')
    assert records(out, 'recheck_started') == ['person_seen_again']


def test_after_a_restart_the_30_minutes_run_on_until_someone_is_at_its_place():
    robot = Robot()
    robot.now = 100_000.0
    incident = left_open('i1', 'person', robot.now - (FORGET_S - 60.0))
    robot.flow.restore([incident], robot.now)
    robot.wait(60.0)
    s, out = robot.see('lying', track='new', point=(3.1, 0.0))
    assert not kinds(out, 'link') and looks(out, 'filter') and incident.person is None


def test_a_person_filtered_on_the_floor_is_filtered_again_with_a_new_sighting():
    # 10-17 21:31: the 30-minute refilter copied the 21:01 sighting under a new id the VLM
    # never saw (no first photo, no place, not restored after a restart).
    robot = Robot()
    s, _ = robot.see(track='t1', point=None, box=LEFT, view=1)
    robot.filter(s, 'ordinary', 'ordinary')
    assert not looks(robot.wait(RECHECK_S))  # Due, but nothing is copied.
    fresh, out = robot.see(track='t9', point=(2.0, 0.5), box=LEFT, view=1)
    look, = looks(out, 'filter')
    assert look['sighting_id'] == fresh.sighting_id and '+' not in look['sighting_id']
    robot.filter(fresh, 'suspect')
    assert robot.only().first.sighting_id == fresh.sighting_id and drives(robot.log, 'approach')


# ------------------------------------------------------------ the check's video (SWM25-268)


def clips(commands):
    return [(c['mark'], c['check_round']) for c in kinds(commands, 'clip')]


def test_the_video_starts_when_the_robot_gets_to_work_and_ends_at_the_judgment():
    robot = Robot()
    incident = robot.open(track='t1')
    assert clips(robot.log) == []  # Opened and sent, not started yet.
    robot.flow.resumed(incident, robot.now)  # The Manager took the drive.
    assert clips(robot.take()) == [('start', 1)]
    robot.to_posture()
    robot.posture(('standing', None), ('standing', None))
    assert clips(robot.log) == [('start', 1), ('end', 1)]


def test_waits_are_left_out_of_the_video():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.flow.blocked(incident, 'manual_drive', robot.now)  # Before any work: nothing yet.
    robot.wait(WAIT_ALERT_S)
    robot.flow.resumed(incident, robot.now)  # 직접 움직이기 ended: 발견 stays its own range.
    robot.drive('approach')
    robot.flow.blocked(incident, 'busy', robot.now)
    robot.wait(20)
    robot.flow.resumed(incident, robot.now)
    robot.arrival('same_person')
    robot.drive('view')
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('help')
    assert clips(robot.log) == [('start', 1), ('pause', 1), ('start', 1), ('end', 1)]


def test_without_a_map_place_the_video_starts_with_the_first_look():
    robot = Robot()
    robot.open(track='t1', point=None)
    assert clips(robot.log) == [('start', 1)]


def test_a_later_round_has_its_own_video():
    robot = Robot()
    incident = robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('okay')
    robot.wait(RECHECK_S - 60)
    robot.frame(person('t1'))
    robot.wait(60)
    assert robot.active() == incident
    robot.flow.resumed(incident, robot.now)
    robot.take()
    assert clips(robot.log) == [('start', 1), ('end', 1), ('start', 2)]


# ------------------------------------------------------------ alert grouping (SWM25-267)


def grouping(minutes, reason='confirmation_help_required', place=(3.5, 0.0), same=False):
    """Two alerts: an urgent one at SPOT, then another `minutes` later from `place`."""
    flow = FallFlow()
    s = Sighting('s1', 0.0, 'low', point=SPOT)
    first = Incident('first', s, 'P1', 0.0, place=SPOT)
    second = first if same else Incident('second', s, 'P2', 0.0, place=place)
    flow.incidents = {i.incident_id: i for i in (first, second)}
    flow._notify(first, 'confirmation_help_required')
    flow.now = minutes * 60.0
    flow._notify(second, reason)
    out = flow.drain()
    return ([c['reason'] for c in kinds(out, 'notify')],
            [(c['incident_id'], c['reason']) for c in kinds(out, 'record')
             if c['event'] == 'notification_grouped'])


def test_the_same_level_from_the_same_place_within_10_minutes_is_noted_not_sent():
    sent, noted = grouping(6)
    assert sent == ['confirmation_help_required']  # Only the first one.
    assert noted == [('first', 'confirmation_help_required'),
                     ('second', 'confirmation_help_required')]
    assert grouping(6, same=True)[1] == [('first', 'confirmation_help_required')]


def test_later_higher_further_or_placeless_alerts_are_sent():
    assert grouping(11) == (['confirmation_help_required'] * 2, [])
    assert grouping(6, reason='person_may_differ') == (
        ['confirmation_help_required', 'person_may_differ'], [])  # Another level.
    assert grouping(6, place=(5.0, 0.0)) == (['confirmation_help_required'] * 2, [])  # 2 m.
    assert grouping(6, place=None) == (['confirmation_help_required'] * 2, [])


def test_a_different_reason_at_the_same_level_is_not_place_grouped():
    assert grouping(6, reason='robot_could_not_confirm') == (
        ['confirmation_help_required', 'robot_could_not_confirm'], [])


def test_a_grouped_alert_does_not_count_as_urgent_sent():
    flow = FallFlow()
    s = Sighting('s1', 0.0, 'low', point=SPOT)
    first, second = (Incident(n, s, p, 0.0, place=SPOT) for n, p in (('a', 'P1'), ('b', 'P2')))
    flow.incidents = {'a': first, 'b': second}
    flow._notify(first, 'help_requested')
    flow._notify(second, 'help_requested')
    assert first.urgent_sent and not second.urgent_sent  # No closed_after_alert for b later.


# ------------------------------------------------------------ ReID splits (SWM25-267)


def test_a_reappearance_asks_the_vlm_and_an_unlike_answer_splits_off_someone_else():
    robot = Robot()
    for _ in range(3):  # Seen in enough frames to be remembered.
        robot.frame(person('a', (3.0, 1.0)))
        robot.wait(0.2)
    robot.wait(600)
    out = robot.frame(person('z', (3.3, 1.0)))
    compare, = kinds(out, 'compare')
    assert compare['a']['track'] == 'a' and compare['b']['track'] == 'z'
    s, out = robot.see(track='z', point=(3.3, 1.0))  # Uncertain meanwhile: filtered.
    robot.filter(s, 'suspect')
    incident = robot.only()
    assert incident.uncertain and incident.person == robot.flow.tracker.person_of('z')
    robot.flow.appearance(compare['request_id'], 0.4, robot.now)
    out = robot.take()
    new = robot.flow.tracker.person_of('z')
    assert new != compare['a'] and incident.person == new
    assert {'kind': 'people', 'at': compare['b']['at'], 'tracks': {'z': new}} in out


# ------------------------------- one check while uncertain, and gone means over (11-18)


def left_for_help(robot):
    """An incident left open with its person: the question got no usable answer."""
    incident = robot.open(track='t1')
    robot.to_posture()
    robot.posture(('floor', None))
    robot.drive('closer')
    robot.ask('help')
    assert robot.flow.incidents[incident].idle == 'person'
    return incident


def test_a_fall_of_that_number_at_that_place_joins_the_check_even_while_uncertain():
    """11-18 10:38: lying down once opened two incidents and was asked twice."""
    robot = Robot()
    robot.open(track='a', point=(3.0, 1.0))
    for _ in range(3):  # Too close, seen in three frames: uncertain who is who.
        robot.frame(person('a', (3.0, 1.0)), person('b', (3.3, 1.0)))
        robot.now += 0.2
    _, out = robot.see('motion', track='a', point=(3.1, 1.0), fall_moment='fall-2')
    assert [c['kind'] for c in out] == ['link'] and len(robot.flow.incidents) == 1
    # Its place not measured: maybe the other one, checked separately as before.
    _, out = robot.see('motion', track='a', point=None, fall_moment='fall-3')
    assert looks(out, 'filter') and not kinds(out, 'link')


def test_someone_left_for_the_guardian_and_unseen_five_minutes_is_over():
    """11-18 10:18: lying down again 18 minutes later only joined the old incident."""
    robot = Robot()
    old = left_for_help(robot)
    robot.wait(REDETECT_S + 1)
    s, out = robot.see('lying', track='t1')
    assert looks(out, 'filter') and not kinds(out, 'link')
    out = robot.filter(s, 'suspect')
    assert drives(out, 'approach') and robot.active() != old
    kept = robot.flow.incidents[old]
    assert kept.state == 'open' and kept.idle == 'person' and kept.over  # The guardian's.


def test_someone_left_for_the_guardian_and_still_seen_there_is_not_asked_again():
    robot = Robot()
    old = left_for_help(robot)
    for _ in range(800):  # Lying there, seen twice a second for almost seven minutes.
        robot.now += 0.5
        robot.frame(person('t1'))
    _, out = robot.see('lying', track='t1')
    assert [c['incident_id'] for c in kinds(out, 'link')] == [old]
    assert not looks(out, 'filter') and robot.active() is None


def test_someone_left_for_the_guardian_who_stood_up_is_over():
    robot = Robot()
    old = left_for_help(robot)
    robot.frame(person('t1', state='suspected'))
    robot.now += 0.2
    robot.frame(person('t1', state='clear'))
    assert robot.flow.incidents[old].over
    robot.now += 30
    _, out = robot.see('lying', track='t1')  # Down again half a minute later: a new one.
    assert looks(out, 'filter') and not kinds(out, 'link')


def test_someone_left_for_the_guardian_and_suspected_elsewhere_is_a_new_incident():
    robot = Robot()
    old = left_for_help(robot)
    for step in range(1, 9):  # Seen moving 2 m along the floor.
        robot.now += 0.2
        robot.frame(person('t1', (3.0, step * 0.25)))
    _, out = robot.see('lying', track='t1', point=(3.0, 2.0))
    assert looks(out, 'filter') and not kinds(out, 'link')
    assert robot.flow.incidents[old].over
    # Cloud's place is measured on its box (11-17: 1.3 m off): not "elsewhere" by it.
    robot = Robot()
    old = left_for_help(robot)
    _, out = robot.see('cloud', track=None, point=(3.0, 1.4), box=(0.1, 0.1, 0.9, 0.6))
    assert not robot.flow.incidents[old].over


BAG = (0.61, 0.29, 0.74, 0.49)
BODY = (0.05, 0.30, 0.60, 0.60)


def _in_view(robot, observation, seconds=3.0, view=0):
    for _ in range(int(seconds / 0.25)):
        robot.frame(observation, view=view)
        robot.wait(0.25)


def _bag_filtered(robot):
    """A bag at SPOT, seen for a while, filtered by Cloud as ordinary: remembered."""
    _in_view(robot, Observation('y1', BAG, SPOT), 1.0)
    s, _ = robot.see('lying', track='y1', box=BAG, view=0)
    robot.filter(s, 'ordinary', 'ordinary')
    robot.wait(SHORT_GONE_S + 5.0)  # Not detected for a while.
    return robot.flow.tracker.person_of('y1')


def test_someone_given_a_filtered_number_elsewhere_in_the_image_is_filtered_again():
    # 11-18: a bag Cloud filtered as ordinary keeps its number; someone seen within 1 m of
    # it while it is not detected is given that number, and lying there was passed over.
    robot = Robot()
    bag = _bag_filtered(robot)
    near = (SPOT[0], SPOT[1] + 0.6)
    _in_view(robot, Observation('y2', BODY, near), REID_WAIT_S + 1.0)
    assert robot.flow.tracker.person_of('y2') == bag
    assert not robot.flow.tracker.uncertain(bag)
    _, out = robot.see('lying', track='y2', box=BODY, point=near, view=0)
    assert looks(out, 'filter')  # Not passed over: Cloud looks at who lies there now.


def test_a_filtered_thing_back_in_the_same_box_stays_remembered():
    # The bag under a new YOLO track, in the box Cloud filtered: no new Cloud look.
    robot = Robot()
    bag = _bag_filtered(robot)
    _in_view(robot, Observation('y2', BAG, SPOT), REID_WAIT_S + 1.0)
    assert robot.flow.tracker.person_of('y2') == bag
    assert not robot.flow.tracker.uncertain(bag)
    _, out = robot.see('lying', track='y2', box=BAG, view=0)
    assert not looks(out, 'filter')


def test_a_filtered_number_taken_after_the_robot_moved_is_filtered_again():
    # Another view: boxes do not compare, so the memory is not trusted.
    robot = Robot()
    bag = _bag_filtered(robot)
    _in_view(robot, Observation('y2', BAG, SPOT), REID_WAIT_S + 1.0, view=1)
    assert robot.flow.tracker.person_of('y2') == bag
    assert not robot.flow.tracker.uncertain(bag)
    _, out = robot.see('lying', track='y2', box=BAG, view=1)
    assert looks(out, 'filter')


def test_a_checked_person_given_their_number_back_is_not_filtered_again():
    # Only what Cloud filtered alone: someone the robot checked and closed keeps the
    # 30 minutes (decision 3) under a new YOLO track anywhere in the image.
    robot = Robot()
    _in_view(robot, Observation('y1', BODY, SPOT), 1.0)
    who = robot.flow.tracker.person_of('y1')
    robot.flow.memory.append(Memory(who, 'person', 'floor', robot.now, 'an-incident'))
    robot.wait(SHORT_GONE_S + 5.0)
    _in_view(robot, Observation('y2', BAG, SPOT), REID_WAIT_S + 1.0)
    assert robot.flow.tracker.person_of('y2') == who
    _, out = robot.see('lying', track='y2', box=BAG, view=0)
    assert not looks(out, 'filter')


def test_disabled_approach_checks_and_asks_in_place_with_a_known_map_point():
    robot = Robot(approach_enabled=False)
    robot.open(track='t1', point=SPOT)
    assert looks(robot.log, 'posture')
    assert kinds(robot.posture(('floor', None)), 'ask')
    assert kinds(robot.ask('help_request'), 'notify')
    assert robot.only().place == SPOT
    assert not drives(robot.log)


def test_disabled_approach_never_returns_after_closing_without_a_question():
    robot = Robot(approach_enabled=False)
    robot.open(track='t1', point=SPOT)
    out = robot.posture(('standing', None), ('standing', None))
    assert records(out, 'incident_resolved') == ['off_floor_verified']
    assert not drives(robot.log)


def test_wait_alert_emits_stop_before_revisit_when_approach_is_disabled():
    robot = Robot(approach_enabled=False)
    incident = robot.open(track='t1', point=SPOT)
    assert kinds(robot.posture(('floor', None)), 'ask')
    robot.flow.blocked(incident, 'busy', robot.now)
    robot.take()
    robot.now += WAIT_ALERT_S
    robot.flow.tick(robot.now)
    out = robot.take()
    command_kinds = [c['kind'] for c in out]
    assert 'stop' in command_kinds and looks(out, 'posture')
    assert command_kinds.index('stop') < command_kinds.index('look')


def test_guard_open_emits_left_open_so_restart_keeps_incident_idle():
    robot = Robot()
    sighting, _ = robot.see('lying', track='t1', point=SPOT)
    robot.flow.filter_answered(
        sighting.sighting_id, 'guard', robot.now, reason='cloud_consent_missing')
    out = robot.take()
    assert robot.only().idle == 'person'
    assert [c['who'] for c in kinds(out, 'left_open')] == ['person']
    assert records(out, 'analysis_unavailable') == ['cloud_consent_missing']


@pytest.mark.parametrize('reason', [
    'cloud_payment_required', 'cloud_auth_required', 'cloud_quota_exhausted',
])
def test_cloud_unavailable_on_arrival_asks_directly_without_view_loop(reason):
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.flow.arrival_answered(robot.active(), 'failed', robot.now, reason=reason)
    out = robot.take()
    assert kinds(out, 'ask') and not drives(out, 'view') and not looks(out, 'posture')


def test_cloud_unavailable_after_view_returns_closer_before_asking():
    robot = Robot()
    robot.open(track='t1')
    robot.drive('approach')
    robot.flow.arrival_answered(robot.active(), 'failed', robot.now, reason='cloud_timeout')
    assert drives(robot.take(), 'view')
    robot.drive('view')
    robot.flow.arrival_answered(
        robot.active(), 'failed', robot.now, reason='cloud_payment_required')
    out = robot.take()
    assert drives(out, 'closer') and not looks(out, 'posture')


def test_wait_alert_with_queued_incident_does_not_charge_other_incidents_time():
    robot = Robot()
    first = robot.open(track='t1', point=(3.0, 0.0))
    s2, _ = robot.see(track='t2', point=(6.0, 0.0))
    robot.filter(s2, 'suspect')
    robot.flow.blocked(first, 'manual_drive', robot.now)
    robot.take()
    robot.wait(WAIT_ALERT_S)
    second = robot.active()
    assert second is not None and second != first
    assert robot.flow.incidents[first].waiting_since is None
    assert robot.flow.incidents[first].waited == pytest.approx(WAIT_ALERT_S)
    # While the second incident runs for 10 minutes, the first must not hit WAIT_LIMIT_S.
    robot.now += WAIT_LIMIT_S
    robot.drive('approach')
    robot.arrival('same_object')
    assert robot.active() == first
    assert robot.flow.incidents[first].state == 'open'


def test_crowd_candidate_cap_rate_limit_drop_and_uncertain_same_track_dedup():
    from malbut_agent_server.fall_rules.fall_flow import MAX_CANDIDATES

    robot = Robot()
    # Two close people become uncertain; repeated sightings on the exact same track
    # must reuse the pending candidate instead of flooding VLM filter looks.
    for _ in range(3):
        robot.frame(person('a', (3.0, 1.0)), person('b', (3.2, 1.0)))
        robot.now += 0.2
    s_b1, out1 = robot.see(track='b', point=(3.2, 1.0), box=LEFT)
    assert len(looks(out1, 'filter')) == 1
    _, out2 = robot.see(track='b', point=(3.2, 1.0), box=LEFT)
    assert not looks(out2, 'filter')

    # Fill up to MAX_CANDIDATES with distinct people; extra non-fall sightings are capped.
    for idx in range(MAX_CANDIDATES + 2):
        robot.see(track=f'crowd-{idx}', point=(10.0 + idx * 3.0, 0.0))
    assert len(robot.flow.candidates) == MAX_CANDIDATES

    # Local cloud_rate_limited failure while other checks exist must not fail open.
    robot.flow.filter_answered(
        s_b1.sighting_id, 'failed', robot.now, reason='cloud_rate_limited',
    )
    out = robot.take()
    assert records(out, 'candidate_dropped') == ['cloud_rate_limited']
    assert not robot.flow.incidents
