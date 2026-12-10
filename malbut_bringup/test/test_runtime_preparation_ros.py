"""
ROS callback regression tests, without Gazebo, sensors or robot motion.

The backend is a deterministic lifecycle/processing service fixture. These
tests exercise the real RuntimeControl services, callback groups and executor.
"""

from functools import partial
from threading import Event, Thread
import time
from types import SimpleNamespace

from geometry_msgs.msg import PoseWithCovarianceStamped
from malbut_interfaces.msg import MissionStatus, SystemState
from lifecycle_msgs.msg import State
from lifecycle_msgs.srv import GetState
from nav2_msgs.srv import ManageLifecycleNodes
import pytest
import rclpy
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from rclpy.task import Future
from std_srvs.srv import SetBool, Trigger

from malbut_bringup.runtime_control import GROUPS, PROCESSING_GROUPS, RuntimeControl
from malbut_bringup.nav2_stack import MOTION_NODES, PLANNING_NODES


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'ROS preparation did not settle'
        time.sleep(0.01)


@pytest.fixture
def runtime(monkeypatch, request):
    monkeypatch.setenv('ROS_DOMAIN_ID', '228')
    monkeypatch.setenv('ROS_LOCALHOST_ONLY', '1')
    rclpy.init()
    control = RuntimeControl()
    startup = getattr(request, 'param', None) == 'lost_startup_reply'
    maps, state_queries = [], []
    if startup:
        # Exercise real startup while replacing the map/sensor backend.
        control._map_provider = maps.append
    else:
        control._initialized = control._map_initialized = True
    control._pose = PoseWithCovarianceStamped()
    control._wait_map_tf = lambda: None
    if not startup:
        control._sync()
    backend = Node('runtime_backend_fixture')
    commands = []
    processing = []
    active = {group: False for group in GROUPS}
    delay = SimpleNamespace(release=None, entered=Event(), motion_reply=None,
                            processing_service=None, processing_reply=None,
                            drop_motion_reply=False, inactive_member=None,
                            startup_reply=Future() if startup else None,
                            startup_reply_released=Event())
    processing_group = ReentrantCallbackGroup()

    async def manage(group, request, response):
        commands.append((group, request.command))
        active[group] = request.command == ManageLifecycleNodes.Request.RESUME
        if group == 'motion' and active[group] and delay.motion_reply is not None:
            await delay.motion_reply
        if delay.release is not None:
            delay.entered.set()
            assert delay.release.wait(5), 'test did not release the lifecycle reply'
        response.success = True
        return response

    async def process(service, request, response):
        processing.append((service, request.data))
        if service == delay.processing_service and request.data:
            await delay.processing_reply
        response.success = True
        return response

    def manager_state(group, request, response):
        response.success = active[group]
        return response

    async def node_state(name, group, request, response):
        if delay.startup_reply is not None and name == 'velocity_smoother':
            state_queries.append(time.monotonic())
            if len(state_queries) == 1:
                await delay.startup_reply
                delay.startup_reply_released.set()
        response.current_state.id = (State.PRIMARY_STATE_ACTIVE
                                     if active[group] and name != delay.inactive_member
                                     else State.PRIMARY_STATE_INACTIVE)
        return response

    for group, service in GROUPS.items():
        manager = backend.create_service(ManageLifecycleNodes, service, partial(manage, group))
        if group == 'motion':
            send = manager.send_response

            def send_motion_reply(response, header, send_response=send):
                if delay.drop_motion_reply:
                    delay.drop_motion_reply = False
                else:
                    send_response(response, header)

            manager.send_response = send_motion_reply
        backend.create_service(Trigger, service.replace('/manage_nodes', '/is_active'),
                               partial(manager_state, group))
        for name in (MOTION_NODES if group == 'motion' else PLANNING_NODES):
            backend.create_service(GetState, '/' + name + '/get_state',
                                   partial(node_state, name, group),
                                   callback_group=processing_group)
    for services in PROCESSING_GROUPS.values():
        for service in services:
            backend.create_service(SetBool, service, partial(process, service),
                                   callback_group=processing_group)
    operator = Node('runtime_preparation_client')
    publisher = operator.create_publisher(
        SystemState, '/malbut/state',
        QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
    clients = {cap: operator.create_client(Trigger, '/malbut/runtime/prepare/' + cap)
               for cap in ('follow_person', 'manual_drive')}
    executor = MultiThreadedExecutor(num_threads=2)
    for node in (control, backend, operator):
        executor.add_node(node)
    thread = Thread(target=executor.spin, daemon=True)
    thread.start()
    try:
        _wait(lambda: all(client.service_is_ready() for client in clients.values()))
        yield SimpleNamespace(control=control, publisher=publisher, clients=clients,
                              commands=commands, processing=processing, active=active,
                              delay=delay, maps=maps, state_queries=state_queries)
    finally:
        if delay.release is not None:
            delay.release.set()
        for reply in (delay.motion_reply, delay.processing_reply, delay.startup_reply):
            if reply is not None and not reply.done():
                reply.set_result(None)
        if state_queries:
            # Let the suspended handler resume before shutting its executor down.
            assert delay.startup_reply_released.wait(5)
        control._closing = True
        control._resolve_preparations()
        _wait(lambda: not control._preparations)
        assert executor.shutdown(timeout_sec=5)
        thread.join(5)
        executor._executor.shutdown(wait=True)
        assert not thread.is_alive()
        for node in (control, backend, operator):
            node.destroy_node()
        rclpy.shutdown()


def _mission(capability, identifier):
    return MissionStatus(mission_id=identifier, capability_id=capability,
                         state=MissionStatus.RUNNING)


@pytest.mark.parametrize('runtime', ('lost_startup_reply',), indirect=True)
def test_bringup_finishes_even_if_first_velocity_smoother_state_reply_never_arrives(runtime):
    _wait(lambda: runtime.control._initialized)
    assert len(runtime.state_queries) == 2
    assert not runtime.delay.startup_reply.done()
    assert runtime.maps == [runtime.control.map_path]
    assert not runtime.control._uncertain and not runtime.commands
    runtime.delay.startup_reply.set_result(None)
    assert runtime.delay.startup_reply_released.wait(5)
    assert runtime.control._map_initialized


def test_more_canceled_preparations_than_workers_do_not_block_a_new_request(runtime):
    stale = []
    for _ in range(12):
        stale.append(runtime.clients['follow_person'].call_async(Trigger.Request()))
        # Admit each RPC before the next, without overflowing DDS KEEP_LAST.
        _wait(lambda: len(runtime.control._preparations) == len(stale))
        # This is how MissionExecutor stops waiting locally. The server's
        # Trigger callback remains pending because ROS services have no cancel.
        runtime.clients['follow_person'].remove_pending_request(stale[-1])
        stale[-1].cancel()
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'new-manual')]))
    current = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(current.done)
    assert current.result().success
    assert len(runtime.control._preparations) == len(stale)
    assert all(future.cancelled() for future in stale)
    assert runtime.commands == [('motion', ManageLifecycleNodes.Request.RESUME)]
    # Closing must also resolve the RPCs whose client already canceled.
    runtime.control._closing = True
    runtime.control._resolve_preparations()
    _wait(lambda: not runtime.control._preparations)


@pytest.mark.parametrize('first_ready', ('navigation', 'perception'))
def test_follow_prepares_perception_and_navigation_concurrently(runtime, first_ready):
    resume = ManageLifecycleNodes.Request.RESUME
    services = PROCESSING_GROUPS['person_perception']
    runtime.delay.motion_reply = Future()
    runtime.delay.processing_service = services[-1]
    runtime.delay.processing_reply = Future()
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('follow_person', 'concurrent-follow')]))
    prepared = runtime.clients['follow_person'].call_async(Trigger.Request())

    _wait(lambda: ('motion', resume) in runtime.commands
          and (services[-1], True) in runtime.processing)
    assert runtime.commands == [('motion', resume)]
    assert runtime.processing == [(service, True) for service in services]
    assert not prepared.done()

    if first_ready == 'navigation':
        runtime.delay.motion_reply.set_result(None)
        _wait(lambda: 'planning' in runtime.control._ready_groups)
        assert not prepared.done()
        runtime.delay.processing_reply.set_result(None)
    else:
        runtime.delay.processing_reply.set_result(None)
        _wait(lambda: 'person_perception' in runtime.control._ready_groups)
        assert not prepared.done()
        runtime.delay.motion_reply.set_result(None)

    _wait(prepared.done)
    assert prepared.result().success
    assert runtime.commands == [('motion', resume), ('planning', resume)]
    assert runtime.processing == [(service, True) for service in services]


def test_background_owner_keeps_planning_after_foreground_tracking_finishes(runtime):
    runtime.publisher.publish(SystemState(
        active_foreground_missions=[_mission('follow_person', 'follow')],
        active_background_missions=[_mission('compute_path_to_pose', 'path-a'),
                                    _mission('compute_path_to_pose', 'path-b')]))
    prepared = runtime.clients['follow_person'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    assert runtime.control._active == {'motion': True, 'planning': True}
    assert all(runtime.control._processing_active[service]
               for service in PROCESSING_GROUPS['person_perception'])
    assert not runtime.control._processing_active['/patrol_manager/set_processing']
    runtime.publisher.publish(SystemState(active_background_missions=[
        _mission('compute_path_to_pose', 'path-a')]))
    _wait(lambda: not any(runtime.control._processing_active.values()))
    _wait(lambda: runtime.control._active == {'motion': False, 'planning': True})
    assert runtime.control._synced_demand == (frozenset({'compute_path_to_pose'}), False)
    assert ('planning', ManageLifecycleNodes.Request.PAUSE) not in runtime.commands
    runtime.publisher.publish(SystemState())
    _wait(lambda: runtime.control._synced_demand == (frozenset(), False))
    assert runtime.control._active == {'motion': False, 'planning': False}
    assert runtime.commands.count(('planning', ManageLifecycleNodes.Request.PAUSE)) == 1


def test_new_request_detects_a_native_pause_not_recorded_in_the_local_cache(runtime):
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'manual')]))
    _wait(lambda: runtime.control._capabilities == {'manual_drive'})
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    # Model native lifecycle/bond handling outside RuntimeControl. The mission
    # demand and local active cache have not changed.
    runtime.active['motion'] = False
    assert runtime.control._active['motion']
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    assert runtime.commands.count(('motion', ManageLifecycleNodes.Request.RESUME)) == 2


@pytest.mark.parametrize('complete', (True, False))
def test_lost_resume_reply_requires_manager_and_every_motion_node(runtime, complete):
    runtime.control.timeout = 2.0
    runtime.control.startup_state_response_timeout = 0.4
    if not complete:
        runtime.delay.inactive_member = MOTION_NODES[-1]
    runtime.delay.drop_motion_reply = True
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'lost-resume-reply')]))
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success is complete
    _wait(lambda: runtime.control._active['motion'] or runtime.control._uncertain)
    assert runtime.control._active['motion'] is complete
    assert runtime.control._uncertain is not complete
    assert runtime.commands == [('motion', ManageLifecycleNodes.Request.RESUME)]


def test_lost_pause_reply_does_not_block_the_next_mission(runtime):
    resume, pause = ManageLifecycleNodes.Request.RESUME, ManageLifecycleNodes.Request.PAUSE
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'before-pause')]))
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success

    runtime.control.timeout = 2.0
    runtime.control.startup_state_response_timeout = 0.4
    runtime.delay.drop_motion_reply = True
    runtime.publisher.publish(SystemState())
    _wait(lambda: not runtime.control._active['motion'])
    assert not runtime.control._uncertain
    assert runtime.commands == [('motion', resume), ('motion', pause)]

    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'after-pause')]))
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    assert runtime.commands == [('motion', resume), ('motion', pause), ('motion', resume)]


def test_lifecycle_reply_after_timeout_is_consumed_without_duplicate_activation(runtime):
    runtime.control.timeout = 0.1
    runtime.delay.release = Event()
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'slow-manual')]))
    assert runtime.delay.entered.wait(5)
    _wait(lambda: runtime.control._uncertain)
    # A timeout does not prove that the already-sent RESUME failed remotely.
    assert runtime.commands == [('motion', ManageLifecycleNodes.Request.RESUME)]
    # Only the deliberately held RPC uses the short deadline. A new request
    # performs several real ROS state checks before it can succeed.
    runtime.control.timeout = 2.0
    runtime.delay.release.set()
    _wait(lambda: not runtime.control._uncertain and runtime.control._active['motion'])
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    assert runtime.commands == [('motion', ManageLifecycleNodes.Request.RESUME)]


def test_manual_prepares_while_detector_enable_reply_is_still_pending(runtime):
    detector = PROCESSING_GROUPS['person_perception'][-1]
    runtime.delay.processing_service = detector
    runtime.delay.processing_reply = Future()
    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('follow_person', 'follow')]))
    runtime.clients['follow_person'].call_async(Trigger.Request())
    _wait(lambda: (detector, True) in runtime.processing)

    runtime.publisher.publish(SystemState(active_foreground_missions=[
        _mission('manual_drive', 'manual')]))
    prepared = runtime.clients['manual_drive'].call_async(Trigger.Request())
    _wait(prepared.done)
    assert prepared.result().success
    assert not runtime.delay.processing_reply.done()
    assert (detector, False) not in runtime.processing
    assert ('planning', ManageLifecycleNodes.Request.PAUSE) not in runtime.commands

    runtime.delay.processing_reply.set_result(None)
    _wait(lambda: (detector, False) in runtime.processing
          and runtime.control._active == {'motion': True, 'planning': False})
    assert runtime.processing.count((detector, True)) == 1
    assert runtime.processing.count((detector, False)) == 1
