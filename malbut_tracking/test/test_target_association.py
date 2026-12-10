"""Unit tests for automatic person acquisition and continuous association."""

from malbut_tracking.geometry import Point2D, distance
from malbut_tracking.target_association import (
    TargetCandidate,
    fuse_camera_bearing_with_lidar_range,
    select_target_candidate,
)


def _candidate(index, x, confidence, track_id):
    return TargetCandidate(
        source_index=index,
        position=Point2D(x, 0.0),
        confidence=confidence,
        observed_track_id=track_id,
    )


def test_first_observation_uses_highest_confidence_person():
    """Automatic acquisition should choose the clearest visible person."""
    selected = select_target_candidate(
        [_candidate(0, 1.0, 0.55, '4'), _candidate(1, 2.0, 0.85, '9')],
        predicted_position=None,
    )
    assert selected is not None
    assert selected.observed_track_id == '9'


def test_id_change_continues_nearest_predicted_person():
    """A nearby observation remains selected even when its ID changes."""
    selected = select_target_candidate(
        [_candidate(0, 2.2, 0.70, '12'), _candidate(1, 4.0, 0.95, '3')],
        predicted_position=Point2D(2.0, 0.0),
    )
    assert selected is not None
    assert selected.observed_track_id == '12'


def test_visible_camera_person_is_not_rejected_by_stale_prediction():
    """A visible person remains authoritative despite a large map jump."""
    selected = select_target_candidate(
        [_candidate(0, 5.0, 0.99, '7')],
        predicted_position=Point2D(1.0, 0.0),
    )
    assert selected is not None
    assert selected.observed_track_id == '7'


def test_stale_id_cannot_override_nearest_current_camera_person():
    """Detector IDs are diagnostic; map continuity owns visible selection."""
    selected = select_target_candidate(
        [
            _candidate(0, 5.0, 0.99, 'person-7'),
            _candidate(1, 1.1, 0.80, 'person-8'),
        ],
        predicted_position=Point2D(1.0, 0.0),
    )
    assert selected is not None
    assert selected.observed_track_id == 'person-8'


def test_existing_id_survives_crossing_before_an_unambiguous_reacquisition():
    """The closest adjacent box cannot steal an established target."""
    current = _candidate(1, 1.25, 0.85, 'old')
    crossing = _candidate(0, 1.01, 0.99, 'other')
    prediction = Point2D(1.0, 0.0)
    assert select_target_candidate(
        [crossing, current], prediction, preferred_track_id='old', maximum_residual_m=0.40,
    ) == current
    assert select_target_candidate(
        [crossing, _candidate(2, 0.9, 0.95, 'third')], prediction,
        preferred_track_id='old', maximum_residual_m=0.40,
    ) is None


def test_id_change_still_selects_the_nearest_visible_camera_person():
    """A stale Re-ID value cannot suppress a current camera observation."""
    selected = select_target_candidate(
        [_candidate(0, 5.0, 0.99, 'person-8')],
        predicted_position=Point2D(1.0, 0.0),
    )
    assert selected is not None
    assert selected.observed_track_id == 'person-8'


def test_camera_lidar_fusion_uses_camera_bearing_and_lidar_range():
    """Identity bearing and metric range should form one target position."""
    fused = fuse_camera_bearing_with_lidar_range(
        Point2D(0.0, 0.0),
        Point2D(2.0, 0.2),
        Point2D(2.5, 0.35),
        maximum_lateral_error_m=0.20,
        maximum_range_error_m=1.0,
    )
    assert fused is not None
    assert abs(distance(fused, Point2D(0.0, 0.0)) - 2.5249) < 1e-3
    assert abs(fused.y / fused.x - 0.1) < 1e-6


def test_camera_lidar_fusion_rejects_a_neighboring_obstacle():
    """A range-compatible object off the person's camera ray is not fused."""
    assert fuse_camera_bearing_with_lidar_range(
        Point2D(0.0, 0.0),
        Point2D(2.0, 0.0),
        Point2D(2.0, 0.8),
        maximum_lateral_error_m=0.30,
        maximum_range_error_m=1.0,
    ) is None


def test_visible_acquisition_keeps_confidence_and_requires_a_plausible_id_change():
    """First acquisition is confident; continuity keeps an existing plausible ID."""
    acquired = select_target_candidate(
        [_candidate(0, 1.2, 0.60, 'near'), _candidate(1, 3.8, 0.95, 'far')],
        predicted_position=None,
    )
    assert acquired is not None and acquired.observed_track_id == 'far'

    kept = select_target_candidate(
        [_candidate(0, 2.05, 0.95, 'passerby'), _candidate(1, 2.25, 0.70, 'locked')],
        predicted_position=Point2D(2.0, 0.0),
        preferred_track_id='locked',
        maximum_residual_m=0.50,
    )
    assert kept is not None and kept.observed_track_id == 'locked'

    # A stale track far away still loses to a close continuous detection.
    continuous = select_target_candidate(
        [_candidate(0, 5.0, 0.99, 'locked'), _candidate(1, 1.1, 0.80, 'new')],
        predicted_position=Point2D(1.0, 0.0),
        preferred_track_id='locked',
        maximum_residual_m=0.50,
    )
    assert continuous is not None and continuous.observed_track_id == 'new'


def test_expired_prediction_reacquires_near_fallback_reference_without_lockout():
    """Without Re-ID, a new ID near the last known pose must still reacquire."""
    reappeared = _candidate(0, 2.3, 0.85, 'new-id')
    distant = _candidate(1, 6.5, 0.95, 'stranger')
    selected = select_target_candidate(
        [reappeared, distant],
        predicted_position=None,
        preferred_track_id='old-id',
        fallback_reference=Point2D(2.0, 0.0),
        fallback_maximum_residual_m=2.0,
    )
    assert selected == reappeared

    # A distant stranger outside the fallback radius is still rejected.
    rejected = select_target_candidate(
        [distant],
        predicted_position=None,
        preferred_track_id='old-id',
        fallback_reference=Point2D(2.0, 0.0),
        fallback_maximum_residual_m=2.0,
    )
    assert rejected is None


def test_sole_bearing_candidate_can_bridge_id_switch_but_crowd_bearing_cannot():
    """A lone person's ray may bridge brief depth loss; crowded rays may not."""
    ray_candidate = TargetCandidate(
        source_index=0,
        position=Point2D(3.0, 0.0),
        confidence=0.85,
        observed_track_id='new-id',
        ray_origin=Point2D(0.0, 0.0),
    )
    selected = select_target_candidate(
        [ray_candidate],
        predicted_position=Point2D(2.0, 0.1),
        preferred_track_id='old-id',
        maximum_residual_m=0.85,
    )
    assert selected == ray_candidate

    other = _candidate(1, 5.0, 0.90, 'other')
    ambiguous = select_target_candidate(
        [ray_candidate, other],
        predicted_position=Point2D(2.0, 0.1),
        preferred_track_id='old-id',
        maximum_residual_m=0.85,
    )
    assert ambiguous is None
