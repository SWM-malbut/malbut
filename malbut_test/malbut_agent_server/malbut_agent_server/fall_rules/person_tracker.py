"""Who is who across YOLO-Pose frames, for the fall rules (SWM25-267, 2026-10-19).

The VLM sends every frame as numbers (``fall_people``): each person's YOLO track,
box, posture and map place by depth. This module decides who is the same person
(input, judgment and action: the judgment belongs to the Agent). The fall rules
then attach an incident to a person, not to a sighting.

A frame's observations go to people in this order (design decision 3):
  1. the same YOLO track seen within a second, unless the place jumped further than
     the person could have gone (YOLO handed the track to someone else, 10-17 95bd);
  2. the nearest person seen within five seconds who could have gone that far, unless
     someone unseen was at that place (4), or neither place nor box carries them on
     (a new number, uncertain with them);
  3. without a map place (no depth): the same view's box overlap;
  4. someone unseen for up to 30 minutes within 1 m of where they were last seen;
  5. otherwise a new person.
Two people too close to tell apart are "uncertain" (decision 4): the tracking goes on
with the likeliest one, and the fall rules check a suspicion of either separately.
Without a map place only someone near counts: the same view's box overlapping, or
someone just gone from another view, whose box cannot be compared (design decision 2).
It clears when one of them stayed put while the other came and left, when depth comes
back for a number made without it at the last place of one of them (decision 2, as
reappearing within 1 m), when for a minute only one of them was seen and in one place
(SOLO_S), when two of them have not met again for a minute (LINK_S: the link between
them is committed and the group splits into what is still linked), or when the other
is forgotten (30 minutes unseen). Nothing else clears it; Cloud's "same person" does
not (it told different people apart 1 of 8 times on 10-18).

A new number counts as someone else only once it was seen in SETTLE_HITS frames: until
then it makes no one uncertain and is no one's rival (10-19 18:28 robot test: one
person entering at the screen edge got boxes for a frame or two that became 18 more
numbers and one uncertain group that never cleared; tentative tracks as in DeepSORT,
and an ambiguity committed after a horizon as in MHT's N-scan pruning). Groups are
linked pairs, not a lasting whole: as MHT clusters are split once their tracks stop
sharing measurements and JPDA forms its clusters each scan (10-17 evening replay: one
group held both people's numbers 85% of the time, so neither was ever alone). Before
either of these commits, ReID is asked whether each one still looks as when first linked
(their track then against their track now); clearly unlike under one of the numbers
(below REID_SPLIT, the splitting threshold) keeps them uncertain a minute more, as ReID
only ever separates. No answer in REID_WAIT_S: committed by place alone.

ReID only splits (decision 10): someone reappearing where one unseen person was is that
person, uncertain until the VLM says how alike the two looked (two looks against two);
clearly unlike (below REID_SPLIT) is someone else. It never joins anyone.

One person, one number, when they fill the screen (2026-11-17 09:14, one person lying
0.8 m from the robot became three incidents and was asked three times):
  - a new track without a map place whose box lies PART_INSIDE in the box of someone
    seen in the same frame is another box on that body, not someone new. YOLO gave the
    lying body a second box for 43 s (0.34-0.45 of the smaller box inside the other;
    the detector only drops boxes overlapping 0.85). Two people lying that close are
    checked as one (the user, 11-17: the robot goes there and the guardian is told
    either way). Measured further away than the person could have gone (as a track
    whose place jumped), it is someone else after all: not by MERGE_M, the torso place
    of that still body moved 0.85 m between frames;
  - a suspicion without a track (Cloud's) is whoever the frames showed under its box at
    that time, before its own map place: Cloud's place is measured on its box, and was
    1.3 m from the torso place of the person its box covered by 0.87.

A box for a moment is no one, and something new beside someone just gone is not simply
them (2026-11-18 10:19, one person and a bag under the bed: the bag took the number of
the person who had just left 0.97 m away, its suspicions joined their incident for 18
minutes, and they came back as a seventh new number):
  - a number not seen in SETTLE_HITS frames is forgotten once unseen SHORT_GONE_S, not
    kept for 30 minutes; a suspicion counts as SETTLE_HITS frames at once. A hanging
    sleeve made 79 numbers in 63 minutes, and with MAX_PEOPLE reached the oldest were
    dropped: 298 numbers on three days, 102 of them settled, none 30 minutes unseen;
  - a new track in reach of someone just seen goes to someone unseen instead who is
    within REAPPEAR_M and AMBIGUOUS_M nearer: whoever was at that place (the bag's own
    number 0.02-0.08 m away against the person 0.86-1.01 m away);
  - a new track in reach of someone just seen, further than AMBIGUOUS_M from them and
    its box overlapping theirs less than BOX_IOU, is a new number uncertain with them:
    neither the image nor the place carries them on. Of 5,879 such handovers on five
    days 5,581 overlapped by half or more; 33 were this far and this unlike.

Pure: no ROS, transport or clock. Starting values, to be tuned on recorded days:
~/fall-person-tracking-design-20261019.md (decisions 3-5).
"""

from collections import deque
from dataclasses import dataclass, field
import math
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

TRACK_GAP_S = 1.0       # a YOLO track names a person this long after it was last seen
BASE_M = 0.5            # how far someone could have gone: BASE_M + WALK_MPS x time unseen
WALK_MPS = 1.5
MAX_M = 3.0
AMBIGUOUS_M = 0.5       # two candidates closer than this to each other: cannot choose
BOX_IOU = 0.3           # without a map place, the same view's boxes must overlap this much
SHORT_GONE_S = 5.0      # unseen longer than this: "unseen", matched only by reappearing
REAPPEAR_M = 1.0        # an unseen person seen again within 1 m is the same person
FORGET_S = 1800.0       # unseen for 30 minutes: forgotten (the same as the fall rules)
MAX_PEOPLE = 64
MAX_GROUP_SIZE = 6      # prevent dense crowds from chaining into one mega-group
MERGE_M = 0.5           # two people this close: who is who becomes uncertain
MERGE_IOU = 0.5         # the same without map places
STAY_S, STAY_M = 10.0, 0.3   # stayed put before the encounter: within STAY_M for STAY_S
RESOLVE_M = 0.5         # after they part, the one observation near that place is that person
# Appearance similarity below this: someone else. The robot's encoder on the Jetson,
# two against two, 10-17 pairs (10-19): 5 of 8 others split, 0 of 9 same people.
REID_SPLIT = 0.62
REID_WAIT_S = 5.0       # no answer by then: by place alone
PART_INSIDE = 0.3       # of the smaller box inside the other: another box on that body
SETTLE_HITS = 3         # frames a new number is seen in before it counts as someone else
SOLO_S = 60.0           # uncertain, but only one of them seen, in one place, this long: clear
LINK_S = 60.0           # two not met again (close, or one taken for the other) this long: apart
# Up without a clear pose check (SWM25-269): the low camera cuts off the head and shoulders
# of someone standing 1-2 m away, so YOLO-Pose says unknown, not clear (10-20 15:16; no
# suspected -> clear at all in the 10-19/20 robot logs). Someone who lay down is taken as up
# when for STAND_S their box stands (taller than STAND_SHAPE x its width and STAND_H of the
# image) or they are STOOD_M from where they lay. It only sends the robot to look.
STAND_S = 2.0
STAND_SHAPE = 2.0
STAND_H = 0.35          # a corner scrap of someone is no standing body (10-20 05:31)
STOOD_M = 1.0
_WAITING = object()     # a ReID check asked, not answered yet


@dataclass(frozen=True)
class Observation:
    """One person in one frame, as the VLM measured it."""

    track: Optional[str]
    box: Optional[Tuple[float, float, float, float]]
    point: Optional[Tuple[float, float]]
    state: str = 'unknown'   # clear, suspected, unknown (YOLO-Pose posture check)


@dataclass(frozen=True)
class Frame:
    at: float
    view: int
    people: Tuple[Observation, ...]
    stationary: bool = True   # the robot stood still: a moving camera's places jump


@dataclass
class Person:
    person_id: str
    track: Optional[str]
    point: Optional[Tuple[float, float]]
    point_at: float
    box: Optional[Tuple[float, float, float, float]]
    view: Optional[int]
    first_seen: float
    last_seen: float
    posture: str = 'unknown'
    places: deque = field(default_factory=lambda: deque(maxlen=64))  # (at, point)
    down_point: Optional[Tuple[float, float]] = None  # where they last lay (suspected)
    standing_since: Optional[float] = None   # a standing box since, while unknown
    away_since: Optional[float] = None       # STOOD_M from where they lay since
    unplaced: bool = False   # made without a map place while uncertain: recovered by place
    hits: int = 0            # frames seen in
    waiting: tuple = ()      # who could be this one, made uncertain once it settles
    also: Dict[str, float] = field(default_factory=dict)  # other tracks on this body: seen at


@dataclass
class Group:
    """People who may have swapped; ``anchors``: who stayed put before, and where."""

    members: set
    since: float
    anchors: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    # Only one of them seen since: who, since when, last seen, and where (place, view, box).
    solo: Optional[str] = None
    solo_since: float = 0.0
    solo_last: float = 0.0
    solo_where: tuple = (None, None, None)
    links: Dict[frozenset, float] = field(default_factory=dict)  # pair -> when they last met
    refs: Dict[str, tuple] = field(default_factory=dict)  # member -> (track, at) when linked
    check: Optional[dict] = None   # ReID asked before committing: requests, since


@dataclass
class FrameResult:
    assignments: Dict[str, str]                         # YOLO track -> person in this frame
    changed: Dict[str, str]                             # tracks whose person changed
    stood_up: List[str]                                 # suspected -> clear or seen up
    merged: Dict[str, str] = field(default_factory=dict)  # retired number -> that person


def _parts(links):
    """The linked groups of people in ``links`` (pairs), each a set."""
    parts = []
    for pair in links:
        joined = [part for part in parts if part & pair]
        merged = set(pair).union(*joined)
        parts = [part for part in parts if part not in joined] + [merged]
    return parts


def _inside(a, b):
    """How much of the smaller box lies in the other."""
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.0
    return width * height / min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))


def _iou(a, b):
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.0
    inter = width * height
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


class PersonTracker:
    def __init__(self, run_id=None):
        # A new prefix each start: an Agent restarted under a running VLM never reuses
        # a person number for someone else (the people boxes are kept by number).
        self.run_id = run_id or uuid4().hex[:4]
        self.people: Dict[str, Person] = {}
        self.groups: List[Group] = []
        self._count = 0
        self._sent: Dict[str, str] = {}   # track -> person last reported
        self.reid = True
        self.pending: Dict[str, dict] = {}   # ReID request -> who reappeared, and as what
        self._requests: List[dict] = []
        self._checks: Dict[str, object] = {}  # ReID request before a commit -> its answer
        self._parts: List[tuple] = []  # (observation, person): another box on that body
        self._took: Dict[str, tuple] = {}  # person -> (box, view) of a new box given their number

    # ------------------------------------------------------------ queries

    def uncertain(self, person_id):
        return (any(person_id in g.members for g in self.groups)
                or any(p['person'] == person_id for p in self.pending.values()))

    def take_requests(self):
        """ReID comparisons to ask the VLM: request_id, a (before) and b (after)."""
        out, self._requests = self._requests, []
        return out

    def take_taken(self):
        """Numbers a newly seen box was given since the last call: person -> (box, view).
        The same one back, or someone else where they were (the rules cannot tell)."""
        out, self._took = self._took, {}
        return out

    def person_of(self, track):
        return self._sent.get(track)

    # ------------------------------------------------------------ inputs

    def update(self, frame):
        """One pose frame: who each observation is, and what changed."""
        t = frame.at
        self._forget(t)
        self.expire(t)
        taken = {}
        stood_up = []
        newly_placed = set()
        for obs, person in self._match(frame.people, t, frame.view):
            taken[id(obs)] = person
            if person.point is None and obs.point is not None and person.first_seen < t:
                newly_placed.add(person.person_id)
            self._note_taken(person, obs, t, frame.view)
            if self._apply(person, obs, t, frame.view, frame.stationary):
                stood_up.append(person.person_id)
            person.hits += 1
        for person in self.people.values():
            person.also = {k: at for k, at in person.also.items() if t - at <= TRACK_GAP_S}
        parts = {obs.track: person for obs, person in self._parts}
        for track, person in parts.items():
            person.also[track] = t
            person.last_seen = max(person.last_seen, t)
        seen = [(obs, taken[id(obs)]) for obs in frame.people if id(obs) in taken]
        self._settle(seen, t)
        merged = self._recover(seen, t, newly_placed, stood_up)
        if merged:
            parts = {track: self.people.get(merged.get(p.person_id, p.person_id), p)
                     for track, p in parts.items()}
        self._merge(seen, t)
        self._unlink(t)
        self._release(seen, t, frame.view)
        # After a release may have swapped two people: each one's track now.
        assignments = {person.track: person.person_id for _, person in seen if person.track}
        assignments.update((track, person.person_id) for track, person in parts.items()
                           if track in person.also)
        changed = {k: v for k, v in assignments.items() if self._sent.get(k) != v}
        self._sent.update(changed)
        return FrameResult(assignments, changed, stood_up, merged)

    def expire(self, t):
        """ReID questions unanswered for REID_WAIT_S: by place alone."""
        for request_id, wait in list(self.pending.items()):
            if t - wait['since'] > REID_WAIT_S:
                del self.pending[request_id]

    def assign(self, obs, at, view):
        """A suspicion, which the VLM sends before its frame: (person, uncertain)."""
        self._forget(at)
        self.expire(at)
        person = self._shown(obs, at, view)
        if person is None:
            (_, person), = self._match((obs,), at, view)
            self._note_taken(person, obs, at, view)
            self._apply(person, obs, at, view)
        person.hits = max(person.hits, SETTLE_HITS)  # Suspected: someone, not a moment's box.
        # Its track's number goes to the VLM with the next frame, which follows at once.
        return person.person_id, self.uncertain(person.person_id)

    # ------------------------------------------------------------ matching

    def _shown(self, obs, t, view):
        """Whose suspicion this is by what the frames show: another track on a body, or
        a box without a track (Cloud's, which arrives seconds late) over someone's box
        in that view. None: by track and place, as any observation."""
        if obs.track:
            return self._whole(obs.track, t)
        if obs.box is None:
            return None
        shown = [(_iou(obs.box, p.box), p) for p in self.people.values()
                 if p.box and p.view == view and p.first_seen <= t
                 and t - p.last_seen <= TRACK_GAP_S]
        overlap, person = max(shown, key=lambda x: x[0], default=(0.0, None))
        return person if overlap >= BOX_IOU else None

    def _whole(self, track, t):
        """The person this track is another box on, seen within a second."""
        return next((p for p in self.people.values()
                     if t - p.also.get(track, -math.inf) <= TRACK_GAP_S), None)

    def _reach(self, person, t):
        return min(MAX_M, BASE_M + WALK_MPS * max(0.0, t - person.point_at))

    @staticmethod
    def _settled(person):
        """Seen in enough frames to count as someone else (not a box for a moment)."""
        return person.hits >= SETTLE_HITS

    def _match(self, observations, t, view):
        """Each observation with its person (an existing one or a new one)."""
        result, used, rest = [], set(), []
        self._parts = []
        tracks = {obs.track for obs in observations if obs.track}
        # 1. The same YOLO track, unless the place jumped (the track went to someone else).
        for obs in observations:
            whole = self._whole(obs.track, t) if obs.track else None
            if whole is not None and whole.track not in tracks:
                # The body's first box is gone: this one carries the person on.
                del whole.also[obs.track]
                whole.track = obs.track
            elif (whole is not None and obs.point and whole.point
                  and math.dist(obs.point, whole.point) > self._reach(whole, t)):
                del whole.also[obs.track]  # Further than they could be: someone else.
            elif whole is not None:
                self._parts.append((obs, whole))
                continue
            person = next((p for p in self.people.values() if obs.track and p.track == obs.track
                           and t - p.last_seen <= TRACK_GAP_S and p.person_id not in used), None)
            if (person is not None and obs.point and person.point
                    and math.dist(obs.point, person.point) > self._reach(person, t)):
                person.track = None
                person = None
            if person is None:
                rest.append(obs)
            else:
                used.add(person.person_id)
                result.append((obs, person))
        # 2. The nearest person seen within five seconds who could have gone that far.
        recent = [p for p in self.people.values() if t - p.last_seen <= SHORT_GONE_S]
        pairs = sorted(
            ((math.dist(obs.point, p.point), i, p) for i, obs in enumerate(rest) if obs.point
             for p in recent if p.point and math.dist(obs.point, p.point) <= self._reach(p, t)),
            key=lambda x: (x[0], x[1]))
        by_obs: Dict[int, List[Tuple[float, Person]]] = {}
        for distance, i, person in pairs:
            by_obs.setdefault(i, []).append((distance, person))
        placed, later = set(), set()
        for distance, i, person in pairs:
            if i in placed or i in later or person.person_id in used:
                continue
            obs = rest[i]
            if person.track != obs.track and self._was_there(obs, distance, t, used):
                later.add(i)  # Whoever was at that place, not the one who just left (4).
                continue
            placed.add(i)
            if (person.track != obs.track and distance > AMBIGUOUS_M and self._settled(person)
                    and obs.box and person.box and person.view == view
                    and _iou(obs.box, person.box) < BOX_IOU):
                # Neither the place nor the image carries them on: maybe someone else,
                # uncertain with them once seen in SETTLE_HITS frames (_settle).
                fresh = self._new(obs, t)
                fresh.waiting = (person.person_id,)
                used.add(fresh.person_id)
                result.append((obs, fresh))
                continue
            rivals = [p for d, p in by_obs[i] if p is not person
                      and p.person_id not in used and d - distance < AMBIGUOUS_M
                      and self._settled(p)]
            used.add(person.person_id)
            result.append((obs, person))
            if rivals:
                self._group([person, *rivals], t)  # Cannot choose: the likeliest, uncertain.
        rest = [obs for i, obs in enumerate(rest) if i not in placed]
        # 3. No map place: the same view's box overlap.
        left = []
        for obs in rest:
            person = None
            if obs.point is None and obs.box is not None:
                scored = [(_iou(obs.box, p.box), p) for p in recent
                          if p.person_id not in used and p.box and p.view == view]
                best = max(scored, key=lambda x: x[0], default=(0.0, None))
                person = best[1] if best[0] >= BOX_IOU else None
            if person is None and obs.point is None and obs.box is not None and obs.track:
                # A new track inside the box of someone in this frame: on that body.
                inside, whole = max(((_inside(obs.box, o.box), p) for o, p in result
                                     if o.box is not None), key=lambda x: x[0],
                                    default=(0.0, None))
                if inside >= PART_INSIDE:
                    self._parts.append((obs, whole))
                    continue
            if person is None:
                left.append(obs)
            else:
                used.add(person.person_id)
                result.append((obs, person))
        # 4-5. Seen again after a while, or a new person.
        for obs in left:
            person = self._reappear(obs, t, view, used)
            used.add(person.person_id)
            result.append((obs, person))
        return result

    def _was_there(self, obs, distance, t, used):
        """Someone unseen was at this place, AMBIGUOUS_M nearer than the one just seen
        (``distance`` away): the observation is theirs to reappear as."""
        return any(p.point and t - p.last_seen > SHORT_GONE_S and p.person_id not in used
                   and self._settled(p)
                   and math.dist(obs.point, p.point) <= REAPPEAR_M
                   and distance - math.dist(obs.point, p.point) >= AMBIGUOUS_M
                   for p in self.people.values())

    def _reappear(self, obs, t, view, used):
        gone = [p for p in self.people.values() if p.person_id not in used]
        if obs.point is not None:
            near = sorted(((math.dist(obs.point, p.point), p) for p in gone
                           if p.point and t - p.last_seen > SHORT_GONE_S
                           and math.dist(obs.point, p.point) <= REAPPEAR_M), key=lambda x: x[0])
            if not near:
                return self._new(obs, t)
            person = near[0][1]
            rivals = [p for d, p in near[1:]
                      if d - near[0][0] < AMBIGUOUS_M and self._settled(p)]
            if rivals:
                self._group([person, *rivals], t)
            elif self.reid and person.track and obs.track:
                self._ask_appearance(person, obs, t)
            return person
        # No map place: anyone near who could be this one makes it uncertain (exception
        # "else decision 4"); only when nobody could be is it simply a new person. Near
        # is the same view's last box overlapping; boxes from another view do not
        # compare (the robot moved), so there anyone gone within five seconds could be.
        # (10-19, design decision 2 "근처": it had counted anyone gone within five
        # seconds anywhere on screen.)
        plausible = []
        for p in gone:
            if not self._settled(p):
                continue  # A box for a moment is no one's rival.
            if obs.box and p.box and p.view == view:
                if _iou(obs.box, p.box) > 0:
                    plausible.append(p)
            elif t - p.last_seen <= SHORT_GONE_S:
                plausible.append(p)
        person = self._new(obs, t)
        if plausible:
            # Uncertain with them once it is seen in SETTLE_HITS frames (_settle).
            person.unplaced = True
            person.waiting = tuple(p.person_id for p in plausible)
        return person

    def _ask_appearance(self, person, obs, t):
        request_id = uuid4().hex
        self.pending[request_id] = dict(
            person=person.person_id, since=t,
            before={k: getattr(person, k) for k in (
                'track', 'point', 'point_at', 'box', 'view', 'last_seen', 'posture')})
        self._requests.append(dict(request_id=request_id,
                                   a=dict(track=person.track, at=person.last_seen),
                                   b=dict(track=obs.track, at=t)))

    def answer(self, request_id, similarity):
        """The VLM's appearance similarity; a split returns (old, new person, since)."""
        if request_id in self._checks:
            self._checks[request_id] = similarity  # Read before a commit (_verdict).
            return None
        wait = self.pending.pop(request_id, None)
        person = self.people.get(wait['person']) if wait else None
        if person is None or similarity is None or similarity >= REID_SPLIT:
            return None  # Alike enough, or unknown: by place.
        new = self._new(Observation(None, None, None), wait['since'])
        new.first_seen = wait['since']
        for name in ('track', 'point', 'point_at', 'box', 'view', 'last_seen', 'posture'):
            setattr(new, name, getattr(person, name))
            setattr(person, name, wait['before'][name])
        new.places = deque((p for p in person.places if p[0] >= wait['since']), maxlen=64)
        person.places = deque((p for p in person.places if p[0] < wait['since']), maxlen=64)
        if new.track:
            self._sent[new.track] = new.person_id
        return person.person_id, new.person_id, wait['since']

    def _new(self, obs, t):
        self._count += 1
        person = Person(f'{self.run_id}:P{self._count}', None, None, -math.inf, None, None, t, t)
        self.people[person.person_id] = person
        while len(self.people) > MAX_PEOPLE:
            oldest = min(self.people.values(), key=lambda p: p.last_seen)
            self._drop(oldest.person_id)
        return person

    def _note_taken(self, person, obs, t, view):
        if person.first_seen < t and obs.track != person.track:
            self._took[person.person_id] = (obs.box, view)

    def _apply(self, person, obs, t, view, still=None):
        """Update a matched person; True when they stood up (suspected -> clear or seen
        up). ``still``: whether the robot stood still, None for a suspicion (no frame)."""
        if obs.track:
            for other in self.people.values():
                if other is not person and other.track == obs.track:
                    other.track = None
            person.track = obs.track
        if obs.point is not None:
            person.point, person.point_at = tuple(obs.point), t
            person.places.append((t, person.point))
        if obs.box is not None:
            person.box, person.view = tuple(obs.box), view
        person.last_seen = max(person.last_seen, t)
        stood_up = person.posture == 'suspected' and (
            obs.state == 'clear'
            or (obs.state == 'unknown' and self._seen_up(person, obs, t, still)))
        if obs.state == 'suspected':
            person.standing_since = person.away_since = None
            if obs.point is not None:
                person.down_point = tuple(obs.point)
        if obs.state != 'unknown':
            person.posture = obs.state
        elif stood_up:
            person.posture = 'clear'  # Taken as up: told once.
        return stood_up

    @staticmethod
    def _seen_up(person, obs, t, still):
        """Up without a clear pose check: a standing box, or away from where they lay,
        while the robot stands still (10-19 22:33 a turning robot moved a lying place 1.1 m)."""
        if still is None:
            return False  # A suspicion between frames: the frames decide.
        if not still:
            person.standing_since = person.away_since = None
            return False
        box = obs.box
        if box is None or box[3] - box[1] < max(STAND_H, STAND_SHAPE * (box[2] - box[0])):
            person.standing_since = None
        elif person.standing_since is None:
            person.standing_since = t
        if obs.point is not None:  # Without depth it keeps what it had.
            if (person.down_point is None
                    or math.dist(obs.point, person.down_point) < STOOD_M):
                person.away_since = None
            elif person.away_since is None:
                person.away_since = t
        return any(since is not None and t - since >= STAND_S
                   for since in (person.standing_since, person.away_since))

    # ------------------------------------------------------------ uncertain

    def _settle(self, seen, t):
        """A new number seen in SETTLE_HITS frames now counts: uncertain with whoever
        could be it and is still unseen."""
        here = {p.person_id for _, p in seen}
        for _, person in seen:
            if not person.waiting or not self._settled(person):
                continue
            others = [self.people[i] for i in person.waiting
                      if i in self.people and i not in here]
            person.waiting = ()
            if others:
                self._group([person, *others], t)
            else:
                person.unplaced = False

    def _merge_recovered(self, old, person, obs, t, stood_up, *, ask_reid=True):
        """Fold a formerly unplaced ``person`` into unseen ``old`` once depth arrives."""
        old_track = old.track
        if ask_reid and self.reid and old.track and obs.track:
            self._ask_appearance(old, obs, t)
        if old.posture == 'suspected' and person.posture == 'clear':
            stood_up.append(old.person_id)
        for name in ('track', 'point', 'point_at', 'box', 'view'):
            setattr(old, name, getattr(person, name))
        if person.posture != 'unknown':
            old.posture = person.posture
        if person.down_point is not None:
            old.down_point = person.down_point
        old.last_seen = max(old.last_seen, person.last_seen)
        old.hits = max(old.hits, person.hits)
        old.places.extend(person.places)
        old.also.update(person.also)
        if obs.track != old_track:
            self._took[old.person_id] = (obs.box, person.view)

    def _recover(self, seen, t, newly_placed=(), stood_up=None):
        """Depth back for a number made without it (design decision 2):
        - while uncertain (in a group or still waiting to settle): the one unseen
          candidate last measured within 1 m is that person, checked by ReID;
        - when an edge-entry track created without depth gets its first map place
          within 1 m of an unseen settled person gone > SHORT_GONE_S: re-associate
          as reappearing with depth does.
        Returns {retired: person}."""
        merged = {}
        if stood_up is None:
            stood_up = []
        here = {p.person_id for _, p in seen}
        for i, (obs, person) in enumerate(seen):
            if obs.point is None:
                continue
            if person.unplaced:
                person.unplaced = False
                group = next((g for g in self.groups if person.person_id in g.members), None)
                if group is not None:
                    pool = group.members
                elif person.waiting:
                    pool = person.waiting
                else:
                    continue
                near = sorted(((math.dist(obs.point, self.people[m].point), self.people[m])
                               for m in pool
                               if m not in here and m in self.people and self.people[m].point
                               and math.dist(obs.point, self.people[m].point) <= REAPPEAR_M),
                              key=lambda x: x[0])
                if not near or (len(near) > 1 and near[1][0] - near[0][0] < AMBIGUOUS_M):
                    continue
                old = near[0][1]
                person.waiting = ()
                self._merge_recovered(old, person, obs, t, stood_up, ask_reid=True)
                if group is not None:
                    group.members -= {person.person_id, old.person_id}
                    group.anchors.pop(old.person_id, None)
                    if len(group.members) < 2:
                        self.groups.remove(group)
                self._drop(person.person_id)
                merged[person.person_id] = old.person_id
                here.add(old.person_id)
                seen[i] = (obs, old)
                continue
            if (person.person_id not in newly_placed or person.waiting
                    or any(person.person_id in g.members for g in self.groups)):
                continue
            near = sorted(
                ((math.dist(obs.point, p.point), p) for p in self.people.values()
                 if p.person_id != person.person_id and p.person_id not in here
                 and self._settled(p) and p.point is not None
                 and p.last_seen < person.first_seen
                 and t - p.last_seen > SHORT_GONE_S
                 and math.dist(obs.point, p.point) <= REAPPEAR_M),
                key=lambda x: x[0],
            )
            if not near:
                continue
            old = near[0][1]
            rivals = [p for d, p in near[1:] if d - near[0][0] < AMBIGUOUS_M]
            self._merge_recovered(old, person, obs, t, stood_up, ask_reid=not rivals)
            if rivals:
                self._group([old, *rivals], t)
            self._drop(person.person_id)
            merged[person.person_id] = old.person_id
            here.add(old.person_id)
            seen[i] = (obs, old)
        return merged

    def _stayed(self, person, t):
        """Where this person stayed for the last STAY_S, or None."""
        places = [point for at, point in person.places if at >= t - STAY_S]
        if (person.point is None or not person.places
                or person.places[0][0] > t - STAY_S or len(places) < 2):
            return None  # Not watched long enough to tell.
        return person.point if all(math.dist(p, person.point) <= STAY_M for p in places) else None

    def _group(self, people, t):
        """The first of ``people`` may be any of the others: linked to each, now."""
        first = people[0].person_id
        links = {frozenset((first, p.person_id)): t for p in people[1:]
                 if p.person_id != first}
        members = {p.person_id for p in people}
        joined = [g for g in self.groups if g.members & members]
        anchors, refs = {}, {}
        for g in joined:
            if len(members | g.members) > MAX_GROUP_SIZE:
                continue
            members |= g.members
            anchors.update(g.anchors)
            refs.update(g.refs)
            for pair, at in g.links.items():
                links[pair] = max(at, links.get(pair, at))
            self.groups.remove(g)
        for person in people:
            stayed = self._stayed(person, t)
            if stayed is not None and person.person_id not in anchors:
                anchors[person.person_id] = stayed
            if person.person_id not in refs and person.track:
                refs[person.person_id] = (person.track, person.last_seen)
        self.groups.append(Group(members, t, anchors, links=links, refs=refs))

    def _unlink(self, t):
        """Links not renewed for LINK_S are committed; a group keeps only its members
        still linked and splits into the parts that are."""
        for group in list(self.groups):
            expired = [pair for pair, at in group.links.items() if t - at > LINK_S]
            if expired:
                verdict = self._verdict(group, set().union(*expired) & group.members, t)
                if verdict == 'wait':
                    continue
                if verdict == 'keep':
                    for pair in expired:
                        group.links[pair] = t
                    continue
            links = {pair: at for pair, at in group.links.items()
                     if t - at <= LINK_S and pair <= group.members}
            parts = _parts(links)
            if len(links) == len(group.links) and parts == [group.members]:
                continue
            self.groups.remove(group)
            for part in parts:
                self.groups.append(Group(
                    part, group.since, {m: a for m, a in group.anchors.items() if m in part},
                    links={pair: at for pair, at in links.items() if pair <= part},
                    refs={m: r for m, r in group.refs.items() if m in part}))

    def _verdict(self, group, members, t):
        """Before committing ``members`` of ``group``: 'commit', 'wait' for ReID, or
        'keep' them uncertain (one of them looks clearly unlike when first linked)."""
        if not self.reid:
            return 'commit'
        if group.check is None:
            requests = {}
            for member in sorted(members):
                ref, person = group.refs.get(member), self.people.get(member)
                if not ref or person is None or not person.track or person.last_seen <= ref[1]:
                    continue  # Nothing to compare: by place alone.
                request_id = uuid4().hex
                self._checks[request_id] = _WAITING
                requests[request_id] = member
                self._requests.append(dict(request_id=request_id, mode='check',
                                           a=dict(track=ref[0], at=ref[1]),
                                           b=dict(track=person.track, at=person.last_seen)))
            while len(self._checks) > 64:
                self._checks.pop(next(iter(self._checks)))
            if not requests:
                return 'commit'
            group.check = dict(requests=requests, since=t)
            return 'wait'
        answers = [self._checks.get(r) for r in group.check['requests']]
        if any(a is _WAITING for a in answers) and t - group.check['since'] <= REID_WAIT_S:
            return 'wait'
        for request_id in group.check['requests']:
            self._checks.pop(request_id, None)
        group.check = None
        unlike = any(a is not None and a is not _WAITING and a < REID_SPLIT for a in answers)
        return 'keep' if unlike else 'commit'

    def _merge(self, seen, t):
        """Two people this close in one frame may swap: uncertain, the link renewed."""
        for i, (a, pa) in enumerate(seen):
            for b, pb in seen[i + 1:]:
                if a.point and b.point:
                    close = math.dist(a.point, b.point) <= MERGE_M
                else:
                    close = bool(a.box and b.box) and _iou(a.box, b.box) >= MERGE_IOU
                if close and self._settled(pa) and self._settled(pb):
                    self._group([pa, pb], t)

    def _release(self, seen, t, view):
        """Clear a group once they parted and the one who stayed put is plain to see, or
        when for SOLO_S only one of them was seen and in one place."""
        here = {p.person_id: obs for obs, p in seen}
        for group in list(self.groups):
            visible = [here[m] for m in group.members if m in here]
            if any(a.point and b.point and math.dist(a.point, b.point) <= MERGE_M
                   for i, a in enumerate(visible) for b in visible[i + 1:]):
                continue  # Still together.
            for member, anchor in list(group.anchors.items()):
                near = [(obs, p) for obs, p in seen if p.person_id in group.members
                        and obs.point and math.dist(obs.point, anchor) <= RESOLVE_M]
                if len(near) != 1:
                    continue
                obs, holder = near[0]
                if holder.person_id != member:
                    self._swap(self.people[member], holder)
                group.members.discard(member)
                group.anchors.pop(member, None)
            if len(group.members) < 2 and group in self.groups:
                self.groups.remove(group)
            elif group in self.groups:
                self._alone(group, [(obs, p) for obs, p in seen
                                    if p.person_id in group.members], t, view)

    def _alone(self, group, members, t, view):
        """Only one of them seen, unseen for at most SHORT_GONE_S, near where that began
        (1 m, or the same view's box overlapping): after SOLO_S, no longer uncertain."""
        if len(members) != 1:
            if members or t - group.solo_last > SHORT_GONE_S:
                group.solo = None
            return
        obs, person = members[0]
        point, where_view, box = group.solo_where
        near = bool(obs.point and point and math.dist(obs.point, point) <= REAPPEAR_M)
        overlap = bool(obs.box and box and view == where_view and _iou(obs.box, box) > 0)
        if (group.solo != person.person_id or t - group.solo_last > SHORT_GONE_S
                or not (near or overlap)):
            group.solo, group.solo_since = person.person_id, t
            group.solo_where = (obs.point, view, obs.box)
        elif point is None and obs.point:
            group.solo_where = (obs.point, where_view, box)
        group.solo_last = t
        if t - group.solo_since >= SOLO_S:
            verdict = self._verdict(group, {group.solo}, t)
            if verdict == 'commit':
                self.groups.remove(group)
            elif verdict == 'keep':
                group.solo_since = t  # Clearly unlike when first linked: a minute more.

    def _swap(self, a, b):
        """The tracking had them the other way round: exchange what each was last seen as."""
        for name in ('track', 'point', 'point_at', 'box', 'view', 'last_seen', 'posture',
                     'places', 'also'):
            value = getattr(a, name)
            setattr(a, name, getattr(b, name))
            setattr(b, name, value)

    # ------------------------------------------------------------ forgetting

    def _forget(self, t):
        for person in list(self.people.values()):
            if t - person.last_seen >= FORGET_S:
                self._drop(person.person_id)
            elif not self._settled(person) and t - person.last_seen > SHORT_GONE_S:
                self._drop(person.person_id)  # A box for a moment: no one to remember.

    def _drop(self, person_id):
        self.people.pop(person_id, None)
        self._sent = {k: v for k, v in self._sent.items() if v != person_id}
        for group in list(self.groups):
            group.members.discard(person_id)
            group.anchors.pop(person_id, None)
            if len(group.members) < 2:
                self.groups.remove(group)
