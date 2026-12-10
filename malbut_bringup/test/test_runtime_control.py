"""Fixed dependencies, map ownership, and idle transitions without a robot."""

import json
import math
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

from geometry_msgs.msg import PoseWithCovarianceStamped, TransformStamped
from malbut_interfaces.msg import MissionStatus, SystemState
from nav2_msgs.srv import LoadMap, ManageLifecycleNodes
import pytest
from std_srvs.srv import Trigger
from lifecycle_msgs.msg import State

from malbut_bringup.runtime_control import RuntimeControl, required_groups
from malbut_bringup.nav2_stack import MOTION_NODES, PLANNING_NODES
from malbut_bringup import runtime_control


def test_shutdown_joins_callbacks_before_destroying_ros_entities(monkeypatch):
    events = []
    node = Mock()
    node.destroy_node.side_effect = lambda: events.append('destroy node')
    executor = Mock()
    executor.shutdown.side_effect = lambda: events.append('stop executor')
    executor._executor.shutdown.side_effect = lambda **_: events.append('join workers')
    monkeypatch.setattr(runtime_control, 'RuntimeControl', lambda: node)
    monkeypatch.setattr(runtime_control, 'MultiThreadedExecutor', lambda **_: executor)
    monkeypatch.setattr(runtime_control.signal, 'signal', Mock())
    monkeypatch.setattr(runtime_control.rclpy, 'init', Mock())
    monkeypatch.setattr(runtime_control.rclpy, 'ok', lambda: False)
    runtime_control.main()
    assert events == ['stop executor', 'join workers', 'destroy node']
    executor._executor.shutdown.assert_called_once_with(wait=True)


@pytest.mark.parametrize('capabilities,expected', [
    ([], set()),
    (['speech', 'fall_confirmation'], set()),
    (['manual_drive'], {'motion'}),
    (['relocalize'], {'motion'}),
    (['fall_approach'], {'motion', 'planning'}),
    (['follow_person'], {'motion', 'planning', 'person_perception'}),
    (['compute_path_to_pose'], {'planning'}),
    (['spin'], {'motion'}),
    (['backup'], {'motion'}),
    (['follow_waypoints'], {'motion', 'planning'}),
    (['patrol'], {'motion', 'planning', 'patrol_inputs'}),
    (['autoslam'], set()),
    (['recovery'], set()),
])
def test_fixed_dependencies(capabilities, expected):
    assert required_groups(capabilities) == expected


def test_fall_rules_do_not_keep_motion_awake_between_actual_missions():
    assert required_groups(['fall_confirmation']) == set()
    assert required_groups(['fall_approach', 'manual_drive']) == {'motion', 'planning'}
    assert required_groups(['manual_drive']) == {'motion'}
    assert required_groups([]) == set()


def _runtime():
    node = object.__new__(RuntimeControl)
    node._lock = Lock()
    node.timeout = 1.0
    node.startup_state_response_timeout = 1.0
    node._data_lock = Lock()
    node._report_lock = Lock()
    node._pending_reports = {}
    node._capabilities = set()
    node._have_state = True
    node._synced_demand = None
    node._checking_demand = None
    node._overlap_follow_inputs = False
    node._sync_retry_at = None
    node._verify_requested = False
    node._ready_groups = set()
    node._group_errors = {}
    node._preparations = []
    node._demand_changed = Mock()
    node._closing = False
    node._initialized = True
    node._configured = set()
    node._map_initialized = True
    node._uncertain = False
    node._pending_command = None
    node._pending_restore = None
    node._map_rollback = None
    node._mapping = False
    node._mapping_ready = False
    node._recovery_pending = False
    node._active = {'motion': False, 'planning': False}
    node._processing_active = {
        service: False for services in runtime_control.PROCESSING_GROUPS.values()
        for service in services}
    node._processing_clients = {name: Mock() for name in node._processing_active}
    node._processing_pending = {}
    for client in node._processing_clients.values():
        future = runtime_control.Future()
        future.set_result(SimpleNamespace(success=True))
        client.call_async.return_value = future
    node._process_group = Mock()
    node._managers = {'motion': 'motion', 'planning': 'planning'}
    node._manager_states = {
        'motion': 'motion state', 'planning': 'planning state',
        'localization': 'localization state',
    }
    node._node_states = {name: (name, None) for name in (*MOTION_NODES, *PLANNING_NODES)}
    node._localization = 'localization'
    node._localization_started = True
    node._localization_active = True
    node._usage = Mock()
    node._pose = PoseWithCovarianceStamped()
    node._pose_sequence = node._cached_pose_sequence = 1
    node._pose_not_before_ns = 0
    node.get_clock = Mock()
    node.get_clock.return_value.now.return_value.nanoseconds = 0
    node._cached_map_odom = TransformStamped()
    node._cached_map_odom.transform.rotation.w = 1.0
    node.map_path = '/maps/selected.yaml'
    node.map_selection_file = ''
    node.default_map = '/maps/default.yaml'
    node.blank_map = '/maps/blank_map.yaml'
    node._publish_map = Mock()
    node._map_provider = Mock()
    node._wait_map_tf = Mock()
    node._wait_amcl_pose = Mock()
    node._manage = Mock()
    node._group_active = Mock(side_effect=lambda group: node._active[group])
    node.get_logger = Mock()
    node.tf = Mock()
    node.tf.lookup_transform.return_value = TransformStamped()
    return node


def _prepare(node, capability):
    operation = node._prepare(capability, Trigger.Request(), Trigger.Response())
    try:
        operation.send(None)
    except StopIteration as finished:
        return finished.value
    node._on_demand_changed()
    if getattr(node, '_module_workers', None) is not None and node._verify_requested:
        node._on_demand_changed()
    with pytest.raises(StopIteration) as finished:
        operation.send(None)
    return finished.value.value


def test_canceled_preparation_does_not_block_another_capability():
    node = _runtime()
    canceled = node._prepare('follow_person', Trigger.Request(), Trigger.Response())
    canceled.send(None)  # No worker/transition lock is held.
    assert not node._preparations[0][3].done()
    node._state(SystemState(active_foreground_missions=[MissionStatus(
        capability_id='manual_drive', state=MissionStatus.RUNNING)]))
    assert _prepare(node, 'manual_drive').success
    node._manage.assert_called_once_with('motion', ManageLifecycleNodes.Request.RESUME,
                                         confirm_state=True)
    assert len(node._preparations) == 1  # The old RPC did not delay this result.
    node._closing = True
    node._resolve_preparations()
    with pytest.raises(StopIteration) as finished:
        canceled.send(None)
    assert not finished.value.value.success


def test_preparation_waits_for_state_and_completed_dependencies():
    node = _runtime()
    operation = node._prepare('manual_drive', Trigger.Request(), Trigger.Response())
    operation.send(None)
    pending = node._preparations[0][3]
    assert not pending.done()
    node._state(SystemState(active_foreground_missions=[MissionStatus(
        capability_id='manual_drive', state=MissionStatus.RUNNING)]))
    node._resolve_preparations()
    assert not pending.done()  # Seeing demand alone is insufficient.
    node._on_demand_changed()
    with pytest.raises(StopIteration) as finished:
        operation.send(None)
    assert finished.value.value.success


def test_missing_demand_preparation_expires_without_transition(monkeypatch):
    node = _runtime()
    now = [0.0]
    monkeypatch.setattr(runtime_control.time, 'monotonic', lambda: now[0])
    operation = node._prepare('follow_person', Trigger.Request(), Trigger.Response())
    operation.send(None)
    assert not node._preparations[0][3].done()
    now[0] = 2.0
    node._resolve_preparations()
    with pytest.raises(StopIteration) as finished:
        operation.send(None)
    assert not finished.value.value.success
    node._manage.assert_not_called()


def test_repeated_manager_state_only_notifies_when_demand_changes():
    node = _runtime()
    node._have_state = False
    node._state(SystemState())
    node._state(SystemState())
    assert node._demand_changed.trigger.call_count == 1
    running = SystemState(active_foreground_missions=[MissionStatus(
        mission_id='first', capability_id='follow_person', state=MissionStatus.RUNNING)])
    node._state(running)
    node._state(running)
    # Another owner of the same feature and CANCELING do not change demand.
    running.active_background_missions = [MissionStatus(
        mission_id='second', capability_id='follow_person', state=MissionStatus.RUNNING)]
    running.active_foreground_missions[0].state = MissionStatus.CANCELING
    node._state(running)
    running.active_foreground_missions = []
    node._state(running)
    assert node._demand_changed.trigger.call_count == 2
    node._state(SystemState())
    assert node._demand_changed.trigger.call_count == 3


def test_periodic_tick_keeps_tf_refresh_without_dependency_calculation(monkeypatch):
    node = _runtime()
    node._refresh_map_odom = Mock()
    calculate = Mock(wraps=required_groups)
    monkeypatch.setattr(runtime_control, 'required_groups', calculate)
    node._capabilities = {'manual_drive'}
    node._on_demand_changed()
    for _ in range(6):
        node._tick()
    # Periodic TF work must not query lifecycle or recalculate dependencies.
    assert calculate.call_count == 1
    assert node._refresh_map_odom.call_count == 6
    assert node._manage.call_count == 1


def test_initialization_reconciles_state_received_before_it_is_ready():
    node = _runtime()
    node._initialized = False
    node._node_states = {}
    node._refresh_map_odom = Mock()
    node._state(SystemState(active_foreground_missions=[
        MissionStatus(capability_id='manual_drive')]))
    node._on_demand_changed()
    node._manage.assert_not_called()
    node._tick()
    assert node._initialized and node._active['motion']


def test_changed_demand_during_transition_is_not_lost():
    node = _runtime()
    node._capabilities = {'manual_drive'}
    node._manage.side_effect = lambda *_, **__: node._state(SystemState())
    node._on_demand_changed()
    assert node._active['motion']
    node._manage.side_effect = None
    node._on_demand_changed()
    assert not node._active['motion']
    assert node._manage.call_count == 2


def test_start_and_cancel_coalesce_before_activation(monkeypatch):
    node = _runtime()
    node._sync()
    calculate = Mock(wraps=required_groups)
    monkeypatch.setattr(runtime_control, 'required_groups', calculate)
    node._state(SystemState(active_foreground_missions=[
        MissionStatus(capability_id='follow_person')]))
    node._state(SystemState())
    node._on_demand_changed()
    calculate.assert_not_called()
    node._manage.assert_not_called()


def test_partial_wake_does_not_cache_the_previous_idle_demand():
    node = _runtime()
    node._sync()
    node._capabilities = {'follow_person'}
    node._manage.side_effect = [None, RuntimeError('planner preparation failed')]
    node._sync()
    assert 'preparation failed' in node._group_errors['planning']
    assert 'planning' not in node._ready_groups
    assert node._active['motion']
    node._manage.side_effect = None
    node._capabilities = set()
    node._sync()
    assert not node._active['motion']
    node._manage.assert_called_with('motion', ManageLifecycleNodes.Request.PAUSE,
                                    confirm_state=True)


def test_map_selection_does_not_run_startup_pose_restore(tmp_path):
    node = _runtime()
    path = tmp_path / 'map.yaml'
    path.write_text('image: home.pgm\n')
    node._reset_localization = Mock()
    reply = node._load_map(LoadMap.Request(map_url=str(path)), LoadMap.Response())
    assert reply.result == LoadMap.Response.RESULT_SUCCESS
    node._map_provider.assert_called_once_with(str(path), restore_on_start=False)
    assert not node._active['motion']
    node._manage.assert_not_called()


def test_selecting_active_map_is_idempotent(tmp_path):
    node = _runtime()
    path = tmp_path / 'home.yaml'
    path.write_text('image: home.pgm\n')
    node.map_path = str(path)
    reply = node._load_map(LoadMap.Request(map_url=str(path)), LoadMap.Response())
    assert reply.result == LoadMap.Response.RESULT_SUCCESS
    node._map_provider.assert_not_called()
    node._manage.assert_not_called()


@pytest.mark.parametrize('capability', ['relocalize', 'patrol'])
def test_blank_map_denies_saved_map_only_missions_without_waking_groups(capability):
    node = _runtime()
    node.map_path = node.blank_map
    node._capabilities = {capability}
    response = _prepare(node, capability)
    assert not response.success
    assert response.message == runtime_control.SAVED_MAP_REQUIRED
    node._on_demand_changed()  # Manager state may arrive before or after the RPC.
    node._manage.assert_not_called()
    assert not any(node._active.values())
    node.map_path = '/maps/ordinary_all_free.yaml'
    assert _prepare(node, capability).success


def test_blank_map_keeps_follow_person_dependencies():
    node = _runtime()
    node.map_path = node.blank_map
    node._capabilities = {'follow_person'}
    assert _prepare(node, 'follow_person').success
    assert node._ready_groups == {'motion', 'planning', 'person_perception'}


def test_live_admission_reports_current_policy_in_all_phases():
    node = _runtime()

    def check():
        return node._check_saved_map(Trigger.Request(), Trigger.Response())

    node._map_initialized = False
    assert check().message == runtime_control.MAP_SWITCHING
    node._map_initialized = True
    node.map_path = node.blank_map
    assert check().message == runtime_control.SAVED_MAP_REQUIRED
    node.map_path = '/maps/saved.yaml'
    assert check().success
    node._mapping = True
    assert check().message == runtime_control.MAP_SWITCHING
    node._uncertain = True
    assert not check().success


@pytest.mark.parametrize('late_reply', [False, True])
def test_failed_hot_swap_restores_old_provider_once(tmp_path, late_reply):
    node = _runtime()
    target = tmp_path / 'new.yaml'
    target.write_text('image: new.pgm\n')
    old, pose = node.map_path, node._pose
    reply = runtime_control.Future()
    node._reset_localization = Mock()

    def load(path, saved_pose=None, *, restore_on_start):
        assert not restore_on_start
        if path == str(target):
            node._map_initialized = False
            if late_reply:
                node._uncertain = True
                node._pending_command = (object(), object(), reply)
            raise RuntimeError('first load failed or timed out')
        assert path == old and saved_pose is pose
        node.map_path = path
        node._map_initialized = True

    node._map_provider.side_effect = load
    answer = node._load_map(LoadMap.Request(map_url=str(target)), LoadMap.Response())
    assert answer.result == LoadMap.Response.RESULT_UNDEFINED_FAILURE
    if late_reply:
        node._tick()
        assert node._map_provider.call_count == 1
        reply.set_result(LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
        node._tick()
    node._tick()
    assert node._map_provider.call_count == 2
    assert node._map_rollback is None and node._map_initialized
    assert node.map_path == old


def test_motion_preparation_completes_before_unrelated_planning_read():
    node = _runtime()
    node._capabilities = {'manual_drive', 'compute_path_to_pose'}
    response = Trigger.Response()
    future = runtime_control.Future()
    node._preparations.append(('manual_drive', response, float('inf'), future))

    def check_active(group):
        if group == 'planning':
            assert future.done() and future.result().success
            raise RuntimeError('planner readback failed')
        return True

    node._group_active.side_effect = check_active
    node._on_demand_changed()
    assert future.result().success


def test_new_motion_demand_interrupts_only_the_planner_read():
    node = _runtime()
    old = frozenset({'compute_path_to_pose'})
    node._checking_demand = (old, False)
    node._capabilities = set(old) | {'manual_drive'}
    node._preparations.append(('manual_drive', Trigger.Response(), float('inf'),
                               runtime_control.Future()))
    client = Mock()
    future = runtime_control.Future()
    client.call_async.return_value = future
    with pytest.raises(runtime_control.MotionPreparationPending):
        node._call(client, Trigger.Request(), 'planning', read_only=True,
                   interrupt=node._prioritize_motion)
    assert not future.done()
    client.remove_pending_request.assert_called_once_with(future)
    assert not node._uncertain and node._pending_command is None


def test_motion_overtakes_slow_processing_without_reversing_in_flight_request():
    node = _runtime()
    node._process_group = RuntimeControl._process_group.__get__(node)
    node._capabilities = {'follow_person'}
    detector = runtime_control.PROCESSING_GROUPS['person_perception'][-1]
    client = node._processing_clients[detector]
    pending = runtime_control.Future()
    manual = runtime_control.Future()

    def start_detector(_request):
        node._capabilities = {'manual_drive'}
        node._preparations.append(
            ('manual_drive', Trigger.Response(), float('inf'), manual))
        return pending

    client.call_async.side_effect = start_detector
    node._on_demand_changed()
    assert not manual.done() and not pending.done()
    assert node._processing_pending[detector] == (True, pending)
    client.call_async.assert_called_once()
    client.remove_pending_request.assert_not_called()

    node._on_demand_changed()
    assert manual.result().success
    assert not pending.done()
    assert node._active == {'motion': True, 'planning': True}
    client.call_async.assert_called_once()  # No disable while enable is unconfirmed.

    client.call_async.side_effect = None
    node._demand_changed.reset_mock()
    pending.set_result(SimpleNamespace(success=True))
    node._demand_changed.trigger.assert_called_once()
    node._on_demand_changed()
    assert [call.args[0].data for call in client.call_async.call_args_list] == [True, False]
    assert not node._processing_pending
    assert node._active == {'motion': True, 'planning': False}


def test_hot_saved_map_load_waits_for_user_pose_without_sending_goal():
    node = _runtime()
    node._relocalize = Mock()
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    RuntimeControl._map_provider(node, '/maps/new.yaml', restore_on_start=False)
    node._relocalize.send_goal_async.assert_not_called()
    node._manage.assert_not_called()
    assert node._map_initialized and node._pose is None
    node._capabilities = {'follow_person'}
    response = _prepare(node, 'follow_person')
    assert not response.success
    assert '로봇 위치를 먼저' in response.message


def test_amcl_sample_older_than_map_change_cannot_be_used():
    node = _runtime()
    node._pose = None
    node._pose_not_before_ns = 2_000_000_000
    node._refresh_map_odom = Mock()
    pose = PoseWithCovarianceStamped()
    pose.header.stamp.sec = 1
    node._receive_pose(pose)
    assert node._pose is None
    pose.header.stamp.sec = 3
    node._receive_pose(pose)
    assert node._pose is pose


def test_wake_follow_dependencies_and_pause_dependents_first():
    node = _runtime()
    node._capabilities = {'follow_person'}
    node._sync()
    resume, pause = ManageLifecycleNodes.Request.RESUME, ManageLifecycleNodes.Request.PAUSE
    assert [call.args for call in node._manage.call_args_list] == [
        ('motion', resume), ('planning', resume)]
    node._wait_amcl_pose.assert_not_called()
    node._process_group.assert_any_call('person_perception', True, wait=False, defer=True)
    node._manage.reset_mock()
    node._capabilities = set()
    node._sync()
    assert [call.args for call in node._manage.call_args_list] == [
        ('planning', pause), ('motion', pause)]
    assert node._localization_active


def test_shared_planning_stays_active_until_its_last_mission_finishes():
    node = _runtime()
    node._capabilities = {'follow_person', 'compute_path_to_pose'}
    node._sync()
    node._manage.reset_mock()
    node._capabilities = {'compute_path_to_pose'}
    node._sync()
    node._manage.assert_called_once_with('motion', ManageLifecycleNodes.Request.PAUSE,
                                         confirm_state=True)
    assert node._active == {'motion': False, 'planning': True}
    node._manage.reset_mock()
    node._capabilities = set()
    node._sync()
    node._manage.assert_called_once_with('planning', ManageLifecycleNodes.Request.PAUSE,
                                         confirm_state=True)


def test_processing_wake_receivers_first_and_stop_detector_first():
    node = _runtime()
    calls = []
    for name, client in node._processing_clients.items():
        client.call_async.side_effect = lambda request, name=name: (
            calls.append((name, request.data)) or
            node._processing_clients[name].call_async.return_value)
    services = runtime_control.PROCESSING_GROUPS['person_perception']
    RuntimeControl._process_group(node, 'person_perception', True)
    assert calls == [(name, True) for name in services]
    assert all(node._processing_active[name] for name in services)
    calls.clear()
    RuntimeControl._process_group(node, 'person_perception', False)
    assert calls == [(name, False) for name in reversed(services)]
    assert not any(node._processing_active.values())


def test_follow_processing_can_discover_its_services_during_navigation_wake():
    node = _runtime()
    node._process_group = RuntimeControl._process_group.__get__(node)
    node._capabilities = {'follow_person'}
    detector = runtime_control.PROCESSING_GROUPS['person_perception'][-1]
    client = node._processing_clients[detector]
    client.service_is_ready.return_value = False

    def resume(group, command, *, confirm_state):
        assert confirm_state
        if group == 'motion' and command == ManageLifecycleNodes.Request.RESUME:
            client.call_async.assert_not_called()
            client.service_is_ready.return_value = True

    node._manage.side_effect = resume
    assert _prepare(node, 'follow_person').success
    client.call_async.assert_called_once()


def test_canceled_follow_cleans_up_camera_even_when_nav2_is_unconfirmed():
    node = _runtime()
    node._process_group = RuntimeControl._process_group.__get__(node)
    node._uncertain = True
    detector = runtime_control.PROCESSING_GROUPS['person_perception'][-1]
    client = node._processing_clients[detector]
    enable_reply = runtime_control.Future()
    node._processing_pending[detector] = (True, enable_reply)

    node._on_demand_changed()
    client.call_async.assert_not_called()
    assert node._sync_retry_at is not None
    enable_reply.set_result(SimpleNamespace(success=True))
    node._on_demand_changed()
    client.call_async.assert_called_once()
    assert not client.call_async.call_args.args[0].data
    assert not node._processing_active[detector]
    assert node._uncertain
    node._manage.assert_not_called()


def test_refused_processing_reply_does_not_bypass_retry_delay():
    node = _runtime()
    refused = runtime_control.Future()
    refused.set_result(SimpleNamespace(success=False))
    node._processing_changed(refused)
    node._demand_changed.trigger.assert_not_called()

    acknowledged = runtime_control.Future()
    acknowledged.set_result(SimpleNamespace(success=True))
    node._processing_changed(acknowledged)
    node._demand_changed.trigger.assert_called_once()


def test_partial_processing_wake_is_kept_for_cleanup_after_failure():
    node = _runtime()
    services = runtime_control.PROCESSING_GROUPS['person_perception']
    node._processing_clients[services[1]].service_is_ready.return_value = False
    with pytest.raises(RuntimeError, match='unavailable'):
        RuntimeControl._process_group(node, 'person_perception', True)
    assert node._processing_active[services[0]]
    assert not any(node._processing_active[name] for name in services[1:])
    node._processing_clients[services[1]].service_is_ready.return_value = True
    RuntimeControl._process_group(node, 'person_perception', False)
    assert not any(node._processing_active.values())


def test_canceling_mission_keeps_dependencies_and_pending_mission_does_not():
    node = _runtime()
    message = SystemState()
    message.active_foreground_missions = [MissionStatus(
        mission_id='old', capability_id='follow_person', state=MissionStatus.CANCELING)]
    message.pending_missions = [MissionStatus(mission_id='new', capability_id='autoslam')]
    node._state(message)
    assert node._capabilities_now() == {'follow_person'}
    node._sync()
    assert all(node._active.values())


def test_idle_and_wake_never_reset_or_reactivate_amcl():
    node = _runtime()
    node._capabilities = {'follow_person'}
    node._sync()
    node._capabilities = set()
    node._sync()
    node._capabilities = {'follow_person'}
    node._sync()
    assert node._localization_active
    assert all(call.args[0] != 'localization' for call in node._manage.call_args_list)
    node._wait_amcl_pose.assert_not_called()


def test_recovery_yields_lifecycle_control_even_after_an_unconfirmed_transition():
    node = _runtime()
    node._uncertain = True
    node._capabilities = {'recovery'}
    node._active = {'motion': True, 'planning': True}
    reply = _prepare(node, 'recovery')
    assert reply.success
    node._manage.assert_not_called()
    assert node._active == {'motion': True, 'planning': True}


def test_finished_recovery_reads_actual_state_before_sleeping_or_waking():
    node = _runtime()
    node._uncertain = True
    message = SystemState(active_foreground_missions=[
        MissionStatus(capability_id='recovery', state=MissionStatus.RUNNING)])
    node._state(message)
    node._state(SystemState())
    node._call = Mock(return_value=SimpleNamespace(
        success=True, current_state=SimpleNamespace(id=State.PRIMARY_STATE_ACTIVE)))
    node._sync()
    assert not node._uncertain and not node._recovery_pending
    assert [call.args for call in node._manage.call_args_list] == [
        ('planning', ManageLifecycleNodes.Request.PAUSE),
        ('motion', ManageLifecycleNodes.Request.PAUSE)]
    assert node._localization_active
    assert node._call.call_count == len(MOTION_NODES) + len(PLANNING_NODES) + 3


def test_incomplete_manual_recovery_never_claims_dependencies_are_ready():
    node = _runtime()
    node._recovery_pending = True
    node._call = Mock(return_value=SimpleNamespace(
        success=True, current_state=SimpleNamespace(id=State.PRIMARY_STATE_UNCONFIGURED)))
    with pytest.raises(RuntimeError, match='inconsistent'):
        node._sync()
    assert node._uncertain
    node._manage.assert_not_called()
    node._report_usage()
    assert not json.loads(node._usage.publish.call_args.args[0].data)['ready']


def test_autoslam_has_no_costmap_consumers_until_its_map_is_ready():
    node = _runtime()
    node._capabilities = {'autoslam'}
    node._sync()
    assert node._active == {'motion': False, 'planning': False}
    node._manage.assert_not_called()
    assert node._localization_active
    assert required_groups({'autoslam'}, mapping_ready=True) == {'motion', 'planning'}
    assert required_groups(set(), mapping_ready=True) == {'motion', 'planning'}


def test_relocalize_can_start_without_the_pose_it_will_initialize():
    node = _runtime()
    node._capabilities = {'relocalize'}
    node._pose = None
    node._wait_amcl_pose.side_effect = RuntimeError('no initial estimate')
    node._sync()
    node._wait_amcl_pose.assert_not_called()
    assert node._active == {'motion': True, 'planning': False}
    assert [call.args for call in node._manage.call_args_list] == [
        ('motion', ManageLifecycleNodes.Request.RESUME)]


def test_incomplete_mapping_restore_cannot_admit_new_navigation():
    node = _runtime()
    node._mapping = True
    node._mapping_ready = False
    node._capabilities = {'navigate_to_pose'}
    with pytest.raises(RuntimeError, match='handoff has not finished'):
        node._sync()
    node._manage.assert_not_called()


def test_failed_mapping_ready_does_not_leave_a_consumer_wake_request():
    node = _runtime()
    node._mapping = True
    node._map_initialized = False
    node._sync = Mock(side_effect=RuntimeError('SLAM TF unavailable'))
    response = node._ready_mapping(Trigger.Request(), Trigger.Response())
    assert not response.success
    assert not node._mapping_ready
    assert required_groups({'autoslam'}, node._mapping_ready) == set()
    node._publish_map.assert_called_once_with(False, 'SLAM TF unavailable')
    assert not json.loads(node._usage.publish.call_args.args[0].data)['ready']


def test_mapping_ready_returns_group_failure_even_if_sync_returned_normally():
    node = _runtime()
    node._mapping = True
    node._capabilities = {'autoslam'}

    def check_active(group):
        if group == 'planning':
            raise RuntimeError('planner rejected activation')
        return True

    node._group_active.side_effect = check_active
    response = node._ready_mapping(Trigger.Request(), Trigger.Response())
    assert not response.success and 'planner rejected activation' in response.message
    assert not node._mapping_ready
    assert not any(call.args[0] for call in node._publish_map.call_args_list)


def test_idle_keeps_map_geometry_without_waking_navigation():
    node = _runtime()
    node._sync()
    node._manage.assert_not_called()
    assert node._active == {'motion': False, 'planning': False}
    assert node._localization_active


def test_path_preview_wakes_only_planning_and_returns_to_idle():
    node = _runtime()
    node._capabilities = {'compute_path_to_pose'}
    node._sync()
    assert node._active == {'motion': False, 'planning': True}
    assert [call.args for call in node._manage.call_args_list] == [
        ('planning', ManageLifecycleNodes.Request.RESUME)]
    node._capabilities = set()
    node._sync()
    assert node._active == {'motion': False, 'planning': False}
    assert node._manage.call_args.args == ('planning', ManageLifecycleNodes.Request.PAUSE)


def test_mapping_resets_old_map_before_action_starts_slam():
    node = _runtime()
    node._capabilities = {'autoslam'}
    node._active['planning'] = True
    response = node._start_mapping(Trigger.Request(), Trigger.Response())
    assert response.success
    assert [call.args for call in node._manage.call_args_list] == [
        ('planning', ManageLifecycleNodes.Request.PAUSE),
        ('localization', ManageLifecycleNodes.Request.RESET)]
    assert node._mapping and not node._mapping_ready
    assert not hasattr(node, 'slam')
    node._manage.reset_mock()
    node._ready_mapping(Trigger.Request(), Trigger.Response())
    assert 'planning' in required_groups(node._capabilities_now(), node._mapping_ready)


def test_mapping_cannot_switch_under_another_motion_mission():
    node = _runtime()
    node._capabilities = {'follow_person'}
    response = node._start_mapping(Trigger.Request(), Trigger.Response())
    assert not response.success
    node._manage.assert_not_called()


def test_paused_localization_is_resumed_before_reset():
    node = _runtime()
    node._localization_active = False
    node._reset_localization()
    assert [call.args for call in node._manage.call_args_list] == [
        ('localization', ManageLifecycleNodes.Request.RESUME),
        ('localization', ManageLifecycleNodes.Request.RESET)]
    assert not node._localization_started


def test_reset_invalidates_in_flight_tf_work_from_the_previous_map():
    node = _runtime()
    before = node._pose_sequence

    def replaced_during_lookup(_pose):
        # Model a reset while _refresh_map_odom is outside the data lock doing
        # a TF lookup. Its old result must not repopulate the cleared cache.
        node._reset_localization()
        return TransformStamped()

    node._cached_pose_sequence = -1
    node._map_odom_from_pose = replaced_during_lookup
    node._refresh_map_odom()
    assert node._pose_sequence > before
    assert node._pose is None
    assert node._cached_map_odom is None
    assert node._cached_pose_sequence == -1


def test_mapping_restores_selected_map_without_auto_resuming_navigation():
    node = _runtime()
    node._mapping = node._mapping_ready = True
    node._active['planning'] = True
    node._restore_pose = node._pose
    node._map_odom = TransformStamped()
    node._map_odom.transform.rotation.w = 1.0
    response = node._stop_mapping(Trigger.Request(), Trigger.Response())
    assert response.success
    assert node._map_provider.call_args.args[0] == '/maps/selected.yaml'
    assert not node._active['planning']
    assert not node._mapping


def test_restore_uses_continuous_odometry_not_slams_new_origin():
    node = _runtime()
    node._restore_pose = node._pose
    node._map_odom = TransformStamped()
    old = node._map_odom.transform
    old.translation.x = 3.0
    old.rotation.z, old.rotation.w = math.sin(math.pi / 4), math.cos(math.pi / 4)
    current = TransformStamped()
    current.transform.translation.x = 2.0
    current.transform.rotation.w = 1.0
    node.tf.lookup_transform.return_value = current
    pose = node._pose_after_mapping()
    assert pose.pose.pose.position.x == pytest.approx(3.0)
    assert pose.pose.pose.position.y == pytest.approx(2.0)
    assert pose.pose.pose.orientation.z == pytest.approx(math.sin(math.pi / 4))


def test_mapping_handoff_uses_amcl_pose_not_cached_slam_transform():
    node = _runtime()
    node._pose.header.frame_id = 'map'
    node._pose.pose.pose.position.x = 1.2
    node._pose.pose.pose.orientation.w = 1.0
    odom = TransformStamped()
    odom.transform.translation.x = 0.8
    odom.transform.rotation.w = 1.0
    node.tf.lookup_transform.return_value = odom
    result = node._map_odom_from_pose()
    assert result.transform.translation.x == pytest.approx(0.4)
    assert node.tf.lookup_transform.call_args.args[:2] == ('odom', 'base_footprint')


def test_long_idle_handoff_does_not_need_expired_pose_timestamp_tf():
    """Preserved map/odom state outlives TF's finite history buffer."""
    node = _runtime()
    node._capabilities = {'autoslam'}
    node._cached_map_odom.transform.translation.x = 0.4
    node.tf.lookup_transform.side_effect = RuntimeError('old TF was evicted')
    response = node._start_mapping(Trigger.Request(), Trigger.Response())
    assert response.success
    assert node._map_odom.transform.translation.x == pytest.approx(0.4)
    node.tf.lookup_transform.assert_not_called()


def test_invalid_map_and_busy_map_selection_do_not_reset_live_nodes(tmp_path):
    node = _runtime()
    request = LoadMap.Request(map_url=str(tmp_path / 'absent.yaml'))
    reply = node._load_map(request, LoadMap.Response())
    assert reply.result == LoadMap.Response.RESULT_MAP_DOES_NOT_EXIST
    node._capabilities = {'manual_drive'}
    reply = node._load_map(request, LoadMap.Response())
    assert reply.result == LoadMap.Response.RESULT_UNDEFINED_FAILURE
    node._manage.assert_not_called()
    node._publish_map.assert_not_called()
    node._usage.publish.assert_not_called()


def test_ready_without_mapping_does_not_clear_the_valid_map_status():
    node = _runtime()
    response = node._ready_mapping(Trigger.Request(), Trigger.Response())
    assert not response.success
    assert node._map_initialized
    node._publish_map.assert_not_called()


def test_failed_lifecycle_never_reports_prepared():
    node = _runtime()
    node._capabilities = {'manual_drive'}
    node._manage.side_effect = RuntimeError('transition failed')
    response = _prepare(node, 'manual_drive')
    assert not response.success
    assert 'transition failed' in response.message


def test_map_load_failure_does_not_publish_ready():
    node = _runtime()
    node._initial_pose = object()
    node._map_server = object()
    node._call = Mock(return_value=SimpleNamespace(
        result=LoadMap.Response.RESULT_INVALID_MAP_DATA))
    with pytest.raises(RuntimeError, match='map_server rejected'):
        RuntimeControl._map_provider(node, node.map_path)
    assert not node._map_initialized
    node._publish_map.assert_called_once_with(False, 'preparing map provider')
    node._report_usage()
    assert not json.loads(node._usage.publish.call_args.args[0].data)['ready']
    node._capabilities = {'navigate_to_pose'}
    node._sync()
    assert 'map provider unavailable' in node._group_errors['planning']
    node._manage.assert_not_called()


def test_only_successful_map_load_updates_last_selection(tmp_path):
    from malbut_bringup.map_selection import remembered_map

    node = _runtime()
    selected = tmp_path / 'selected.yaml'
    selected.write_text('image: home.pgm\n')
    node.map_selection_file = str(tmp_path / 'last.txt')
    node._relocalize = None
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    RuntimeControl._map_provider(node, str(selected))
    assert node._map_initialized
    assert remembered_map(node.map_selection_file) == str(selected)

    node._call.return_value = LoadMap.Response(result=LoadMap.Response.RESULT_INVALID_MAP_DATA)
    with pytest.raises(RuntimeError, match='map_server rejected'):
        RuntimeControl._map_provider(node, str(tmp_path / 'failed.yaml'))
    assert remembered_map(node.map_selection_file) == str(selected)


def test_selection_write_failure_does_not_break_loaded_map(monkeypatch):
    node = _runtime()
    node._relocalize = None
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    monkeypatch.setattr(runtime_control, 'remember_map', Mock(side_effect=OSError('read-only')))
    RuntimeControl._map_provider(node, node.map_path)
    assert node._map_initialized
    node.get_logger().warning.assert_called_once()
    assert node._publish_map.call_args.args[0] is True


def test_saved_map_waits_for_late_pose_restore_server(monkeypatch):
    node = _runtime()
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    finished = SimpleNamespace(done=lambda: True, result=lambda: SimpleNamespace(
        result=SimpleNamespace(success=True, message='pose restored')))
    handle = SimpleNamespace(accepted=True, get_result_async=lambda: finished)
    accepted = SimpleNamespace(done=lambda: True, result=lambda: handle)
    node._relocalize = Mock()
    node._relocalize.server_is_ready.side_effect = [False, False, True]
    node._relocalize.send_goal_async.return_value = accepted
    monkeypatch.setattr(runtime_control.time, 'sleep', Mock())
    RuntimeControl._map_provider(node, node.map_path)
    assert node._relocalize.server_is_ready.call_count == 3
    node._relocalize.send_goal_async.assert_called_once()
    assert node._map_initialized
    node._sync()
    assert not node._active['motion']


def test_missing_pose_restore_server_is_not_silently_reported_ready(monkeypatch):
    node = _runtime()
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    node._relocalize = Mock()
    node._relocalize.server_is_ready.return_value = False
    now = [0.0]
    monkeypatch.setattr(runtime_control.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(runtime_control.time, 'sleep',
                        lambda seconds: now.__setitem__(0, now[0] + seconds))
    with pytest.raises(RuntimeError, match='pose restore: Action server unavailable'):
        RuntimeControl._map_provider(node, node.map_path)
    assert not node._map_initialized
    assert node._synced_demand is None
    node._relocalize.send_goal_async.assert_not_called()
    assert all(not call.args[0] for call in node._publish_map.call_args_list)


@pytest.mark.parametrize('retry_succeeds', (True, False))
def test_startup_get_state_retries_a_lost_reply_with_the_normal_budget(
        monkeypatch, retry_succeeds):
    node = _runtime()
    node._initialized = False
    node._map_initialized = False
    node.timeout = 30.0
    node._refresh_map_odom = Mock()
    client, change = Mock(), Mock()
    first, retry = runtime_control.Future(), runtime_control.Future()
    node._node_states = {'velocity_smoother': (client, change)}
    now, sent = [0.0], []

    def query(_request):
        sent.append(now[0])
        return first if len(sent) == 1 else retry

    def sleep(seconds):
        now[0] += seconds
        # The second read can still succeed if the node needs more than 1 s.
        if retry_succeeds and now[0] >= 3.0 and not retry.done():
            retry.set_result(SimpleNamespace(
                current_state=SimpleNamespace(id=State.PRIMARY_STATE_INACTIVE)))

    client.call_async.side_effect = query
    monkeypatch.setattr(runtime_control.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(runtime_control.time, 'sleep', sleep)
    node._tick()
    assert sent == pytest.approx([0.0, 1.0])
    assert not node._uncertain and not first.done()
    assert node._initialized is retry_succeeds
    change.call_async.assert_not_called()
    if retry_succeeds:
        client.remove_pending_request.assert_called_once_with(first)
        node._map_provider.assert_called_once_with(node.map_path)
    else:
        assert [call.args[0] for call in client.remove_pending_request.call_args_list] == [
            first, retry]
        node._map_provider.assert_not_called()
        assert not node._configured


@pytest.mark.parametrize('applied', (True, False))
def test_lost_configure_reply_needs_inactive_state_before_initialization(monkeypatch, applied):
    node = _runtime()
    node._initialized = node._map_initialized = False
    node._refresh_map_odom = Mock()
    state, change = Mock(), Mock()
    configure = runtime_control.Future()
    change.call_async.return_value = configure
    unconfigured, readback = runtime_control.Future(), runtime_control.Future()
    unconfigured.set_result(SimpleNamespace(current_state=SimpleNamespace(
        id=State.PRIMARY_STATE_UNCONFIGURED)))
    readback.set_result(SimpleNamespace(current_state=SimpleNamespace(
        id=State.PRIMARY_STATE_INACTIVE if applied else State.TRANSITION_STATE_CONFIGURING)))
    state.call_async.side_effect = [unconfigured, readback]
    node._node_states = {'controller_server': (state, change)}

    now = [0.0]
    monkeypatch.setattr(runtime_control.time, 'monotonic', lambda: now[0])

    def wait(future, _label, timeout, **_options):
        if not future.done():
            now[0] += timeout
            raise runtime_control.ResponseTimeout('lost configure reply')
        return future.result()

    node._wait = wait
    node._tick()
    assert node._initialized is applied
    assert node._uncertain is not applied
    change.call_async.assert_called_once()
    if applied:
        change.remove_pending_request.assert_called_once_with(configure)
        node._map_provider.assert_called_once_with(node.map_path)
    else:
        node._tick()
        assert node._pending_command[2] is configure
        change.remove_pending_request.assert_not_called()
        node._map_provider.assert_not_called()
        change.call_async.assert_called_once()


def test_explicit_refusal_takes_precedence_over_matching_state():
    node = _runtime()
    client = Mock()
    future = runtime_control.Future()
    client.call_async.return_value = future
    node._wait = Mock(side_effect=runtime_control.ResponseTimeout('lifecycle timeout'))
    request = ManageLifecycleNodes.Request(command=ManageLifecycleNodes.Request.RESUME)

    def readback(*_):
        future.set_result(ManageLifecycleNodes.Response(success=False))
        return ManageLifecycleNodes.Response(success=True)

    node._read_back_transition = readback
    reply = node._call(client, request, 'resume motion', confirm_state=True)
    assert not reply.success
    client.call_async.assert_called_once_with(request)
    client.remove_pending_request.assert_not_called()


def test_inconclusive_readback_does_not_shorten_the_original_reply_deadline(monkeypatch):
    node = _runtime()
    client = Mock()
    original = runtime_control.Future()
    reply = ManageLifecycleNodes.Response(success=True)
    client.call_async.return_value = original
    request = ManageLifecycleNodes.Request(command=ManageLifecycleNodes.Request.RESUME)
    node._read_back_transition = Mock(return_value=None)
    now = [0.0]
    monkeypatch.setattr(runtime_control.time, 'monotonic', lambda: now[0])

    def wait(future, _label, timeout):
        if not now[0]:
            now[0] += timeout
            raise runtime_control.ResponseTimeout('probe time')
        assert now[0] + timeout == pytest.approx(node.timeout)
        future.set_result(reply)
        return future.result()

    node._wait = Mock(side_effect=wait)

    assert node._call(client, request, 'resume motion', confirm_state=True) is reply
    assert node._wait.call_count == 2
    assert all(call.args[0] is original for call in node._wait.call_args_list)
    client.call_async.assert_called_once_with(request)
    client.remove_pending_request.assert_not_called()


def test_late_configure_acknowledgement_is_used_without_resending_the_command():
    node = _runtime()
    node._initialized = False
    node._refresh_map_odom = Mock()
    state, change = Mock(), Mock()
    configure = runtime_control.Future()
    change.call_async.return_value = configure
    unconfigured, inactive = runtime_control.Future(), runtime_control.Future()
    for future, value in ((unconfigured, State.PRIMARY_STATE_UNCONFIGURED),
                          (inactive, State.PRIMARY_STATE_INACTIVE)):
        future.set_result(SimpleNamespace(current_state=SimpleNamespace(id=value)))
    state.call_async.side_effect = [unconfigured, inactive]
    node._node_states = {'controller_server': (state, change)}

    def wait(future, *_):
        if not future.done():
            raise RuntimeError('slow configure')
        return future.result()

    node._wait = wait
    node._tick()
    assert node._uncertain and not node._initialized
    node._tick()
    assert change.call_async.call_count == 1
    configure.set_result(SimpleNamespace(success=True))
    node._tick()
    assert not node._uncertain and node._initialized
    assert change.call_async.call_count == 1


def test_new_preparation_checks_native_state_even_when_demand_is_unchanged():
    node = _runtime()
    node._capabilities = {'manual_drive'}
    assert _prepare(node, 'manual_drive').success
    node._group_active.side_effect = RuntimeError('controller is no longer active')
    response = _prepare(node, 'manual_drive')
    assert not response.success
    assert 'no longer active' in response.message
    # A later request must not fail from the previous cached error alone.
    node._group_active.side_effect = lambda group: node._active[group]
    assert _prepare(node, 'manual_drive').success


def test_native_manager_active_flag_cannot_hide_missing_or_reset_members():
    node = _runtime()
    node._call = Mock(return_value=SimpleNamespace(
        success=True, current_state=SimpleNamespace(id=State.PRIMARY_STATE_UNCONFIGURED)))
    with pytest.raises(RuntimeError, match='inconsistent'):
        RuntimeControl._group_active(node, 'motion')
    assert all(call.kwargs['read_only'] for call in node._call.call_args_list)


def test_dead_detector_cleanup_cannot_block_unrelated_navigation():
    node = _runtime()
    node._process_group = lambda *args, **kw: RuntimeControl._process_group(node, *args, **kw)
    service = runtime_control.PROCESSING_GROUPS['person_perception'][-1]
    node._processing_active[service] = True
    client = node._processing_clients[service]
    client.service_is_ready.return_value = False
    node._capabilities = {'navigate_to_pose'}
    assert _prepare(node, 'navigate_to_pose').success
    assert not node._uncertain
    assert 'person_perception' in node._group_errors
    client.call_async.assert_not_called()


def test_cleanup_pending_response_is_not_resent_or_reversed():
    node = _runtime()
    node._process_group = lambda *args, **kw: RuntimeControl._process_group(node, *args, **kw)
    service = runtime_control.PROCESSING_GROUPS['person_perception'][-1]
    node._processing_active[service] = True
    client = node._processing_clients[service]
    pending = runtime_control.Future()
    client.call_async.return_value = pending
    node._capabilities = {'manual_drive'}
    assert _prepare(node, 'manual_drive').success
    assert not pending.done() and client.call_async.call_count == 1
    assert _prepare(node, 'manual_drive').success
    assert client.call_async.call_count == 1
    node._wait = Mock(side_effect=RuntimeError('still stopping detector'))
    with pytest.raises(RuntimeError, match='still stopping'):
        RuntimeControl._process_group(node, 'person_perception', True)
    assert client.call_async.call_count == 1
    pending.set_result(SimpleNamespace(success=True))
    RuntimeControl._process_group(node, 'person_perception', False, wait=False)
    assert not node._processing_active[service]
    assert not node._processing_pending


def test_failed_perception_prepare_does_not_fail_shared_planning_request():
    node = _runtime()
    node._capabilities = {'follow_person', 'compute_path_to_pose'}
    node._process_group.side_effect = RuntimeError('detector unavailable')
    assert not _prepare(node, 'follow_person').success
    assert _prepare(node, 'compute_path_to_pose').success
    assert not node._uncertain


def test_runtime_reporting_failure_is_retried_without_losing_dependency_state():
    node = _runtime()
    node._capabilities = {'manual_drive'}
    node._usage.publish.side_effect = RuntimeError('temporary DDS error')
    assert _prepare(node, 'manual_drive').success
    assert node._active['motion'] and node._pending_reports
    node._usage.publish.side_effect = None
    node._refresh_map_odom = Mock()
    node._tick()
    assert not node._pending_reports
    usage = json.loads(node._usage.publish.call_args.args[0].data)
    assert usage['capabilities'] == ['manual_drive']


def test_late_pose_restore_acceptance_cannot_start_a_second_rotation():
    node = _runtime()
    node._initialized = False
    node._map_server = object()
    node._call = Mock(return_value=LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS))
    response, result = runtime_control.Future(), runtime_control.Future()
    handle = Mock(accepted=True)
    handle.get_result_async.return_value = result
    node._relocalize = Mock()
    node._relocalize.send_goal_async.return_value = response
    node._wait = Mock(side_effect=RuntimeError('pose restore response delayed'))
    with pytest.raises(RuntimeError, match='delayed'):
        RuntimeControl._map_provider(node, node.map_path)
    assert node._uncertain and not node._map_initialized
    assert not node._settle_restore()
    response.set_result(handle)
    assert not node._settle_restore()
    handle.cancel_goal_async.assert_called_once()
    assert node._uncertain  # Cancellation accepted is not terminal completion.
    assert not node._settle_restore()
    handle.cancel_goal_async.assert_called_once()
    result.set_result(SimpleNamespace(result=SimpleNamespace(success=False)))
    assert node._settle_restore()
    assert not node._uncertain and node._map_initialized
    node._relocalize.send_goal_async.assert_called_once()


class _InlineWorker:
    def submit(self, callback, *args, **kwargs):
        from concurrent.futures import Future

        result = Future()
        try:
            result.set_result(callback(*args, **kwargs))
        except Exception as error:
            result.set_exception(error)
        return result


def _attach_module_worker(node, worker=None):
    node._module_workers = worker or _InlineWorker()
    node._module_starts = {}
    node._module_reaping = None


def test_on_demand_module_wakes_before_processing_and_reaps_when_idle(tmp_path):
    from malbut_bringup.on_demand_modules import OnDemandModuleManager

    now = [100.0]
    events = []
    running = {'tracking': False}

    def popen(argv, **kwargs):
        proc = Mock(pid=60001)
        proc._alive = True
        proc.poll.side_effect = lambda: None if proc._alive else 0
        proc.wait.return_value = 0
        running['tracking'] = True
        events.append(('spawn', argv[2]))
        return proc

    def killpg(pid, sig):
        if not running['tracking']:
            raise ProcessLookupError()
        if sig != 0:
            running['tracking'] = False
            events.append(('stop', pid))

    node = _runtime()
    _attach_module_worker(node)
    node._on_demand = OnDemandModuleManager(
        {'tracking': {'launch_file': '/opt/launch/tracking.launch.py', 'arguments': {}}},
        idle_timeout_s=30.0,
        start_timeout_s=5.0,
        log_directory=tmp_path / 'logs',
        popen=popen,
        killpg=killpg,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
    )
    node._module_actions = {'tracking': Mock(**{'server_is_ready.return_value': True})}
    for client in node._processing_clients.values():
        client.service_is_ready.return_value = True
    node._process_group.side_effect = lambda group, enabled, **kwargs: events.append(
        ('process', group, enabled))

    # Idle sync skips stopped on-demand processing groups without error.
    node._capabilities = {'navigate_to_pose'}
    assert _prepare(node, 'navigate_to_pose').success
    assert events == [('process', 'patrol_inputs', False)]

    # follow_person spawns tracking BEFORE enabling person_perception.
    events.clear()
    node._capabilities = {'follow_person'}
    assert _prepare(node, 'follow_person').success
    assert events[0] == ('spawn', '/opt/launch/tracking.launch.py')
    assert ('process', 'person_perception', True) in events

    # Ending follow_person pauses processing and marks tracking idle; reap stops after 30s.
    node._capabilities = set()
    node._on_demand_changed()
    now[0] += 10.0
    node._reap_idle_modules()
    assert node._on_demand.active_modules() == ['tracking']
    now[0] += 25.0
    node._reap_idle_modules()
    node._settle_reaped_modules()
    assert node._on_demand.active_modules() == []
    assert any(item[0] == 'stop' for item in events)


def test_on_demand_autoslam_requirement_blocks_prepare_until_ready(tmp_path):
    from malbut_bringup.on_demand_modules import OnDemandModuleManager

    now = [10.0]

    def popen(argv, **kwargs):
        proc = Mock(pid=60002)
        proc.poll.return_value = None
        proc.wait.return_value = 0
        return proc

    node = _runtime()
    _attach_module_worker(node)
    node._on_demand = OnDemandModuleManager(
        {'autoslam': {'launch_file': '/opt/launch/autoslam.launch.py', 'arguments': {}}},
        idle_timeout_s=30.0,
        start_timeout_s=0.2,
        log_directory=tmp_path / 'logs',
        popen=popen,
        killpg=lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()),
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
    )
    node._module_actions = {'autoslam': Mock(**{'server_is_ready.return_value': False})}
    node._capabilities = {'autoslam'}
    reply = _prepare(node, 'autoslam')
    assert not reply.success
    assert 'timed out' in reply.message

    # Once ready, prepare succeeds and active mapping protects autoslam from reaping.
    node._module_actions['autoslam'].server_is_ready.return_value = True
    node._capabilities = set()
    node._on_demand_changed()
    node._capabilities = {'autoslam'}
    assert _prepare(node, 'autoslam').success
    node._mapping = True
    node._capabilities = set()
    node._on_demand.mark_needed(set())
    now[0] += 120.0
    node._reap_idle_modules()
    assert node._on_demand.active_modules() == ['autoslam']


def test_pending_optional_start_does_not_hold_navigation_or_canceled_preparation():
    from concurrent.futures import Future as WorkerFuture

    node = _runtime()
    pending = WorkerFuture()
    worker = Mock()
    worker.submit.return_value = pending
    _attach_module_worker(node, worker)
    node._on_demand = Mock(start_timeout_s=45.0)
    node._on_demand.configured_modules.return_value = frozenset({'autoslam'})
    node._on_demand.is_running.return_value = False
    node._on_demand.active_modules.return_value = []
    node._module_actions = {'autoslam': Mock(**{'server_is_ready.return_value': False})}

    node._capabilities = {'autoslam'}
    first = node._prepare('autoslam', Trigger.Request(), Trigger.Response())
    goal = first.send(None)
    node._on_demand_changed()
    assert not goal.done()
    worker.submit.assert_called_once()

    # The abandoned Trigger RPC can still exist after Manager canceled AutoSLAM.
    node._capabilities = {'manual_drive'}
    assert _prepare(node, 'manual_drive').success
    assert not goal.done() and not pending.done()
    node._on_demand.is_running.return_value = True
    node._module_actions['autoslam'].server_is_ready.return_value = True
    pending.set_result(None)
    node._on_demand_changed()
    node._capabilities = {'autoslam'}
    assert _prepare(node, 'autoslam').success
    worker.submit.assert_called_once()
    first.close()


def test_map_has_no_walls_detects_blank_and_walled_maps(tmp_path):
    blank_pgm = tmp_path / 'blank.pgm'
    blank_pgm.write_bytes(b'P5\n4 4\n255\n' + bytes([254]) * 16)
    blank_yaml = tmp_path / 'blank.yaml'
    blank_yaml.write_text(
        'image: blank.pgm\nmode: trinary\nresolution: 0.05\n'
        'origin: [0.0, 0.0, 0.0]\nnegate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n'
    )
    walled_pgm = tmp_path / 'walled.pgm'
    walled_pgm.write_bytes(b'P5\n4 4\n255\n' + bytes([0]) + bytes([254]) * 15)
    walled_yaml = tmp_path / 'walled.yaml'
    walled_yaml.write_text(
        'image: walled.pgm\nmode: trinary\nresolution: 0.05\n'
        'origin: [0.0, 0.0, 0.0]\nnegate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n'
    )
    assert runtime_control.map_has_no_walls(str(blank_yaml)) is True
    assert runtime_control.map_has_no_walls(str(walled_yaml)) is False
    assert runtime_control.map_has_no_walls(str(tmp_path / 'missing.yaml')) is False


def test_zero_wall_map_locks_amcl_updates_and_restores_on_walled_map(tmp_path):
    blank_pgm = tmp_path / 'blank.pgm'
    blank_pgm.write_bytes(b'P5\n4 4\n255\n' + bytes([254]) * 16)
    blank_yaml = tmp_path / 'blank.yaml'
    blank_yaml.write_text(
        'image: blank.pgm\nmode: trinary\nresolution: 0.05\n'
        'origin: [0.0, 0.0, 0.0]\nnegate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n'
    )
    walled_pgm = tmp_path / 'walled.pgm'
    walled_pgm.write_bytes(b'P5\n4 4\n255\n' + bytes([0]) + bytes([254]) * 15)
    walled_yaml = tmp_path / 'walled.yaml'
    walled_yaml.write_text(
        'image: walled.pgm\nmode: trinary\nresolution: 0.05\n'
        'origin: [0.0, 0.0, 0.0]\nnegate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n'
    )

    node = _runtime()
    node.get_clock.return_value.now.return_value.to_msg.return_value = (
        runtime_control.Time(seconds=10).to_msg())
    node._map_server = object()
    node._initial_pose = object()
    node._amcl_param_reader = object()
    node._amcl_param_writer = object()
    node._amcl_normal_thresholds = None
    node._amcl_updates_locked = False
    node._relocalize = None
    set_calls = []
    initial_poses = []

    def fake_call(client, request, label, **_kwargs):
        if client is node._map_server:
            return LoadMap.Response(result=LoadMap.Response.RESULT_SUCCESS)
        if client is node._amcl_param_reader:
            return SimpleNamespace(values=[
                runtime_control.ParameterValue(
                    type=runtime_control.ParameterType.PARAMETER_DOUBLE, double_value=0.05),
                runtime_control.ParameterValue(
                    type=runtime_control.ParameterType.PARAMETER_DOUBLE, double_value=0.10),
            ])
        if client is node._amcl_param_writer:
            set_calls.append(tuple(p.value.double_value for p in request.parameters))
            return SimpleNamespace(result=SimpleNamespace(successful=True, reason=''))
        if client is node._initial_pose:
            initial_poses.append(request.pose)
            return SimpleNamespace()
        raise AssertionError(f'unexpected call: {label}')

    node._call = fake_call
    RuntimeControl._map_provider(node, str(blank_yaml), restore_on_start=False)
    assert set_calls == [(runtime_control.AMCL_LOCK_UPDATE_THRESHOLD,
                          runtime_control.AMCL_LOCK_UPDATE_THRESHOLD)]
    assert node._amcl_updates_locked is True
    assert len(initial_poses) == 1
    assert initial_poses[0].pose.covariance[0] == runtime_control.BLANK_INITIAL_COVARIANCE_DIAG

    RuntimeControl._map_provider(node, str(walled_yaml), restore_on_start=False)
    assert set_calls[-1] == (0.05, 0.10)
    assert node._amcl_updates_locked is False
    assert len(initial_poses) == 1
