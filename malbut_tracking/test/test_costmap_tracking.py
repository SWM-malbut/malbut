"""Tests for map geometry and statistically gated obstacle tracking."""

from dataclasses import replace
import math
import random

import pytest

from malbut_tracking.costmap_tracking import (
    CostmapGrid,
    ObstacleCluster,
    ObstacleTargetTracker,
    _gated_global_assignment,
    _split_gated_assignment,
)
from malbut_tracking.geometry import Point2D


def _grid(lethal_cells, other_costs=None, stamp=1.0):
    width = 40
    height = 30
    costs = [0] * (width * height)
    for cell_x, cell_y in lethal_cells:
        costs[cell_y * width + cell_x] = 254
    for cell_x, cell_y, value in other_costs or []:
        costs[cell_y * width + cell_x] = value
    return CostmapGrid(
        frame_id='map',
        stamp_seconds=stamp,
        resolution=0.1,
        width=width,
        height=height,
        origin=Point2D(0.0, 0.0),
        origin_yaw=0.0,
        costs=tuple(costs),
    )


def test_split_assignment_keeps_competing_pairs_and_isolates_blocked_observations():
    costs = [[1.0, 2.0, 99.0, 99.0, 99.0],
             [1.1, 8.0, 99.0, 99.0, 99.0],
             [99.0, 99.0, 0.5, 99.0, 99.0],
             [99.0, 99.0, 99.0, 99.0, 99.0]]
    # The first two tracks compete for the first cluster: independent nearest
    # neighbor would assign it twice. Splitting still solves them together.
    assert _split_gated_assignment(costs, 5.0) == [(0, 1), (1, 0), (2, 2)]


def test_split_assignment_agrees_with_full_solver_on_sparse_rectangular_costs():
    rng = random.Random(222)
    for rows, columns in ((1, 8), (8, 1), (4, 7), (7, 4), (12, 12)):
        for _ in range(40):
            costs = [[rng.random() * 20.0 for _ in range(columns)] for _ in range(rows)]
            assert _split_gated_assignment(costs, 3.0) == _gated_global_assignment(costs, 3.0)


def _tracker(**overrides):
    parameters = {
        'process_variance': 0.5,
        'measurement_variance': 0.01,
        'mahalanobis_gate': 9.21,
        'confirmation_hits': 3,
        'maximum_missed_updates': 3,
        'maximum_coast_time_s': 3.0,
        'camera_label_gate_m': 0.5,
        'camera_rebind_margin_m': 0.15,
    }
    parameters.update(overrides)
    return ObstacleTargetTracker(**parameters)


def _step(tracker, cells, stamp):
    measurements = [
        ObstacleCluster(
            Point2D(cell_x * 0.1 + 0.05, cell_y * 0.1 + 0.05),
            1,
            0.1,
        )
        for cell_x, cell_y in sorted(cells)
    ]
    return tracker.update(measurements, stamp)


def test_camera_label_gate_rejects_nearby_unrelated_obstacle():
    """Nearby furniture cannot steal a visible camera person's label."""
    tracker = _tracker(confirmation_hits=1, camera_label_gate_m=0.40)
    _step(tracker, {(10, 10)}, 1.0)
    target = tracker.bind('person', Point2D(1.50, 1.05), 'detector-1')
    assert target is None
    assert tracker.target is None


def test_person_label_requires_confirmed_repeated_lidar_track():
    """A one-frame LiDAR artifact may be labeled but never drive motion."""
    tracker = _tracker()
    _step(tracker, {(5, 5)}, 1.0)
    target = tracker.bind('person', Point2D(0.55, 0.55), 'detector-4')
    assert target is not None
    assert not target.track.confirmed
    _step(tracker, {(6, 5)}, 2.0)
    observed = _step(tracker, {(7, 5)}, 3.0)
    assert observed is not None
    assert observed.track.confirmed
    assert observed.track.track_id == target.track.track_id


def test_label_coasts_through_short_occlusion_then_reacquires():
    """Prediction preserves identity while measurements briefly disappear."""
    tracker = _tracker(confirmation_hits=2)
    _step(tracker, {(5, 5)}, 1.0)
    _step(tracker, {(7, 5)}, 2.0)
    target = tracker.bind('person', Point2D(0.75, 0.55), 'detector-2')
    assert target is not None and target.track.confirmed
    assert _step(tracker, set(), 3.0) is None
    coasting = tracker.target
    assert coasting is not None
    assert coasting.track.misses == 1
    reacquired = _step(tracker, {(11, 5)}, 4.0)
    assert reacquired is not None
    assert reacquired.track.track_id == target.track.track_id
    assert reacquired.track.misses == 0


@pytest.mark.parametrize("case", ["one", "ambiguous", "stationary", "opposite", "expired"])
def test_handoff_when_only_the_other_leg_is_seen(case):
    tracker = _tracker(camera_label_gate_m=0.4)

    def clusters(t, include_first):
        def at(x, y):
            return ObstacleCluster(Point2D(x, y), 3, 0.08)
        x = 1.0 + 0.4 * t
        other_x = {"stationary": 1.4, "opposite": 1.8 - 0.4 * t}.get(case, x)
        items = [at(other_x, 0.15)]
        if include_first:
            items.append(at(x, -0.15))
        if case == "ambiguous":
            items.append(at(x + 0.20, 0.10))
        return items

    for i in range(11):
        tracker.update(clusters(i / 10, True), 1 + i / 10)
    original = tracker.bind("person", Point2D(1.4, -0.15), "camera-id")
    t = 1.8 if case == "expired" else 1.1
    assert tracker.update(clusters(t, False), 1 + t) is None
    rebound = tracker.handoff_walking_target(1 + t, 0.6, 0.1)
    if case == "one":
        assert rebound.label == original.label and rebound.detector_track_id == "camera-id"
        assert rebound.track.track_id != original.track.track_id
        for i in range(12, 18):
            continued = tracker.update(clusters(i / 10, False), 1 + i / 10)
            assert continued.track.track_id == rebound.track.track_id
    else:
        assert rebound is None
        assert tracker.target.track.track_id == original.track.track_id


def test_two_crossing_obstacles_keep_motion_consistent_identities():
    """Hungarian assignment and velocity prediction prevent nearest swaps."""
    tracker = _tracker(
        confirmation_hits=2,
        measurement_variance=0.0025,
        process_variance=0.2,
    )
    _step(tracker, {(5, 5), (25, 5)}, 1.0)
    _step(tracker, {(9, 5), (21, 5)}, 2.0)
    target = tracker.bind('person', Point2D(0.95, 0.55), 'detector-8')
    assert target is not None
    target_id = target.track.track_id
    _step(tracker, {(13, 5), (17, 5)}, 3.0)
    observed = _step(tracker, {(17, 5), (13, 5)}, 4.0)
    assert observed is not None
    assert observed.track.track_id == target_id
    assert observed.track.position.x > 1.5
    assert observed.track.velocity.x > 0.0


def test_tracker_never_jumps_to_distant_unrelated_obstacle():
    """A gated track coasts instead of transferring its person label."""
    tracker = _tracker(confirmation_hits=1)
    _step(tracker, {(5, 5)}, 1.0)
    target = tracker.bind('person', Point2D(0.55, 0.55), 'detector-1')
    assert target is not None
    assert _step(tracker, {(35, 25)}, 2.0) is None
    assert tracker.target is not None
    assert tracker.target.track.track_id == target.track.track_id
    assert tracker.target.track.misses == 1


def test_camera_rebinds_label_when_person_enters_a_new_lidar_track():
    """A far camera target may gain precise LiDAR tracking when nearer."""
    tracker = _tracker(confirmation_hits=1)
    _step(tracker, {(5, 5)}, 1.0)
    first = tracker.bind('person', Point2D(0.55, 0.55), 'detector-1')
    assert first is not None
    _step(tracker, {(5, 5), (25, 5)}, 2.0)
    rebound = tracker.bind('person', Point2D(2.55, 0.55), 'detector-1')
    assert rebound is not None
    assert rebound.track.track_id != first.track.track_id
    assert rebound.track.position.x == pytest.approx(2.55)


def test_camera_hysteresis_prevents_noisy_nearby_label_swap():
    """A marginally closer obstacle cannot steal a stable person label."""
    tracker = _tracker(confirmation_hits=1)
    _step(tracker, {(10, 10), (13, 10)}, 1.0)
    first = tracker.bind('person', Point2D(1.08, 1.05), 'detector-1')
    assert first is not None
    first_id = first.track.track_id

    _step(tracker, {(10, 10), (13, 10)}, 2.0)
    retained = tracker.bind('person', Point2D(1.20, 1.05), 'detector-1')
    assert retained is not None
    assert retained.track.track_id == first_id


def test_camera_corrects_label_to_clearly_better_observed_track():
    """Fresh RGB-D corrects a label that drifted onto nearby geometry."""
    tracker = _tracker(confirmation_hits=1)
    _step(tracker, {(10, 10), (15, 10)}, 1.0)
    first = tracker.bind('person', Point2D(1.05, 1.05), 'detector-1')
    assert first is not None

    _step(tracker, {(10, 10), (15, 10)}, 2.0)
    corrected = tracker.bind('person', Point2D(1.52, 1.05), 'detector-1')
    assert corrected is not None
    assert corrected.track.track_id != first.track.track_id
    assert corrected.track.position.x == pytest.approx(1.55)


@pytest.mark.parametrize('same_id', [True, False])
def test_camera_during_one_missing_scan_keeps_only_the_same_identity(same_id):
    tracker = _tracker(confirmation_hits=2)
    _step(tracker, {(5, 5)}, 1.0)
    _step(tracker, {(5, 5)}, 1.1)
    point = Point2D(0.55, 0.55)
    original = tracker.bind('person', point, 'id-1')
    assert _step(tracker, set(), 1.2) is None
    assert tracker.bind('person', point, 'id-1' if same_id else 'id-2') is None
    measured = _step(tracker, {(5, 5)}, 1.3)
    if same_id:
        assert measured.track.track_id == original.track.track_id
        assert measured.track.misses == 0
    else:
        assert measured is None and tracker.target is None


def test_visible_camera_clears_inconsistent_unobserved_lidar_label():
    """A stale obstacle cannot remain the person while RGB-D sees elsewhere."""
    tracker = _tracker(confirmation_hits=1)
    _step(tracker, {(5, 5)}, 1.0)
    selected = tracker.bind('person', Point2D(0.55, 0.55), 'detector-1')
    assert selected is not None

    _step(tracker, set(), 2.0)
    assert tracker.bind(
        'person', Point2D(2.0, 2.0), 'detector-1'
    ) is None
    assert tracker.target is None


def test_camera_negative_evidence_can_bind_one_confirmed_moving_track():
    """Only an observed confirmed track may receive a recovery label."""
    tracker = _tracker(confirmation_hits=2)
    _step(tracker, {(5, 5)}, 1.0)
    _step(tracker, {(7, 5)}, 2.0)
    moving_track = tracker.tracks[0]

    rebound = tracker.bind_observed_track(
        'person',
        moving_track.track_id,
        'detector-2',
    )

    assert rebound is not None
    assert rebound.track.track_id == moving_track.track_id


def test_camera_negative_evidence_rejects_unconfirmed_track():
    """One LiDAR artifact cannot inherit the semantic person label."""
    tracker = _tracker(confirmation_hits=2)
    _step(tracker, {(5, 5)}, 1.0)

    assert tracker.bind_observed_track(
        'person',
        tracker.tracks[0].track_id,
        'detector-2',
    ) is None


def test_prediction_validity_uses_measurement_time_and_excludes_expired_snapshot():
    tracker = _tracker(confirmation_hits=1, maximum_missed_updates=2)
    _step(tracker, {(5, 5)}, 1.0)
    target = tracker.bind('person', Point2D(0.55, 0.55), 'detector-1')
    assert target is not None
    assert tracker.target_prediction_valid_until == 4.0
    _step(tracker, set(), 1.1)
    _step(tracker, set(), 1.2)
    assert tracker.target.track.stamp_seconds == 1.2
    assert tracker.target_prediction_valid_until == 4.0
    _step(tracker, set(), 1.3)
    assert tracker.target is None
    assert tracker.predict_target(1.3, 0.6) is not None
    assert tracker.target_prediction_valid_until is None


def test_rotated_costmap_coordinates_preserve_world_position():
    """Grid origins with yaw must convert cell centers in the map frame."""
    costs = [0] * 4
    costs[0] = 254
    grid = CostmapGrid(
        frame_id='map',
        stamp_seconds=1.0,
        resolution=1.0,
        width=2,
        height=2,
        origin=Point2D(2.0, 3.0),
        origin_yaw=math.pi / 2.0,
        costs=tuple(costs),
    )
    center = grid.cell_center(0, 0)
    assert center.x == pytest.approx(1.5)
    assert center.y == pytest.approx(3.5)
    assert grid.world_to_cell(center) == (0, 0)


@pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize('field', [
    'resolution', 'stamp_seconds', 'origin_x', 'origin_y', 'origin_yaw',
])
def test_nonfinite_grid_metadata_is_rejected_before_caching(field, value):
    """Malformed maps cannot reach floor/trigonometry in later sensor callbacks."""
    grid = _grid(set())
    if field == 'origin_x':
        grid = replace(grid, origin=Point2D(value, 0.0))
    elif field == 'origin_y':
        grid = replace(grid, origin=Point2D(0.0, value))
    else:
        grid = replace(grid, **{field: value})
    with pytest.raises(ValueError, match='finite'):
        grid.validate()


def test_finite_zero_stamp_and_origin_preserve_unknown_costs():
    """Validation permits normal zero metadata and both map unknown encodings."""
    grid = replace(_grid(set(), stamp=0.0), width=2, height=1, costs=(-1, 255))
    grid.validate()
    assert grid.world_to_cell(Point2D(0.05, 0.05)) == (0, 0)
    assert (grid.cost(0, 0), grid.cost(1, 0)) == (-1, 255)
