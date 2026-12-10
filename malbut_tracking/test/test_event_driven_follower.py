"""Behavior tests for the follower's event-driven orchestration."""

from types import SimpleNamespace
from unittest.mock import Mock

from malbut_interfaces.action import FollowPerson
import pytest

from malbut_tracking.follow_policy import FollowSettings
from malbut_tracking.geometry import Point2D
from malbut_tracking.navigation import MotionMode, Nav2MotionClient
from malbut_tracking.person_follower_node import (
    FollowState,
    PersonFollowerNode,
)
from tf2_ros import TransformException
from malbut_tracking import person_follower_node


def test_idle_follow_inputs_disconnect_and_wake_with_fresh_buffers(monkeypatch):
    follower = SimpleNamespace(
        _tf_listener=None, _tf_buffer=Mock(), _costmap_subscription=None,
        _latest_global_costmap=object(),
        create_subscription=Mock(side_effect=[object(), object()]),
        destroy_subscription=Mock(), _on_global_costmap=Mock(),
        get_parameter=Mock(return_value=SimpleNamespace(value='/global_costmap/costmap_raw')),
    )
    listeners = [Mock(), Mock()]
    create_listener = Mock(side_effect=listeners)
    monkeypatch.setattr(person_follower_node, 'TransformListener', create_listener)
    PersonFollowerNode._set_follow_inputs(follower, True)
    subscription = follower._costmap_subscription
    PersonFollowerNode._set_follow_inputs(follower, True)
    create_listener.assert_called_once()
    follower.create_subscription.assert_called_once()
    PersonFollowerNode._set_follow_inputs(follower, False)
    PersonFollowerNode._set_follow_inputs(follower, False)
    listeners[0].unregister.assert_called_once()
    follower.destroy_subscription.assert_called_once_with(subscription)
    assert follower._tf_listener is None and follower._costmap_subscription is None
    assert follower._latest_global_costmap is None
    PersonFollowerNode._set_follow_inputs(follower, True)
    assert follower._tf_listener is listeners[1]
    assert follower._costmap_subscription is not subscription
    assert follower._tf_buffer.clear.call_count == 3


def test_goal_distance_accepts_minimum_and_retains_zero_as_default():
    """Validate explicit close goals while preserving the omitted-distance default."""
    defaults = FollowSettings(
        desired_distance_m=1.0, minimum_distance_m=0.2, distance_tolerance_m=0.1,
        observation_loss_debounce_s=0.75,
    )
    follower = SimpleNamespace(_default_settings=lambda: defaults)
    for requested, expected in ((0.2, 0.2), (0.75, 0.75), (1.0, 1.0), (0.0, 1.0)):
        actual = PersonFollowerNode._settings_for_goal(
            follower, SimpleNamespace(desired_distance_m=requested),
        )
        assert actual.desired_distance_m == expected
        assert actual.distance_tolerance_m == 0.1
    for requested in (0.19, -1.0, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            PersonFollowerNode._settings_for_goal(
                follower, SimpleNamespace(desired_distance_m=requested),
            )


def test_nav2_feedback_forwards_only_the_current_goal():
    """Feedback from a preempted Nav2 goal must not advance recovery."""
    client = Nav2MotionClient.__new__(Nav2MotionClient)
    client._token = 8
    client._mode = MotionMode.NAVIGATE
    client._on_feedback = Mock()
    current_feedback = object()
    message = SimpleNamespace(feedback=current_feedback)

    client._feedback(message, 7, MotionMode.NAVIGATE)
    client._feedback(message, 8, MotionMode.SPIN)
    client._on_feedback.assert_not_called()

    client._feedback(message, 8, MotionMode.NAVIGATE)
    client._on_feedback.assert_called_once_with(
        MotionMode.NAVIGATE,
        current_feedback,
    )


def test_completed_plan_coalesces_exactly_the_latest_observation():
    """One newer observation is planned after an in-flight plan completes."""
    follower = SimpleNamespace(
        _active_goal=object(),
        _state=FollowState.TRACKING,
        _tracking_retry_pending=False,
        _motion_generation=12,
        _last_motion_target=Point2D(4.0, -1.0),
        _last_motion_bearing_only=True,
        _last_motion_velocity=Point2D(0.3, 0.1),
        _last_motion_source_stamp_ns=123_456_789,
        _robot_pose=Mock(return_value=(Point2D(1.0, 2.0), 0.4)),
        _now_seconds=Mock(return_value=25.0),
        _warn_periodically=Mock(),
        _apply_tracking_motion=Mock(),
    )

    PersonFollowerNode._plan_latest_observation_if_pending(follower, 11)

    follower._apply_tracking_motion.assert_called_once_with(
        Point2D(1.0, 2.0),
        Point2D(4.0, -1.0),
        25.0,
        bearing_only=True,
        target_velocity=Point2D(0.3, 0.1),
        source_stamp_ns=123_456_789,
        new_observation=False,
    )


def test_completed_plan_does_not_replay_an_unchanged_observation():
    """Completion alone must not poll and replay stale sensor data."""
    follower = SimpleNamespace(
        _active_goal=object(),
        _state=FollowState.TRACKING,
        _tracking_retry_pending=False,
        _motion_generation=12,
        _last_motion_target=Point2D(4.0, -1.0),
        _apply_tracking_motion=Mock(),
    )

    PersonFollowerNode._plan_latest_observation_if_pending(follower, 12)

    follower._apply_tracking_motion.assert_not_called()


def test_coalesced_observation_retries_when_robot_tf_is_temporarily_missing():
    """A transient TF gap must not permanently discard the newest target."""
    follower = SimpleNamespace(
        _active_goal=object(),
        _state=FollowState.TRACKING,
        _tracking_retry_pending=False,
        _motion_generation=12,
        _last_motion_target=Point2D(4.0, -1.0),
        _robot_pose=Mock(side_effect=TransformException('TF unavailable')),
        _warn_periodically=Mock(),
        _schedule_tracking_navigation_retry=Mock(),
        _apply_tracking_motion=Mock(),
    )

    PersonFollowerNode._plan_latest_observation_if_pending(follower, 11)

    follower._schedule_tracking_navigation_retry.assert_called_once_with()
    follower._apply_tracking_motion.assert_not_called()


def test_nav2_distance_feedback_does_not_reapply_an_application_speed_cap():
    """Distance feedback tracks progress without throttling the controller."""
    follower = SimpleNamespace(
        _remaining_travel_distance_m=0.0,
        _state=FollowState.TRACKING,
    )

    PersonFollowerNode._on_nav2_feedback(
        follower,
        MotionMode.NAVIGATE,
        SimpleNamespace(distance_to_goal=1.25),
    )

    assert follower._remaining_travel_distance_m == 1.25


def test_waiting_for_first_person_does_not_start_blind_search():
    """A request without a first observation must not start recovery motion."""
    follower = SimpleNamespace(
        _loss_timer=Mock(),
        _active_goal=object(),
        _settings=SimpleNamespace(observation_loss_debounce_s=0.75),
        _last_target_received_s=None,
        _state=FollowState.IDLE,
        _now_seconds=Mock(),
        _begin_loss_recovery=Mock(),
        _publish_feedback=Mock(),
    )

    PersonFollowerNode._on_loss_timer(follower)

    follower._loss_timer.cancel.assert_called_once_with()
    follower._loss_timer.reset.assert_not_called()
    follower._now_seconds.assert_not_called()
    follower._begin_loss_recovery.assert_not_called()
    follower._publish_feedback.assert_not_called()


def test_registered_loss_deadline_is_one_shot_and_starts_recovery_once():
    """A registered target is not replaced by a stranger after a timeout."""
    follower = SimpleNamespace(
        _loss_timer=Mock(),
        _active_goal=object(),
        _settings=SimpleNamespace(observation_loss_debounce_s=0.75),
        _last_target_received_s=4.0,
        _state=FollowState.TRACKING,
        _target_mode=FollowPerson.Goal.REGISTERED_PERSON,
        _now_seconds=Mock(return_value=5.0),
        _begin_loss_recovery=Mock(),
        _publish_feedback=Mock(),
    )
    follower._check_visible_target_loss = (
        lambda now: PersonFollowerNode._check_visible_target_loss(follower, now))
    follower._begin_loss_recovery.side_effect = lambda _now: setattr(
        follower,
        '_state',
        FollowState.RECOVERING,
    )

    PersonFollowerNode._on_loss_timer(follower)
    PersonFollowerNode._on_loss_timer(follower)

    assert follower._loss_timer.cancel.call_count == 2
    follower._loss_timer.reset.assert_not_called()
    follower._begin_loss_recovery.assert_called_once_with(5.0)
    follower._publish_feedback.assert_called_once_with()


def test_cancel_guard_starts_stopping_only_the_requested_active_goal():
    """The cancel event replaces polling ``is_cancel_requested``."""
    active_goal = object()
    follower = SimpleNamespace(
        _active_goal=active_goal,
        _cancel_requested_goal=active_goal,
        _cancel_follow_action=Mock(),
    )

    PersonFollowerNode._on_cancel_guard(follower)

    assert follower._cancel_requested_goal is active_goal
    follower._cancel_follow_action.assert_called_once_with(
        'follow action canceled'
    )
