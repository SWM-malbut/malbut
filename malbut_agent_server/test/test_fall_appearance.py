"""ReID descriptors for the person tracking's splits (SWM25-267 decision 10). A fake
encoder and decoder; unit tests, not a model check (that ran on the Jetson, 10-19)."""

import sys
import types

from malbut_agent_server.application.fall_appearance import (
    ENCODER_THREADS, EVERY_S, KEEP_S, PAIR_GAP_S, SEEN_FOR_S, SEEN_GAP_S, FallAppearance,
    _load_encoder,
)

BOX = (0.25, 0.5, 0.5, 1.0)


class Image:
    shape = (480, 640, 3)


def looks(*vectors):
    """An encoder answering the given vectors in turn; it records the pixel boxes."""
    calls = []

    def encode(image, boxes):
        calls.append(boxes)
        return [vectors[(len(calls) - 1) % len(vectors)]] * len(boxes)
    return encode, calls


def store(*vectors):
    encode, calls = looks(*vectors)
    return FallAppearance(encode=encode, decode=lambda jpeg: Image()), calls


def test_a_pair_of_looks_a_second_apart_every_five_seconds_in_pixels():
    seen, calls = store([1.0, 0.0])
    for at in (100.0 - SEEN_FOR_S, 100.0, 100.4, 100.0 + PAIR_GAP_S, 103.0, 100.0 + EVERY_S, 104.6,
               100.0 + EVERY_S + PAIR_GAP_S):
        seen.observe(at, b'jpeg', [('a', BOX)])
    assert calls[0] == [(160.0, 240.0, 320.0, 480.0)]
    assert [at for at, _, _ in seen._tracks['a']] == [100.0, 101.0, 105.0, 106.0]
    assert [first for _, _, first in seen._tracks['a']] == [True, False, True, False]


def test_two_against_two_the_last_pair_before_and_the_first_pair_after():
    seen, _ = store([1.0, 0.0], [0.8, 0.6], [0.0, 1.0], [0.6, 0.8])
    seen.see(99.5, ['old'])
    for at in (100.0, 101.0):  # The one who left: [1, 0] and [0.8, 0.6].
        seen.observe(at, b'jpeg', [('old', BOX)])
    seen.see(699.5, ['new'])
    seen.observe(700.0, b'jpeg', [('new', BOX)])
    assert not seen.ready(('new', 700.0))
    assert seen.compare(('old', 101.0), ('new', 700.0)) is None  # One look after: wait.
    seen.observe(701.0, b'jpeg', [('new', BOX)])  # [0, 1] and [0.6, 0.8].
    assert seen.ready(('new', 700.0))
    old, new = (0.9, 0.3), (0.3, 0.9)  # The two means, before normalizing.
    expected = (old[0] * new[0] + old[1] * new[1]) / (sum(x * x for x in old) ** 0.5) ** 2
    assert abs(seen.compare(('old', 101.0), ('new', 700.0)) - expected) < 1e-9


def test_a_wanted_pair_is_taken_at_once_not_on_the_five_second_round():
    """10-19 18:28: the pair from the track's first moments was too early for the
    comparison asked 2 s later, and the next pair came after the 3 s wait."""
    seen, _ = store([1.0, 0.0])
    late = FallAppearance(encode=looks([1.0, 0.0])[0], decode=lambda jpeg: Image())
    seen.see(99.5, ['b'])
    late.see(99.5, ['b'])
    for at in (100.0, 101.0):  # Its first pair (a sliver at the screen edge).
        seen.observe(at, b'jpeg', [('b', BOX)])
    asked = 102.2
    assert not seen.ready(('b', asked))
    for at in (100.0, 101.0):
        late.observe(at, b'jpeg', [('b', BOX)])
    seen.want('b', asked)
    for at in (102.4, 102.6, 102.8, 103.0, 103.2, 103.4, 103.6):
        seen.observe(at, b'jpeg', [('b', BOX)])
        late.observe(at, b'jpeg', [('b', BOX)])
    assert seen.ready(('b', asked)) and seen._wanted == {}  # Within 1.5 s of asking.
    assert not late.ready(('b', asked))  # On the round it would come at 105-106.


def test_a_track_gets_its_first_look_after_half_a_second_in_view():
    """11-17 on the robot: a detection flickering under new track numbers (220 new
    tracks in ten minutes) took a look each time; none of them lived to a pair."""
    seen, calls = store([1.0, 0.0])
    for number, at in enumerate((100.0, 100.25, 100.5, 100.75, 101.0, 101.25)):
        seen.observe(at, b'jpeg', [('flicker-%d' % number, BOX)])  # One frame each.
    seen.observe(102.0, b'jpeg', [('brief', BOX)])
    seen.observe(102.25, b'jpeg', [('brief', BOX)])  # Gone before half a second.
    assert calls == [] and seen._tracks == {}
    for at in (110.0, 110.25, 110.0 + SEEN_FOR_S, 111.0, 110.5 + PAIR_GAP_S):
        seen.observe(at, b'jpeg', [('stays', BOX)])
    assert [at for at, _, _ in seen._tracks['stays']] == [110.5, 111.5]
    assert seen.ready(('stays', 110.0))


def test_time_in_view_counts_anew_after_a_break_and_a_waiting_comparison_does_not_skip_it():
    seen, calls = store([1.0, 0.0])
    seen.observe(100.0, b'jpeg', [('a', BOX)])
    seen.want('a', 100.0)  # The Agent asks about it at once: still half a second first.
    seen.observe(100.25, b'jpeg', [('a', BOX)])
    seen.observe(100.3 + SEEN_GAP_S, b'jpeg', [('a', BOX)])  # Unseen for over a second.
    assert calls == []
    seen.observe(100.6 + SEEN_GAP_S, b'jpeg', [('a', BOX)])  # 0.3 s since it came back.
    assert calls == []
    seen.observe(100.8 + SEEN_GAP_S, b'jpeg', [('a', BOX)])
    assert len(calls) == 1
    seen.see(200.0, ['b'])
    seen.see(200.6, [])  # A missed frame or two keeps the count (the same track number).
    seen.observe(200.75, b'jpeg', [('b', BOX)])
    assert len(calls) == 2


def test_without_the_encoder_or_model_the_answer_is_none():
    def missing(path):
        raise ImportError('malbut_reid')
    seen = FallAppearance(loader=missing)
    seen.observe(100.0, b'jpeg', [('a', BOX)])
    assert not seen.available and seen.compare(('a', 100.0), ('a', 100.0)) is None


def test_the_encoder_runs_on_the_cpu_with_opencv(monkeypatch):
    """10-19: "auto" took TensorRT on the robot (1.3-1.5 GB more); 0.62 was set on the CPU."""
    made = {}

    class Encoder:
        def __init__(self, path, **options):
            made.update(path=path, **options)

        def encode(self, image, detections):
            return [None] * len(detections)

    modules = {name: types.ModuleType(name) for name in (
        'malbut_reid', 'malbut_reid.models', 'malbut_reid.reid', 'malbut_reid.reid.osnet_encoder')}
    modules['malbut_reid.models'].BoundingBox = lambda *box: box
    modules['malbut_reid.models'].ImageDetection = lambda box, score: (box, score)
    modules['malbut_reid.reid.osnet_encoder'].OsNetPersonEncoder = Encoder
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    threads = []
    encode = _load_encoder('model.onnx', set_threads=threads.append)
    assert made == dict(path='model.onnx', dnn_target='cpu', inference_backend='opencv')
    assert threads == [ENCODER_THREADS] and ENCODER_THREADS == 2  # 11-17: 6 cost 184 ms a look.
    assert encode(Image(), [(0, 0, 10, 20)]) == [None]


def test_a_broken_frame_loses_a_look_never_the_fall_check():
    def broken(jpeg):
        raise ValueError('not a jpeg')
    encode, calls = looks([1.0, 0.0])
    seen = FallAppearance(encode=encode, decode=broken)
    seen.see(99.5, ['a'])
    seen.observe(100.0, b'jpeg', [('a', BOX)])
    assert seen.failures == 1 and calls == []


def test_people_unseen_for_30_minutes_are_dropped():
    seen, _ = store([1.0, 0.0])
    seen.see(99.5, ['a'])
    for at in (100.0, 101.0):
        seen.observe(at, b'jpeg', [('a', BOX)])
    seen.see(101.5 + KEEP_S, ['b'])
    seen.observe(102.0 + KEEP_S, b'jpeg', [('b', BOX)])
    assert 'a' not in seen._tracks


def test_check_mode_compares_earliest_and_latest_pairs_beyond_60_seconds():
    """Group verdict checks run 60+ s after linking and pass b=(track, last_seen)."""
    # First pair at t=100.5..101.5 has [1, 0]; all later pairs have [0, 1].
    vectors = ([1.0, 0.0], [1.0, 0.0]) + ([0.0, 1.0],) * 40
    seen, _ = store(*vectors)
    seen.observe(100.0, b'jpeg', [('a', BOX)])
    # Linked at t=100.2, right before the track finishes its very first pair at 101.5.
    linked_at = 100.2
    t = 100.5
    while t <= 195.0:
        seen.observe(t, b'jpeg', [('a', BOX)])
        seen.observe(t + PAIR_GAP_S, b'jpeg', [('a', BOX)])
        t += EVERY_S
    # After 95 s (> PER_TRACK rolling looks), check mode still finds the pinned first pair
    # and compares it against the latest pair before last_seen.
    last_seen = 196.0
    assert seen.ready(('a', last_seen), mode='check')
    sim = seen.compare(('a', linked_at), ('a', last_seen), mode='check')
    assert sim is not None and abs(sim - 0.0) < 1e-9
    # Reappear mode on the same pair would fail because no pair starts at/after last_seen.
    assert seen.compare(('a', linked_at), ('a', last_seen), mode='reappear') is None

    # A single pair on the same track is never trivially compared against itself.
    solo, _ = store([1.0, 0.0])
    solo.see(99.5, ['only'])
    solo.observe(100.0, b'jpeg', [('only', BOX)])
    solo.observe(101.0, b'jpeg', [('only', BOX)])
    assert solo.compare(('only', 100.0), ('only', 101.0), mode='check') is None


def test_disabled_appearance_skips_loader_and_crowd_observe_caps_tracks():
    loaded = []
    disabled = FallAppearance(loader=lambda path: loaded.append(path), enabled=False)
    disabled.see(99.5, ['a'])
    disabled.observe(100.0, b'jpeg', [('a', BOX)])
    assert not disabled.available and loaded == []
    assert disabled.compare(('a', 100.0), ('a', 101.0)) is None

    encode, calls = looks([1.0, 0.0])
    capped = FallAppearance(
        encode=encode, decode=lambda _jpeg: Image(),
        max_tracks_per_observe=2, min_box_area=0.02,
    )
    people = [
        ('tiny', (0.0, 0.0, 0.05, 0.05)),       # area 0.0025 < 0.02 -> skipped
        ('small', (0.0, 0.0, 0.2, 0.2)),        # area 0.04
        ('medium', (0.0, 0.0, 0.3, 0.3)),       # area 0.09
        ('large', (0.0, 0.0, 0.5, 0.5)),        # area 0.25
    ]
    capped.see(99.5, [t for t, _ in people])
    capped.observe(100.0, b'jpeg', people)
    assert len(calls) == 1 and len(calls[0]) == 2
    assert set(capped._tracks) == {'large', 'medium'}
