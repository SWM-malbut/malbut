"""Tests for two-stage person track association."""

import numpy as np

from malbut_reid.models import BoundingBox, ImageDetection
from malbut_reid.tracker import bytetrack_tracker
from malbut_reid.tracker.bytetrack_tracker import ByteTrackTracker


def _detection(left: float, score: float) -> ImageDetection:
    return ImageDetection(
        BoundingBox(left, 10.0, left + 40.0, 110.0),
        score,
    )


def test_tracker_preserves_id_through_low_confidence_detection():
    tracker = ByteTrackTracker(
        high_threshold=0.5,
        low_threshold=0.1,
        match_iou_threshold=0.3,
        min_confirmed_hits=1,
    )
    first = tracker.update([_detection(10.0, 0.9)])
    second = tracker.update([_detection(12.0, 0.3)])
    assert first[0].track_id == 1
    assert second[0].track_id == 1


def test_low_confidence_detection_does_not_create_a_track():
    tracker = ByteTrackTracker(
        high_threshold=0.5,
        low_threshold=0.1,
        min_confirmed_hits=1,
    )
    assert tracker.update([_detection(10.0, 0.3)]) == []


def test_tentative_track_requires_multiple_hits():
    tracker = ByteTrackTracker(min_confirmed_hits=2)
    assert tracker.update([_detection(10.0, 0.9)]) == []
    confirmed = tracker.update([_detection(11.0, 0.9)])
    assert len(confirmed) == 1
    assert confirmed[0].track_id == 1
    assert confirmed[0].hits == 2


def test_low_confidence_cannot_confirm_an_unestablished_track():
    """Weak evidence may only continue a confirmed track across brief misses."""
    tracker = ByteTrackTracker(min_confirmed_hits=2)
    assert tracker.update([_detection(10.0, 0.9)]) == []
    assert tracker.update([_detection(11.0, 0.3)]) == []
    confirmed = tracker.update([_detection(11.0, 0.9)])
    assert len(confirmed) == 1
    assert tracker.update([_detection(12.0, 0.3)])[0].track_id == confirmed[0].track_id


def test_low_confidence_recovers_confirmed_track_after_brief_miss_only():
    """Confirmed tracks survive 1-2 missed frames with weak boxes, not 3+."""
    tracker = ByteTrackTracker(
        high_threshold=0.45,
        low_threshold=0.15,
        match_iou_threshold=0.3,
        max_missed_frames=5,
        min_confirmed_hits=2,
    )
    assert tracker.update([_detection(10.0, 0.9)]) == []
    confirmed = tracker.update([_detection(10.0, 0.9)])
    assert len(confirmed) == 1
    track_id = confirmed[0].track_id

    # Two missed frames followed by a low-confidence detection keep the track.
    assert tracker.update([]) == []
    assert tracker.update([]) == []
    recovered = tracker.update([_detection(10.0, 0.30)])
    assert len(recovered) == 1 and recovered[0].track_id == track_id

    # Three consecutive misses disallow weak resurrection.
    assert tracker.update([]) == []
    assert tracker.update([]) == []
    assert tracker.update([]) == []
    assert tracker.update([_detection(10.0, 0.30)]) == []


def test_expired_track_is_not_reused():
    tracker = ByteTrackTracker(
        max_missed_frames=1,
        min_confirmed_hits=1,
    )
    assert tracker.update([_detection(10.0, 0.9)])[0].track_id == 1
    tracker.update([])
    tracker.update([])
    assert tracker.update([_detection(10.0, 0.9)])[0].track_id == 2


def test_reidentification_restores_id_after_track_expires():
    tracker = ByteTrackTracker(
        max_missed_frames=1,
        min_confirmed_hits=1,
        reid_threshold=0.2,
    )
    feature = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    first = tracker.update([_detection(10.0, 0.9)], [feature])
    tracker.update([])
    tracker.update([])
    restored = tracker.update([_detection(300.0, 0.9)], [feature])
    assert first[0].track_id == 1
    assert restored[0].track_id == 1


def test_zero_inactive_limit_preserves_identity_for_process_lifetime():
    """A zero inactive limit must retain a retired identity indefinitely."""
    tracker = ByteTrackTracker(
        max_missed_frames=0,
        min_confirmed_hits=1,
        reid_threshold=0.2,
        reid_max_inactive_frames=0,
        feature_budget=30,
    )
    first_feature = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    tracker.update([_detection(10.0, 0.9)], [first_feature])
    tracker.update([])
    for _ in range(500):
        tracker.update([])

    restored = tracker.update(
        [_detection(300.0, 0.9)],
        [first_feature],
    )

    assert restored[0].track_id == 1


def test_reidentification_rejects_different_appearance():
    tracker = ByteTrackTracker(
        max_missed_frames=0,
        min_confirmed_hits=1,
        reid_threshold=0.2,
    )
    tracker.update(
        [_detection(10.0, 0.9)],
        [np.array([1.0, 0.0], dtype=np.float32)],
    )
    tracker.update([])
    different = tracker.update(
        [_detection(300.0, 0.9)],
        [np.array([0.0, 1.0], dtype=np.float32)],
    )
    assert different[0].track_id == 2


def test_appearance_association_handles_large_image_displacement():
    tracker = ByteTrackTracker(min_confirmed_hits=1)
    feature = np.array([0.5, 0.5], dtype=np.float32)
    first = tracker.update([_detection(10.0, 0.9)], [feature])
    moved = tracker.update([_detection(300.0, 0.9)], [feature])
    assert first[0].track_id == moved[0].track_id


def test_appearance_count_must_match_detections():
    tracker = ByteTrackTracker()
    try:
        tracker.update([_detection(10.0, 0.9)], [])
    except ValueError as error:
        assert 'count must match' in str(error)
    else:
        raise AssertionError('mismatched appearance features were accepted')


def test_tracker_requests_appearance_only_when_geometry_is_insufficient():
    tracker = ByteTrackTracker(min_confirmed_hits=1)
    first = _detection(10.0, 0.9)
    assert tracker.needs_appearance_features([first])

    feature = np.array([1.0, 0.0], dtype=np.float32)
    tracker.update([first], [feature])
    assert not tracker.needs_appearance_features([_detection(12.0, 0.9)])
    assert tracker.needs_appearance_features([_detection(300.0, 0.9)])
    assert tracker.unmatched_high_indices(
        [_detection(12.0, 0.9), _detection(300.0, 0.9)]
    ) == [1]


def test_retired_gallery_cap_bounds_crowd_memory():
    tracker = ByteTrackTracker(
        max_missed_frames=0, min_confirmed_hits=1, reid_max_retired_tracks=2,
    )
    for idx in range(5):
        feat = np.zeros(5, dtype=np.float32)
        feat[idx] = 1.0
        tracker.update([_detection(10.0 + idx * 80.0, 0.9)], [feat])
        tracker.update([])
    assert len(tracker._retired) == 2


def test_batched_matching_preserves_ties_across_batches(monkeypatch):
    """Preserve greedy tie-breaking even when tied rows span two batches."""
    detection = _detection(10.0, 0.9)
    tracks = [
        bytetrack_tracker._Track(i, detection.bbox, detection.score)
        for i in range(70)
    ]
    detections = [detection] * 8
    args = (tracks, list(range(70)), detections, list(range(8)), [None] * 8,
            1.0, 0.3, 0.65)

    actual = bytetrack_tracker._greedy_matches(*args)
    with monkeypatch.context() as scalar:
        scalar.setattr(bytetrack_tracker, '_BATCH_IOU_MIN_PAIRS', 10_000)
        expected = bytetrack_tracker._greedy_matches(*args)

    assert actual == expected
    assert actual[0] == [(69 - i, 7 - i) for i in range(8)]


def test_batched_tracker_matches_scalar_with_crowd_and_missed_detections(monkeypatch):
    """Keep IDs and confidence handling while new and missed tracks accumulate."""
    frames = []
    for frame in range(40):
        occluded = (frame // 4) % 10
        stable = [
            _detection(50.0 * i + frame * 1.25, 0.3 if i % 3 and frame % 4 == 0 else 0.9)
            for i in range(10) if i != occluded
        ]
        new = [
            _detection(600.0 + 48.0 * (10 * (frame % 16) + i), 0.9)
            for i in range(10)
        ]
        frames.append(stable + new if frame % 2 else new + stable)

    actual_tracker = ByteTrackTracker()
    scalar_tracker = ByteTrackTracker()
    actual = [actual_tracker.update(frame) for frame in frames]
    with monkeypatch.context() as scalar:
        scalar.setattr(bytetrack_tracker, '_BATCH_IOU_MIN_PAIRS', 100_000)
        expected = [scalar_tracker.update(frame) for frame in frames]

    assert actual == expected
    assert len(actual_tracker._tracks) > bytetrack_tracker._BATCH_IOU_TRACKS


def test_crowd_matching_keeps_appearance_association_when_present():
    """A feature match with no box overlap must still work in a crowd."""
    tracker = ByteTrackTracker(min_confirmed_hits=1)
    appearance = np.array([1.0, 0.0], dtype=np.float32)
    features = [appearance] + [None] * 7
    first_frame = [_detection(50.0 * i, 0.9) for i in range(8)]
    first_id = tracker.update(first_frame, features)[0].track_id
    second_frame = [_detection(500.0, 0.9)] + first_frame[1:]

    tracked = tracker.update(second_frame, features)

    assert [(item.track_id, item.detection) for item in tracked] == [
        (first_id + i, detection) for i, detection in enumerate(second_frame)
    ]
