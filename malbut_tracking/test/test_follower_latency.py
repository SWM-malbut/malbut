"""Guard non-blocking TF and sensor-time freshness without robot commands."""

import time
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

from geometry_msgs.msg import PoseStamped, TransformStamped
from malbut_interfaces.action import FollowPerson
from malbut_interfaces.msg import LidarCluster, LidarClusterArray
import pytest
import rclpy
from rclpy.context import Context
from std_msgs.msg import String
from tf2_ros import Buffer, TransformException
from vision_msgs.msg import Detection3D, Detection3DArray, ObjectHypothesisWithPose

from malbut_tracking.costmap_tracking import ObstacleCluster, ObstacleTargetTracker
from malbut_tracking.geometry import Point2D
from malbut_tracking.person_follower_node import FollowState, PersonFollowerNode


def test_blank_map_state_only_resets_tracks_when_map_source_changes():
    follower = SimpleNamespace(
        _map_source=('amcl', 'home.yaml'), _local_only=False,
        _obstacle_tracker=Mock(), _last_lidar_input_stamp_s=4.0,
        _latest_global_costmap=object(),
    )
    receive = PersonFollowerNode._on_localization_state
    receive(follower, String(data='{"source":"amcl","map":"home.yaml","ready":true}'))
    follower._obstacle_tracker.reset.assert_not_called()
    receive(follower, String(data='{"source":"amcl","map":"blank.yaml","local_only":true}'))
    assert follower._local_only
    assert follower._last_lidar_input_stamp_s is None
    assert follower._latest_global_costmap is None
    follower._obstacle_tracker.reset.assert_called_once()
    receive(follower, String(data='{"source":"slam","map":null,"local_only":false}'))
    assert not follower._local_only
    assert follower._obstacle_tracker.reset.call_count == 2


def _follower():
    parameters = {
        'minimum_confidence': 0.2,
        'acquisition_minimum_confidence': 0.45,
        'camera_label_gate_m': 0.4,
        'camera_negative_evidence_frames': 2,
        'camera_reassociation_gate_m': 0.85,
        'maximum_person_speed_mps': 2.0,
        'lidar_reassociation_max_distance_m': 1.5,
        'prediction_horizon_s': 0.4,
        'observation_loss_debounce_s': 0.75,
        'visible_target_forget_s': 3.0,
        'bearing_unknown_hold_s': 1.0,
        'retreat_abort_cooldown_s': 2.0,
        'sensor_transform_queue_timeout_s': 0.30,
        'camera_lidar_fusion_freshness_s': 0.40,
        'camera_lidar_extent_padding_m': 0.15,
        'camera_lidar_range_gate_m': 1.0,
        'dynamic_rebind_minimum_speed_mps': 0.1,
        'lidar_candidate_gate_m': 0.7,
    }
    follower = SimpleNamespace(
        _global_frame='map', _odometry_frame='odom', _robot_frame='base',
        _target_mode=FollowPerson.Goal.VISIBLE_PERSON,
        _state=FollowState.TRACKING,
        _target_person_id='', _detector_track_id=None,
        _active_goal=object(), _last_camera_source_stamp_ns=None,
        _last_camera_frame_s=3.0, _detection_transform_pending=False,
        _now_seconds=Mock(return_value=20.0),
        _camera_estimator=SimpleNamespace(estimate=None, predict=Mock(return_value=None)),
        _last_lidar_input_stamp_s=None, _pending_camera_identity=None,
        _last_camera_seen_s=None, _obstacle_tracker=SimpleNamespace(target=None),
        _warn_periodically=Mock(), _accept_map_target=Mock(),
        _apply_tracking_motion=Mock(),
        get_parameter=lambda name: SimpleNamespace(value=parameters[name]),
    )
    for name in ('_target_in_global_frame', '_observation_is_current'):
        setattr(follower, name, MethodType(getattr(PersonFollowerNode, name), follower))
    return follower


def _detections(count=1, stamp_s=20):
    message = Detection3DArray()
    message.header.frame_id = 'camera'
    message.header.stamp.sec = stamp_s
    for index in range(count):
        detection = Detection3D()
        detection.id = str(index)
        detection.bbox.center.position.x = 1.0 + index / 10
        hypothesis = ObjectHypothesisWithPose()
        hypothesis.hypothesis.class_id = 'person'
        hypothesis.hypothesis.score = 0.9
        detection.results.append(hypothesis)
        message.detections.append(detection)
    return message


def _receiving_follower():
    """Run actual acceptance and loss policy with inert motion and publishers."""
    follower = _follower()
    for name in ('_select_target_observation', '_message_stamp_nanoseconds',
                 '_accept_map_target', '_arm_loss_timer', '_check_visible_target_loss'):
        setattr(follower, name, MethodType(getattr(PersonFollowerNode, name), follower))
    follower._pending_detection = None
    follower._pending_detection_received_s = None
    follower._pending_detection_timer = Mock()
    follower._is_bearing_only = Mock(return_value=False)
    follower._robot_pose = Mock(return_value=(Point2D(0.0, 0.0), 0.0))
    follower._camera_lidar_fusion = Mock(return_value=None)
    follower._camera_estimator.update = Mock(
        return_value=SimpleNamespace(velocity=Point2D(0.0, 0.0)))
    follower._obstacle_tracker = SimpleNamespace(
        target=None, target_prediction_valid_until=None, bind=Mock(return_value=None))
    follower._observed_track_id = 'person-1'
    follower._state = FollowState.TRACKING
    follower._settings = SimpleNamespace(observation_loss_debounce_s=0.75)
    follower._last_target_received_s = None
    follower._last_target_height = 0.0
    follower._loss_timer = Mock()
    follower._make_target_pose = Mock()
    follower._target_pose_publisher = Mock()
    follower._path_planner = Mock()
    follower._nav2 = SimpleNamespace(mode=None, cancel=Mock())
    follower._visible_target_missing_since_s = None
    follower._reset_recovery = Mock(side_effect=lambda: setattr(
        follower, '_visible_target_missing_since_s', None))
    follower._set_state = lambda state: setattr(follower, '_state', state)
    follower._publish_track_markers = Mock()
    follower._publish_feedback = Mock()
    follower._begin_loss_recovery = Mock(
        side_effect=lambda _now: follower._set_state(FollowState.RECOVERING))
    return follower


def _map_detection_at(stamp_s):
    message = _detections()
    message.header.frame_id = 'map'
    stamp_ns = round(stamp_s * 1_000_000_000)
    message.header.stamp.sec, message.header.stamp.nanosec = divmod(stamp_ns, 1_000_000_000)
    return message


def test_missing_range_preserves_the_last_metric_pose():
    """A current RGB observation may steer alignment, never the metric estimate."""
    follower = _receiving_follower()
    follower._accept_camera_bearing = MethodType(
        PersonFollowerNode._accept_camera_bearing, follower,
    )
    follower._reset_tracking_plan_cadence = Mock()
    follower._cancel_tracking_retry = Mock()
    follower._record_observed_bearing = Mock()
    follower._align_with_target = Mock()
    pose = PoseStamped()
    pose.header.frame_id = 'map'
    pose.pose.position.x = 0.8
    follower._last_target_pose = pose
    follower._detector_track_id = '0'
    message = _map_detection_at(20.0)
    detection = message.detections[0]
    detection.bbox.center.position.x = 3.0
    detection.results[0].pose.covariance[14] = float('inf')
    follower._is_bearing_only.return_value = True

    PersonFollowerNode._on_detections(follower, message)

    assert follower._last_target_pose is pose
    follower._camera_estimator.update.assert_not_called()
    follower._target_pose_publisher.publish.assert_not_called()
    follower._align_with_target.assert_called_once_with(0.0)
    follower._apply_tracking_motion.assert_not_called()


def test_fusion_rejects_a_lidar_track_from_a_stopped_sensor():
    """Zero misses alone does not make a LiDAR observation current."""
    follower = _follower()
    follower._fusion_stamps_match = MethodType(
        PersonFollowerNode._fusion_stamps_match, follower,
    )
    track = SimpleNamespace(
        confirmed=True, misses=0, extent_m=0.2, stamp_seconds=19.4,
        position=Point2D(2.0, 0.0), track_id=3,
    )
    follower._obstacle_tracker.tracks = [track]
    args = (follower, Point2D(0.0, 0.0), Point2D(2.1, 0.0), 20.0)
    assert PersonFollowerNode._camera_lidar_fusion(*args) is None
    track.stamp_seconds = 19.9
    assert PersonFollowerNode._camera_lidar_fusion(*args) == (track, Point2D(2.0, 0.0))


def _set_static_transform(buffer, parent, child, x=0.0):
    transform = TransformStamped()
    transform.header.frame_id = parent
    transform.child_frame_id = child
    transform.transform.rotation.w = 1.0
    transform.transform.translation.x = x
    buffer.set_transform_static(transform, 'latency_test')


def test_same_frame_detections_share_one_actual_tf_lookup():
    """A crowded image does not repeat identical transform lookups per person."""
    follower = _follower()
    buffer = Buffer()
    _set_static_transform(buffer, 'map', 'odom', x=2.0)
    _set_static_transform(buffer, 'odom', 'camera', x=3.0)
    follower._tf_buffer = Mock(wraps=buffer)
    observation = PersonFollowerNode._select_target_observation(
        follower, _detections(count=32),
    )
    assert observation is not None
    assert observation[1].pose.position.x == pytest.approx(6.0)
    follower._tf_buffer.lookup_transform_full.assert_called_once()
    assert follower._tf_buffer.lookup_transform_full.call_args.kwargs[
        'timeout'].nanoseconds == 0


def test_missing_shared_tf_returns_immediately_and_is_looked_up_only_once():
    """A missing transform never turns 32 detections into 32 blocking waits."""
    follower = _follower()
    follower._tf_buffer = Mock(wraps=Buffer())
    started = time.monotonic()
    observation = PersonFollowerNode._select_target_observation(
        follower, _detections(count=32),
    )
    elapsed = time.monotonic() - started
    assert observation is None
    assert follower._detection_transform_pending
    follower._tf_buffer.lookup_transform_full.assert_called_once()
    assert follower._tf_buffer.lookup_transform_full.call_args.kwargs[
        'timeout'].nanoseconds == 0
    # Wide enough for CI scheduling; the former 32 * 0.1 s loop exceeds this.
    assert elapsed < 0.5
    follower._apply_tracking_motion.assert_not_called()


def test_tf_cache_keeps_different_source_timestamps_separate():
    """Transform reuse never substitutes another observation's source time."""
    follower = _follower()
    buffer = Buffer()
    _set_static_transform(buffer, 'map', 'odom')
    _set_static_transform(buffer, 'odom', 'camera')
    follower._tf_buffer = Mock(wraps=buffer)
    message = _detections(count=2)
    message.detections[1].header.stamp.sec = 19
    PersonFollowerNode._select_target_observation(follower, message)
    assert follower._tf_buffer.lookup_transform_full.call_count == 2
    source_times = {
        call.args[3].nanoseconds
        for call in follower._tf_buffer.lookup_transform_full.call_args_list
    }
    assert source_times == {19_000_000_000, 20_000_000_000}


def test_missing_robot_tf_does_not_wait_for_its_own_executor():
    """Robot pose lookup leaves the callback free to receive later TF data."""
    follower = _follower()
    follower._tf_buffer = Mock(wraps=Buffer())
    with pytest.raises(TransformException):
        PersonFollowerNode._robot_pose(follower)
    assert follower._tf_buffer.lookup_transform.call_args.kwargs[
        'timeout'].nanoseconds == 0


@pytest.mark.parametrize('stamp_s', [10, 21])
def test_old_or_future_camera_frame_is_rejected_before_selection(stamp_s):
    """Receipt of delayed camera data must not create a fresh motion target."""
    follower = _follower()
    follower._select_target_observation = Mock()
    PersonFollowerNode._on_detections(follower, _detections(stamp_s=stamp_s))
    follower._select_target_observation.assert_not_called()
    follower._accept_map_target.assert_not_called()
    follower._apply_tracking_motion.assert_not_called()
    assert follower._last_camera_frame_s == 3.0


def test_old_lidar_frame_is_rejected_before_tracker_and_motion_updates():
    """Reject LiDAR backlog without refreshing the target or observation time."""
    follower = _follower()
    follower._lidar_clusters_received = False
    follower._obstacle_tracker = Mock()
    message = LidarClusterArray()
    message.header.frame_id = 'map'
    message.header.stamp.sec = 10
    PersonFollowerNode._on_lidar_clusters(follower, message)
    assert not follower._lidar_clusters_received
    assert not follower._obstacle_tracker.mock_calls
    follower._accept_map_target.assert_not_called()
    follower._apply_tracking_motion.assert_not_called()


@pytest.mark.parametrize('local_only, observed, mode, guess', [
    (True, False, FollowPerson.Goal.VISIBLE_PERSON, False),
    (True, True, FollowPerson.Goal.VISIBLE_PERSON, False),
    (False, False, FollowPerson.Goal.VISIBLE_PERSON, False),
    (False, True, FollowPerson.Goal.VISIBLE_PERSON, False),
    (False, False, FollowPerson.Goal.REGISTERED_PERSON, True),
])
def test_visible_person_never_guesses_without_a_target_region(local_only, observed, mode, guess):
    follower = _follower()
    label = SimpleNamespace(track=SimpleNamespace(confirmed=True))
    follower._local_only = local_only
    follower._target_mode = mode
    follower._tracking_source = 'camera'
    follower._fresh_precise_camera_position = Mock(return_value=None)
    follower._lidar_candidate_center = Mock(return_value=None)
    follower._obstacle_tracker = Mock()
    follower._obstacle_tracker.update.return_value = label if observed else None
    follower._rebind_unique_moving_lidar_target = Mock(return_value=label)
    follower._bind_predicted_lidar_target = Mock()
    follower._publish_track_markers = Mock()
    follower._accept_lidar_proximity = Mock(return_value=False)
    follower._accept_lidar_continuation = Mock()
    message = LidarClusterArray()
    message.header.frame_id = 'map'
    message.header.stamp.sec = 20

    PersonFollowerNode._on_lidar_clusters(follower, message)

    follower._obstacle_tracker.handoff_walking_target.assert_not_called()
    if not guess:
        follower._rebind_unique_moving_lidar_target.assert_not_called()
        follower._bind_predicted_lidar_target.assert_not_called()
    else:
        follower._rebind_unique_moving_lidar_target.assert_called_once()
    if observed or guess:
        follower._accept_lidar_continuation.assert_called_once_with(
            label, 20_000_000_000, allow_camera_negative_rebind=guess)
    else:
        follower._accept_lidar_continuation.assert_not_called()


@pytest.mark.parametrize('local_only', [True, False])
def test_visible_handoff_reaches_normal_lidar_control_without_overriding_rgb(local_only):
    follower = _follower()
    follower._local_only = local_only
    follower._tracking_source = 'lidar'
    follower._last_camera_seen_s = 18.0
    follower._fresh_precise_camera_position = Mock(return_value=None)
    tracker = follower._obstacle_tracker = ObstacleTargetTracker()
    for i in range(11):
        x = 1.0 + 0.04 * i
        tracker.update([ObstacleCluster(Point2D(x, y), 6, 0.08) for y in (-0.15, 0.15)],
                       19.0 + i / 10)
    old = tracker.bind('person-1', Point2D(1.4, -0.15), 'camera-id')
    follower._lidar_candidate_center = lambda stamp: tracker.predict_target(stamp, 0.4)
    follower._accept_lidar_proximity = Mock(return_value=False)
    follower._accept_lidar_continuation = Mock()
    follower._publish_track_markers = Mock()
    for i in range(1, 7):
        message = LidarClusterArray()
        message.header.frame_id = 'map'
        message.header.stamp.sec = 20
        message.header.stamp.nanosec = i * 100_000_000
        leg = LidarCluster(point_count=3, extent_m=0.08)
        leg.position.x, leg.position.y = 1.4 + 0.04 * i, 0.15
        message.clusters = [leg]
        follower._now_seconds.return_value = 20 + i / 10
        PersonFollowerNode._on_lidar_clusters(follower, message)
        label = tracker.target
        assert label.label == old.label and label.track.track_id != old.track.track_id
        assert label.track.misses == 0
        follower._accept_lidar_continuation.assert_called_with(
            label, 20_000_000_000 + message.header.stamp.nanosec,
            allow_camera_negative_rebind=False)
    assert follower._accept_lidar_continuation.call_count == 6


@pytest.mark.parametrize('local_only', [False, True])
@pytest.mark.parametrize('offsets, binds', [([0.0], True), ([-0.15, 0.15], False)])
def test_last_metric_camera_frame_can_label_a_later_unique_scan(local_only, offsets, binds):
    follower = _follower()
    follower._local_only = local_only
    follower._tracking_source = 'camera'
    follower._observed_track_id, follower._detector_track_id = 'person-1', 'rgb-id'
    follower._last_camera_seen_s = 19.9
    follower._last_precise_camera_position = Point2D(1.0, 0.0)
    for name in ('_fresh_precise_camera_position', '_fusion_stamps_match'):
        setattr(follower, name, MethodType(getattr(PersonFollowerNode, name), follower))
    follower._robot_pose = Mock(return_value=(Point2D(0, 0), 0.0))
    tracker = follower._obstacle_tracker = ObstacleTargetTracker(confirmation_hits=2)
    follower._accept_lidar_proximity = Mock(return_value=False)
    follower._accept_lidar_continuation = Mock()
    follower._publish_track_markers = Mock()
    for ns in (0, 50_000_000):
        msg = LidarClusterArray()
        msg.header.frame_id = 'map'
        msg.header.stamp.sec, msg.header.stamp.nanosec = 20, ns
        for y in offsets:
            leg = LidarCluster(point_count=3, extent_m=.08)
            leg.position.x, leg.position.y = 1.0, y
            msg.clusters.append(leg)
        follower._now_seconds.return_value = 20 + ns / 1e9
        PersonFollowerNode._on_lidar_clusters(follower, msg)
    if binds:
        assert tracker.target.detector_track_id == 'rgb-id'
        follower._accept_lidar_continuation.assert_called_once()
    else:
        assert tracker.target is None
        follower._accept_lidar_continuation.assert_not_called()


@pytest.mark.parametrize('camera_misses,scan_misses,accepted', [
    (0, 0, False), (1, 0, False), (2, 0, True), (2, 1, False),
])
def test_two_camera_misses_release_control_only_to_a_measured_track(
        camera_misses, scan_misses, accepted):
    follower = _follower()
    follower._last_camera_seen_s, follower._last_lidar_stamp_s = 19.8, None
    follower._settings = SimpleNamespace(observation_loss_debounce_s=0.75)
    follower._camera_miss_count = camera_misses
    follower._robot_pose = Mock(return_value=(Point2D(0, 0), 0.0))
    follower._record_observed_bearing = Mock()
    measured = SimpleNamespace(stamp_seconds=20.0, track=SimpleNamespace(
        confirmed=True, misses=scan_misses, position=Point2D(1, 1), velocity=Point2D(0, 1)))
    assert PersonFollowerNode._accept_lidar_continuation(
        follower, measured, 20_000_000_000) is accepted
    assert follower._accept_map_target.called is accepted


def test_accepted_delayed_camera_frame_keeps_its_original_observation_time():
    """An allowed delayed frame does not appear newly captured to the estimator."""
    follower = _receiving_follower()
    message = _detections(stamp_s=19)
    message.header.frame_id = 'map'
    message.header.stamp.nanosec = 400_000_000
    PersonFollowerNode._on_detections(follower, message)
    assert follower._last_target_received_s == pytest.approx(20.0)
    assert follower._last_camera_seen_s == pytest.approx(19.4)
    assert follower._last_camera_source_stamp_ns == 19_400_000_000
    assert follower._camera_estimator.update.call_args.args[1] == pytest.approx(19.4)
    follower._apply_tracking_motion.assert_called_once()
    assert follower._apply_tracking_motion.call_args.kwargs[
        'source_stamp_ns'] == 19_400_000_000
    assert follower._loss_timer.timer_period_ns == 750_000_000


def test_near_expiry_frames_debounce_delivery_gaps_without_rewriting_source_age():
    """A valid 740ms-old frame must not cause recovery 10ms after acceptance."""
    follower = _receiving_follower()
    follower._state = FollowState.RECOVERING
    for index in range(5):
        received_s = 20.0 + 0.2 * index
        follower._now_seconds.return_value = received_s
        message = _map_detection_at(received_s - 0.74)
        PersonFollowerNode._on_detections(follower, message)
        assert follower._state == FollowState.TRACKING
        assert follower._last_target_received_s == pytest.approx(received_s)
        assert follower._last_camera_seen_s == pytest.approx(received_s - 0.74)
        assert follower._camera_estimator.update.call_args.args[1] == pytest.approx(
            received_s - 0.74)

        # Wake after the old source-time loss deadline. The input itself is
        # now stale for new motion, but this is not a 750ms delivery gap.
        follower._now_seconds.return_value = received_s + 0.02
        PersonFollowerNode._on_loss_timer(follower)
        assert not follower._observation_is_current(
            follower._last_camera_source_stamp_ns, received_s + 0.02)
        assert follower._loss_timer.timer_period_ns == pytest.approx(730_000_000, abs=2)
        follower._begin_loss_recovery.assert_not_called()

    follower._now_seconds.return_value = received_s + 0.751
    PersonFollowerNode._on_loss_timer(follower)
    PersonFollowerNode._on_loss_timer(follower)
    follower._begin_loss_recovery.assert_called_once_with(received_s + 0.751)
    assert follower._state == FollowState.RECOVERING


@pytest.mark.parametrize('stamp_s', [19.26, 19.27, 21.0])
def test_duplicate_stale_or_future_frame_does_not_refresh_delivery_deadline(stamp_s):
    """Only a distinct age-valid target observation can postpone loss recovery."""
    follower = _receiving_follower()
    PersonFollowerNode._on_detections(follower, _map_detection_at(19.26))
    assert follower._last_target_received_s == 20.0
    follower._now_seconds.return_value = 20.2
    # Keep the duplicate within the age window to exercise the monotonic
    # source-stamp check independently of the delayed-frame guard.
    if stamp_s == 19.26:
        follower._now_seconds.return_value = 20.005
    PersonFollowerNode._on_detections(follower, _map_detection_at(stamp_s))
    assert follower._last_target_received_s == 20.0
    assert follower._last_camera_source_stamp_ns == 19_260_000_000
    assert follower._camera_estimator.update.call_count == 1
    assert follower._apply_tracking_motion.call_count == 1
    assert follower._loss_timer.reset.call_count == 1


@pytest.mark.parametrize('age_s, accepted', [
    (0.0, True), (0.74, True), (0.76, False), (10.0, False),
    (-0.29, True), (-0.31, False),
])
def test_freshness_keeps_existing_source_age_and_tf_future_slop(age_s, accepted):
    """Receipt-time debouncing does not relax the accepted source-age limit."""
    follower = _follower()
    stamp_ns = round((20.0 - age_s) * 1_000_000_000)
    assert follower._observation_is_current(stamp_ns, 20.0) is accepted


def test_unstamped_legacy_observation_retains_existing_compatibility():
    """Only explicitly stamped old observations are discarded by the age gate."""
    follower = _follower()
    assert follower._observation_is_current(0, 20.0)
    assert follower._observation_is_current(None, 20.0)


def test_pending_tf_retry_expires_by_source_age_not_recent_receipt():
    """A queued image cannot remain current merely because it arrived late."""
    follower = _follower()
    follower._pending_detection = _detections(stamp_s=19)
    follower._pending_detection_received_s = 19.99
    follower._pending_detection_timer = Mock()
    follower._record_camera_miss = Mock()
    follower._on_detections = Mock()
    PersonFollowerNode._retry_pending_detection(follower, 20.0)
    assert follower._pending_detection is None
    assert follower._pending_detection_received_s is None
    follower._pending_detection_timer.cancel.assert_called_once_with()
    follower._record_camera_miss.assert_called_once_with()
    follower._on_detections.assert_not_called()


def test_new_camera_frame_replaces_the_pending_tf_frame():
    """A missing transform retains the newest image, not the first waiting one."""
    follower = _follower()
    follower._pending_detection = _detections(stamp_s=19)
    follower._pending_detection_received_s = 19.9
    follower._pending_detection_timer = Mock()
    follower._select_target_observation = Mock()

    def missing_tf(_message):
        follower._detection_transform_pending = True
        return None

    follower._select_target_observation.side_effect = missing_tf
    newest = _detections(stamp_s=20)
    PersonFollowerNode._on_detections(follower, newest)
    assert follower._pending_detection is newest
    assert follower._pending_detection_received_s == 20.0
    follower._now_seconds.return_value = 20.02
    PersonFollowerNode._on_detections(follower, newest, retrying_transform=True)
    assert follower._pending_detection_received_s == 20.0
    follower._apply_tracking_motion.assert_not_called()


@pytest.mark.parametrize('age_s, remaining_ns', [
    (0.0, 750_000_000), (0.6, 150_000_000), (1.0, 1),
])
def test_loss_timer_uses_remaining_delivery_deadline(age_s, remaining_ns):
    """An early callback uses time left since acceptance, not a new grace period."""
    follower = _follower()
    follower._last_target_received_s = 20.0 - age_s
    follower._settings = SimpleNamespace(observation_loss_debounce_s=0.75)
    follower._loss_timer = Mock()
    PersonFollowerNode._arm_loss_timer(follower)
    assert abs(follower._loss_timer.timer_period_ns - remaining_ns) <= 1
    follower._loss_timer.reset.assert_called_once_with()


def test_early_loss_timer_only_rearms_the_remaining_deadline():
    """An early timer wake does not restart the entire observation grace period."""
    follower = _follower()
    follower._last_target_received_s = 19.4
    follower._settings = SimpleNamespace(observation_loss_debounce_s=0.75)
    follower._loss_timer = Mock()
    follower._begin_loss_recovery = Mock()
    follower._arm_loss_timer = MethodType(PersonFollowerNode._arm_loss_timer, follower)
    PersonFollowerNode._on_loss_timer(follower)
    assert abs(follower._loss_timer.timer_period_ns - 150_000_000) <= 1
    follower._loss_timer.reset.assert_called_once_with()
    follower._begin_loss_recovery.assert_not_called()


def test_prediction_holds_old_identity_then_new_camera_target_is_acquired():
    follower = _receiving_follower()
    follower._reset_tracked_target = MethodType(PersonFollowerNode._reset_tracked_target, follower)
    follower._reset_goal_pullback = Mock()
    follower._cancel_tracking_retry = Mock()
    follower._obstacle_tracker.clear_selection = Mock()
    follower._camera_estimator.reset = Mock()
    follower.get_logger = Mock()
    old_goal = follower._active_goal
    follower._motion_generation = 3
    follower._detector_track_id = 'old'
    follower._last_target_received_s = 20.0
    follower._camera_estimator.estimate = SimpleNamespace(stamp_seconds=20.0)
    follower._obstacle_tracker.target_prediction_valid_until = 23.0
    follower._now_seconds.return_value = 20.75

    PersonFollowerNode._on_loss_timer(follower)
    assert follower._state == FollowState.RECOVERING
    assert follower._last_target_received_s == 20.0
    assert follower._visible_target_missing_since_s is None
    assert follower._loss_timer.timer_period_ns == 2_250_000_000

    follower._now_seconds.return_value = 23.0
    PersonFollowerNode._on_loss_timer(follower)
    assert follower._visible_target_missing_since_s == 23.0
    assert follower._loss_timer.timer_period_ns == 3_000_000_000
    follower._now_seconds.return_value = 25.99
    PersonFollowerNode._on_loss_timer(follower)
    assert follower._detector_track_id == 'old'
    follower._nav2.cancel.assert_not_called()

    follower._now_seconds.return_value = 26.0
    PersonFollowerNode._on_loss_timer(follower)
    assert follower._state == FollowState.IDLE
    assert follower._active_goal is old_goal
    assert follower._detector_track_id == ''
    assert follower._last_camera_source_stamp_ns == 26_000_000_000
    assert follower._motion_generation == 4
    follower._nav2.cancel.assert_called_once()
    follower._path_planner.cancel.assert_called_once()
    follower._obstacle_tracker.clear_selection.assert_called_once()
    follower._camera_estimator.reset.assert_called_once()

    follower._now_seconds.return_value = 26.2
    stale = _map_detection_at(26.1)
    stale.detections[0].header.stamp.sec = 25
    stale.detections[0].header.stamp.nanosec = 950_000_000
    PersonFollowerNode._on_detections(follower, stale)
    assert follower._state == FollowState.IDLE
    follower._apply_tracking_motion.assert_not_called()

    new = _map_detection_at(26.15)
    new.detections[0].id = 'new'
    PersonFollowerNode._on_detections(follower, new)
    assert follower._state == FollowState.TRACKING
    assert follower._detector_track_id == 'new'
    assert follower._active_goal is old_goal


def test_live_lidar_preserves_target_even_without_camera_through_old_deadline():
    follower = _receiving_follower()
    follower._record_observed_bearing = Mock()
    follower._last_camera_seen_s = 20.0
    follower._last_lidar_stamp_s = None
    follower._last_target_received_s = 20.0
    follower._detector_track_id = 'current'
    for sample in range(1, 11):
        now = 20.7 + 0.5 * sample
        label = SimpleNamespace(stamp_seconds=now, track=SimpleNamespace(
            confirmed=True, misses=0, position=Point2D(2., 0.), velocity=Point2D(0., 0.)))
        follower._now_seconds.return_value = now
        assert PersonFollowerNode._accept_lidar_continuation(follower, label, round(now * 1e9))
        PersonFollowerNode._on_loss_timer(follower)
        assert follower._last_target_received_s == now
        assert follower._state == FollowState.TRACKING
        assert follower._visible_target_missing_since_s is None
    assert follower._detector_track_id == 'current'
    follower._begin_loss_recovery.assert_not_called()


def test_camera_prediction_age_not_cached_location_starts_absence_countdown():
    follower = _receiving_follower()
    follower._state = FollowState.RECOVERING
    follower._camera_estimator.estimate = SimpleNamespace(stamp_seconds=20.0)

    follower._check_visible_target_loss(20.2)
    assert follower._visible_target_missing_since_s is None
    assert follower._loss_timer.timer_period_ns == 200_000_000
    follower._check_visible_target_loss(20.4)
    assert follower._visible_target_missing_since_s == 20.4
    assert follower._loss_timer.timer_period_ns == 3_000_000_000
    follower._check_visible_target_loss(21.5)
    assert follower._visible_target_missing_since_s == 20.4
    assert follower._loss_timer.timer_period_ns == 1_900_000_000


def test_confirmed_camera_return_discards_the_previous_absence_countdown():
    follower = _receiving_follower()
    follower._state = FollowState.RECOVERING
    follower._detector_track_id = '0'
    follower._last_target_received_s = 20.0
    follower._visible_target_missing_since_s = 20.8
    follower._now_seconds.return_value = 23.6

    PersonFollowerNode._on_detections(follower, _map_detection_at(23.55))
    assert follower._state == FollowState.TRACKING
    assert follower._visible_target_missing_since_s is None
    assert follower._last_target_received_s == 23.6

    follower._now_seconds.return_value = 23.8  # Previous reset deadline.
    PersonFollowerNode._on_loss_timer(follower)
    assert follower._state == FollowState.TRACKING
    assert follower._detector_track_id == '0'
    assert follower._loss_timer.timer_period_ns == pytest.approx(550_000_000, abs=2)


def test_recovery_reacquires_sole_person_with_new_id_immediately_and_guards_crowds():
    """Recovery must not ignore a reappearing person with a fresh ByteTrack ID."""
    follower = _receiving_follower()
    follower.get_logger = Mock()
    follower._record_camera_miss = Mock()
    follower._state = FollowState.RECOVERING
    follower._detector_track_id = 'old'
    follower._recovery_last_position = Point2D(1.2, 0.0)
    follower._last_metric_target_s = 18.0
    follower._now_seconds.return_value = 20.0

    # Sole person near the last-seen pose transitions immediately on frame 1.
    sole = _map_detection_at(19.95)
    sole.detections[0].id = 'new'
    sole.detections[0].bbox.center.position.x = 1.4
    PersonFollowerNode._on_detections(follower, sole)
    assert follower._state == FollowState.TRACKING
    assert follower._detector_track_id == 'new'

    # In a multi-person frame, an ID switch still requires 2 consecutive frames.
    follower._state = FollowState.RECOVERING
    follower._detector_track_id = 'old'
    follower._pending_camera_identity = None
    crowd1 = _detections(count=2, stamp_s=20)
    crowd1.header.frame_id = 'map'
    crowd1.detections[0].id = 'c1'
    crowd1.detections[0].bbox.center.position.x = 1.3
    crowd1.detections[1].id = 'c2'
    crowd1.detections[1].bbox.center.position.x = 3.5
    follower._now_seconds.return_value = 20.1
    PersonFollowerNode._on_detections(follower, crowd1)
    assert follower._state == FollowState.RECOVERING
    assert follower._detector_track_id == 'old'
    assert follower._pending_camera_identity == ('c1', 20.0)

    crowd2 = _detections(count=2, stamp_s=20)
    crowd2.header.frame_id = 'map'
    crowd2.header.stamp.nanosec = 100_000_000
    crowd2.detections[0].id = 'c1'
    crowd2.detections[0].bbox.center.position.x = 1.35
    crowd2.detections[1].id = 'c2'
    crowd2.detections[1].bbox.center.position.x = 3.5
    follower._now_seconds.return_value = 20.2
    PersonFollowerNode._on_detections(follower, crowd2)
    assert follower._state == FollowState.TRACKING
    assert follower._detector_track_id == 'c1'


def test_bearing_unknown_hold_coasts_for_non_approaching_person_and_blocks_approaching():
    """Hold active forward navigation for up to 1.0 s unless person closes fast."""
    from malbut_tracking.navigation import MotionMode

    def _run_bearing(velocity_x: float, target_x: float):
        follower = _receiving_follower()
        follower._accept_camera_bearing = MethodType(
            PersonFollowerNode._accept_camera_bearing, follower,
        )
        follower._reset_tracking_plan_cadence = Mock()
        follower._cancel_tracking_retry = Mock()
        follower._record_observed_bearing = Mock()
        follower._align_with_target = Mock()
        follower._nav2.mode = MotionMode.NAVIGATE
        follower._settings = SimpleNamespace(
            desired_distance_m=0.60,
            distance_tolerance_m=0.20,
            observation_loss_debounce_s=0.75,
        )
        pose = PoseStamped()
        pose.header.frame_id = 'map'
        pose.pose.position.x = target_x
        follower._last_target_pose = pose
        follower._last_motion_source_stamp_ns = 19_500_000_000
        follower._last_metric_target_s = 19.5
        follower._last_metric_camera_id = '0'
        follower._detector_track_id = '0'
        follower._camera_estimator.estimate = SimpleNamespace(
            stamp_seconds=19.5, velocity=Point2D(velocity_x, 0.0),
        )
        follower._now_seconds.return_value = 20.0
        message = _map_detection_at(20.0)
        message.detections[0].bbox.center.position.x = 3.0
        message.detections[0].results[0].pose.covariance[14] = float('inf')
        follower._is_bearing_only.return_value = True
        PersonFollowerNode._on_detections(follower, message)
        return follower

    # Static/receding person at 1.4 m with 0.5 s remaining on 1.0 s hold -> coast.
    held = _run_bearing(velocity_x=0.0, target_x=1.4)
    assert held._bearing_hold_until_s == pytest.approx(20.5)
    held._align_with_target.assert_not_called()

    # Fast approaching person (-1.5 m/s) at 1.4 m -> do not coast forward.
    blocked = _run_bearing(velocity_x=-1.5, target_x=1.4)
    assert blocked._bearing_hold_until_s is None
    blocked._align_with_target.assert_called_once_with(0.0)


def test_backup_abort_sets_retreat_cooldown_to_prevent_thrash():
    """An aborted BackUp (e.g. rear obstacle) pauses retreat retries briefly."""
    from action_msgs.msg import GoalStatus
    from malbut_tracking.follow_policy import FollowSettings
    from malbut_tracking.navigation import MotionMode

    now = [20.0]
    params = {
        'retreat_abort_cooldown_s': 2.0,
        'approach_prediction_horizon_s': 0.75,
        'approach_speed_threshold_mps': 0.10,
        'maximum_travel_m': 0.0,
    }
    follower = SimpleNamespace(
        _state=FollowState.TRACKING,
        _settings=FollowSettings(1.0, 0.2, 0.2, 0.75),
        _now_seconds=lambda: now[0],
        _observation_is_current=Mock(return_value=True),
        _motion_generation=0,
        _reset_tracking_plan_cadence=Mock(),
        _reset_goal_pullback=Mock(),
        _cancel_tracking_retry=Mock(),
        _backup_target_m=1.0,
        _backup_traveled_m=0.0,
        _remaining_travel_distance_m=0.4,
        _retreat_blocked_until_s=0.0,
        _last_goal_position=Point2D(0.0, 0.0),
        _navigation_failure_count=0,
        _schedule_tracking_navigation_retry=Mock(),
        _warn_periodically=Mock(),
        _path_planner=Mock(busy=False),
        _nav2=Mock(mode=MotionMode.NAVIGATE, stopping=False),
        _publish_track_markers=Mock(),
        _request_retreat=Mock(),
        _tracking_source='camera',
        _lidar_proximity_guard_until_s=0.0,
        _last_motion_command=None,
        _tracking_retry_pending=False,
        _tracking_retry_context=None,
        _alignment_target_yaw=None,
        get_parameter=lambda name: SimpleNamespace(value=params[name]),
    )
    PersonFollowerNode._on_nav2_result(
        follower, MotionMode.BACKUP, GoalStatus.STATUS_ABORTED, 'backup failed',
    )
    assert follower._retreat_blocked_until_s == pytest.approx(22.0)

    # During cooldown, a retreat decision stops forward motion without calling BackUp.
    now[0] = 20.5
    PersonFollowerNode._apply_tracking_motion(
        follower, Point2D(0.0, 0.0), Point2D(0.5, 0.0), 20.5,
        bearing_only=False, recovery=False,
    )
    follower._nav2.cancel.assert_called_once()
    follower._request_retreat.assert_not_called()

    # Once cooldown expires, retreat dispatches normally again.
    now[0] = 22.1
    follower._nav2.mode = None
    PersonFollowerNode._apply_tracking_motion(
        follower, Point2D(0.0, 0.0), Point2D(0.5, 0.0), 22.1,
        bearing_only=False, recovery=False,
    )
    follower._request_retreat.assert_called_once()


def test_real_follower_uses_latest_only_sensor_subscriptions(monkeypatch):
    """An isolated, idle node cannot accumulate old camera/LiDAR DDS samples."""
    monkeypatch.setenv('ROS_LOCALHOST_ONLY', '1')
    context = Context()
    rclpy.init(context=context, domain_id=197)
    monkeypatch.setattr('rclpy.node.get_default_context', lambda: context)
    follower = None
    try:
        follower = PersonFollowerNode()
        assert follower.context is context
        assert follower._detection_subscription.qos_profile.depth == 1
        assert follower._lidar_clusters_subscription.qos_profile.depth == 1
        assert follower._active_goal is None
        assert follower._loss_timer.is_canceled()
        assert follower._pending_detection_timer.is_canceled()
    finally:
        if follower is not None:
            follower.destroy_node()
        context.shutdown()
