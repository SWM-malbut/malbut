"""
Bringup-owned map sources and fixed, mission-based Nav2 usage.

No subscriber counting or mission arbitration lives here.
The system manager reports active missions and waits for a generic preparation
service; each lifecycle group keeps its existing Nav2 implementation.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from functools import partial
import math
from pathlib import Path
import signal
import threading
import time

from geometry_msgs.msg import PoseWithCovarianceStamped, TransformStamped
from lifecycle_msgs.msg import State, Transition
from lifecycle_msgs.srv import ChangeState, GetState
from malbut_interfaces.action import AutoSlam, FollowPerson, Patrol, Relocalize
from malbut_interfaces.msg import SystemState
from nav2_msgs.srv import LoadMap, ManageLifecycleNodes, SetInitialPose
import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup, ReentrantCallbackGroup
from rclpy.action import ActionClient
from rclpy.clock import Clock, ClockType
from rclpy.executors import (
    ExternalShutdownException, MultiThreadedExecutor, SingleThreadedExecutor,
)
from rclpy.node import Node
from rclpy.parameter import Parameter as RosParameter
from rcl_interfaces.msg import Parameter, ParameterType, ParameterValue
from rcl_interfaces.srv import GetParameters, SetParametersAtomically
from rclpy.qos import DurabilityPolicy, QoSProfile
from rclpy.signals import SignalHandlerOptions
from rclpy.task import Future
from std_msgs.msg import String
from std_srvs.srv import SetBool, Trigger
from rclpy.time import Time
from tf2_ros import Buffer, TransformListener
from .nav2_stack import MOTION_NODES, PLANNING_NODES
from .map_selection import blank_map_path, remember_map
from .on_demand_modules import (
    DEFAULT_IDLE_TIMEOUT_S, DEFAULT_START_TIMEOUT_S, MODULE_ACTION,
    MODULE_FOR_CAPABILITY, MODULE_PROCESSING_GROUP, PROCESSING_GROUP_MODULE,
    OnDemandModuleManager,
)


LOAD_MAP_SERVICE = '/malbut/localization/load_map'
START_MAPPING_SERVICE = '/malbut/localization/start_mapping'
STOP_MAPPING_SERVICE = '/malbut/localization/stop_mapping'
READY_MAPPING_SERVICE = '/malbut/localization/mapping_ready'
STATE_TOPIC = '/malbut/localization/state'
PREPARE_PREFIX = '/malbut/runtime/prepare/'
CHECK_ADMISSION_SERVICE = '/malbut/runtime/check_saved_map'
SAVED_MAP_CAPABILITIES = frozenset(('patrol', 'relocalize'))
SAVED_MAP_REQUIRED = '저장 지도를 선택해야 사용할 수 있습니다.'
MAP_SWITCHING = '지도 전환이 끝난 뒤 다시 요청해 주세요.'
MAPPING_GROUPS = frozenset(('motion', 'planning'))
AMCL_LOCK_UPDATE_THRESHOLD = 1e9
AMCL_DEFAULT_UPDATE_MIN_D = 0.05
AMCL_DEFAULT_UPDATE_MIN_A = 0.1
BLANK_INITIAL_COVARIANCE_DIAG = 1e-4

# Depend on the function, not its BASE arbitration lock. In particular,
# fall_confirmation and speech do not require a running navigation stack.
PROFILES = {
    'manual_drive': ('motion',),
    'follow_person': ('motion', 'planning', 'person_perception'),
    'fall_approach': ('motion', 'planning'),
    'navigate_to_pose': ('motion', 'planning'),
    'spin': ('motion',),
    'backup': ('motion',),
    'follow_waypoints': ('motion', 'planning'),
    'compute_path_to_pose': ('planning',),
    'patrol': ('motion', 'planning', 'patrol_inputs'),
    'relocalize': ('motion',),
    'autoslam': (),  # No costmap consumers before SLAM supplies map/TF.
    'recovery': (),  # Yield transitions to the existing manual recovery Action.
}
GROUPS = {
    'motion': '/lifecycle_manager_navigation/manage_nodes',
    'planning': '/lifecycle_manager_global_navigation/manage_nodes',
}
PROCESSING_GROUPS = {
    # Wake receivers first, detector last; stop in reverse order.
    'person_perception': (
        '/person_localizer/set_processing', '/person_reidentifier/set_processing',
        '/lidar_foreground_preprocessor/set_processing', '/yolo/yolo_node/set_processing'),
    'patrol_inputs': ('/patrol_manager/set_processing',),
}
MODULE_ACTION_TYPES = {'tracking': FollowPerson, 'patrol': Patrol, 'autoslam': AutoSlam}


def required_groups(capabilities, mapping_ready=False):
    """Return the union of fixed dependencies, including canceling missions."""
    needed = {group for capability in capabilities for group in PROFILES.get(capability, ())}
    # start/ready/stop also own an explicitly requested /autoslam Action.
    # Retain its dependencies through cleanup, even if manager demand ended.
    if mapping_ready:
        needed.update(MAPPING_GROUPS)
    return needed


def required_modules(capabilities, mapping=False, configured=frozenset()):
    """Keep configured modules through their active mission or map handoff."""
    needed = {MODULE_FOR_CAPABILITY[capability] for capability in capabilities
              if capability in MODULE_FOR_CAPABILITY}
    if mapping:
        needed.add('autoslam')
    return needed & configured


def map_has_no_walls(map_file):
    """Return True only when a readable Nav2 map image has zero occupied cells."""
    if not map_file:
        return False
    try:
        from PIL import Image
        import yaml

        path = Path(map_file).expanduser()
        if not path.is_file():
            return False
        metadata = yaml.safe_load(path.read_text(encoding='utf-8'))
        if not isinstance(metadata, dict):
            return False
        image = metadata.get('image')
        occupied_thresh = metadata.get('occupied_thresh')
        negate = metadata.get('negate', 0)
        if (not isinstance(image, str) or not image
                or not isinstance(occupied_thresh, (int, float))
                or negate not in (0, 1)):
            return False
        image_path = Path(image)
        if not image_path.is_absolute():
            image_path = path.parent / image_path
        with Image.open(image_path) as loaded:
            lo, hi = loaded.convert('L').getextrema()
        max_occ = (hi / 255.0) if negate else ((255 - lo) / 255.0)
        return max_occ <= float(occupied_thresh)
    except Exception:  # noqa: B902 - unreadable/mock map falls back to normal AMCL
        return False


class ProcessingRejected(RuntimeError):
    """A processing server explicitly refused the requested state."""


class MotionPreparationPending(RuntimeError):
    """Yield a dependency wait to a newly queued motion request."""


class ResponseTimeout(RuntimeError):
    """A dispatched service request did not receive a reply before its deadline."""


class RuntimeControl(Node):
    """Prepare dependencies before dispatch; pause them after confirmed completion."""

    def __init__(self, **kwargs):
        super().__init__('runtime_control', **kwargs)
        self.group = ReentrantCallbackGroup()
        # Serialize operator RPCs without parking many executor threads on the
        # same lock. State/TF/client replies and the initialization tick stay
        # independent, so they can complete a preparation request.
        self.control_group = MutuallyExclusiveCallbackGroup()
        self.timeout = float(self.declare_parameter('transition_timeout_s', 30.0).value)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError('transition_timeout_s must be positive and finite')
        self.startup_state_response_timeout = float(self.declare_parameter(
            'startup_state_response_timeout_s', 1.0).value)
        if (not math.isfinite(self.startup_state_response_timeout)
                or self.startup_state_response_timeout <= 0):
            raise ValueError('startup_state_response_timeout_s must be positive and finite')
        self.default_map = self.declare_parameter('default_map', '').value
        self.map_path = self.declare_parameter('initial_map', self.default_map).value
        self.blank_map = str(blank_map_path())
        self.map_selection_file = self.declare_parameter('map_selection_file', '').value
        relocalize = self.declare_parameter('relocalize_action', '').value
        self._relocalize = (ActionClient(self, Relocalize, relocalize,
                                         callback_group=self.group) if relocalize else None)
        self._on_demand = OnDemandModuleManager(
            self.declare_parameter('on_demand_specs', '').value,
            idle_timeout_s=float(self.declare_parameter(
                'on_demand_idle_timeout_s', DEFAULT_IDLE_TIMEOUT_S).value),
            start_timeout_s=float(self.declare_parameter(
                'on_demand_start_timeout_s', DEFAULT_START_TIMEOUT_S).value),
        )
        self._module_actions = {
            name: ActionClient(self, MODULE_ACTION_TYPES[name], MODULE_ACTION[name],
                               callback_group=self.group)
            for name in self._on_demand.configured_modules()
        }
        self._module_workers = (ThreadPoolExecutor(max_workers=len(self._module_actions))
                                if self._module_actions else None)
        self._module_starts = {}
        self._module_reaping = None
        self._lock = threading.Lock()
        self._data_lock = threading.Lock()
        self._report_lock = threading.Lock()
        self._pending_reports = {}
        self._capabilities = set()
        self._have_state = False
        self._synced_demand = None
        self._checking_demand = None
        self._overlap_follow_inputs = False
        self._sync_retry_at = None
        self._verify_requested = False
        self._ready_groups = set()
        self._group_errors = {}
        self._preparations = []
        self._closing = False
        self._initialized = False
        self._mapping = False
        self._mapping_ready = False
        self._localization_started = False
        self._localization_active = False
        self._recovery_pending = False
        self._configured = set()
        self._map_initialized = False
        self._uncertain = False
        self._pending_command = None
        self._pending_restore = None
        self._map_rollback = None
        self._active = {name: False for name in GROUPS}
        self._processing_active = {
            service: False for services in PROCESSING_GROUPS.values() for service in services}
        self._processing_clients = {
            service: self.create_client(SetBool, service, callback_group=self.group)
            for service in self._processing_active}
        self._processing_pending = {}
        self._pose = None
        self._pose_sequence = 0
        self._pose_not_before_ns = 0
        self._cached_map_odom = None
        self._cached_pose_sequence = -1
        qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self._status = self.create_publisher(String, STATE_TOPIC, qos)
        self._usage = self.create_publisher(String, '/malbut/runtime/state', qos)
        self._demand_changed = self.create_guard_condition(
            self._on_demand_changed, callback_group=self.control_group)
        self.create_subscription(SystemState, '/malbut/state', self._state, qos,
                                 callback_group=self.group)
        self.create_subscription(PoseWithCovarianceStamped, '/amcl_pose', self._receive_pose,
                                 qos, callback_group=self.group)
        self.tf = Buffer()
        # Keep 33-40 Hz /tf traffic off the 8-thread executor to avoid idle CPU burn.
        self._tf_node = Node(
            f'{self.get_name()}_tf', context=self.context, namespace=self.get_namespace(),
            use_global_arguments=False, start_parameter_services=False, enable_rosout=False,
            parameter_overrides=[RosParameter(
                'use_sim_time', value=self.get_parameter('use_sim_time').value)])
        self.listener = TransformListener(self.tf, self._tf_node)
        self._tf_executor = SingleThreadedExecutor(context=self.context)
        self._tf_executor.add_node(self._tf_node)
        self._tf_thread = threading.Thread(
            target=self._spin_tf, name='runtime_control_tf', daemon=True)
        self._tf_thread.start()
        self._managers = {
            name: self.create_client(ManageLifecycleNodes, service, callback_group=self.group)
            for name, service in GROUPS.items()
        }
        self._localization = self.create_client(
            ManageLifecycleNodes, '/lifecycle_manager_localization/manage_nodes',
            callback_group=self.group)
        self._manager_states = {
            name: self.create_client(Trigger, service.replace('/manage_nodes', '/is_active'),
                                     callback_group=self.group)
            for name, service in {
                **GROUPS, 'localization': '/lifecycle_manager_localization/manage_nodes'
            }.items()
        }
        self._map_server = self.create_client(
            LoadMap, '/map_server/load_map', callback_group=self.group)
        self._initial_pose = self.create_client(
            SetInitialPose, '/set_initial_pose', callback_group=self.group)
        self._amcl_param_reader = self.create_client(
            GetParameters, '/amcl/get_parameters', callback_group=self.group)
        self._amcl_param_writer = self.create_client(
            SetParametersAtomically, '/amcl/set_parameters_atomically',
            callback_group=self.group)
        self._amcl_normal_thresholds = None
        self._amcl_updates_locked = False
        self._node_states = {
            name: (self.create_client(GetState, f'/{name}/get_state', callback_group=self.group),
                   self.create_client(ChangeState, f'/{name}/change_state',
                                      callback_group=self.group))
            for name in (*MOTION_NODES, *PLANNING_NODES)
        }
        for capability in PROFILES:
            self.create_service(
                Trigger, PREPARE_PREFIX + capability,
                partial(self._prepare, capability), callback_group=self.group)
        self.create_service(LoadMap, LOAD_MAP_SERVICE, self._load_map,
                            callback_group=self.control_group)
        self.create_service(Trigger, CHECK_ADMISSION_SERVICE, self._check_saved_map,
                            callback_group=self.group)
        self.create_service(Trigger, START_MAPPING_SERVICE, self._start_mapping,
                            callback_group=self.control_group)
        self.create_service(Trigger, READY_MAPPING_SERVICE, self._ready_mapping,
                            callback_group=self.control_group)
        self.create_service(Trigger, STOP_MAPPING_SERVICE, self._stop_mapping,
                            callback_group=self.control_group)
        self._publish_map(False, 'starting map provider')
        self._report_usage('initializing dependencies')
        self.create_timer(0.5, self._tick, callback_group=self.group,
                          clock=Clock(clock_type=ClockType.STEADY_TIME))

    def _state(self, message):
        capabilities = {
            mission.capability_id for mission in (
                *message.active_foreground_missions, *message.active_background_missions)
        }
        with self._data_lock:
            if self._have_state and capabilities == self._capabilities:
                return
            self._capabilities = capabilities
            self._have_state = True
            if 'recovery' in self._capabilities:
                self._recovery_pending = True
        self._demand_changed.trigger()

    def _on_demand_changed(self):
        # State reception stays non-blocking. Serialize lifecycle work with
        # map RPCs, and reconcile the latest (possibly coalesced) list.
        with self._lock:
            if self._closing or not self._initialized:
                return
            self._settle_command()
            if self._restore_failed_selection():
                return
            self._reconcile_demand()

    def _reconcile_demand(self):
        """Retry a confirmed processing refusal, never an unconfirmed RPC."""
        self._sync_retry_at = None
        try:
            self._sync()
        except MotionPreparationPending:
            self._demand_changed.trigger()
            return
        except Exception as error:
            if isinstance(error, ProcessingRejected) and not self._uncertain:
                # Action completion and processing cleanup can overlap. State
                # demand need not change again once the server releases busy.
                self._sync_retry_at = time.monotonic() + 1.0
            self.get_logger().error(str(error))
            self._report_usage(str(error))
            self._resolve_preparations(str(error))
        else:
            self._resolve_preparations()

    def _receive_pose(self, message):
        with self._data_lock:
            if Time.from_msg(message.header.stamp).nanoseconds < self._pose_not_before_ns:
                return  # A queued AMCL sample may belong to the previous map.
            self._pose = message
            self._pose_sequence += 1
        self._refresh_map_odom()

    def _refresh_map_odom(self):
        with self._data_lock:
            pose, sequence = self._pose, self._pose_sequence
        if pose is None or sequence == self._cached_pose_sequence:
            return
        try:
            transform = self._map_odom_from_pose(pose)
        except Exception:
            # Odom TF can arrive just after the pose; the next tick retries.
            return
        with self._data_lock:
            if sequence == self._pose_sequence:
                self._cached_map_odom = transform
                self._cached_pose_sequence = sequence

    def _capabilities_now(self):
        with self._data_lock:
            return self._capabilities.copy()

    @property
    def local_only(self):
        """Only the selected built-in blank map opts in, never map pixels."""
        return not self._mapping and self.map_path == self.blank_map

    def _enabled_capabilities(self, capabilities):
        return capabilities - SAVED_MAP_CAPABILITIES if self.local_only else capabilities

    def _check_saved_map(self, _request, response):
        # Read only; never wait for the transition lock or wake a component.
        if self._closing or self._uncertain or self._map_rollback is not None:
            denial = '지도 상태가 확인되지 않았습니다.'
        elif self.local_only:
            denial = SAVED_MAP_REQUIRED
        elif not self._initialized or not self._map_initialized or self._mapping:
            denial = MAP_SWITCHING
        else:
            denial = ''
        response.success, response.message = not denial, denial
        return response

    def _call(self, client, request, label, *, read_only=False, interrupt=None,
              response_timeout=None, confirm_state=False, deadline=None):
        discovery_until = time.monotonic() + self.timeout if deadline is None else deadline
        while not client.service_is_ready():
            if interrupt is not None:
                interrupt()
            if self._closing or time.monotonic() >= discovery_until:
                raise RuntimeError(f'{label}: service unavailable')
            self._advance_follow_inputs()
            time.sleep(0.02)
        try:
            future = client.call_async(request)
        except Exception:
            if not read_only:
                self._uncertain = True
            raise
        timeout = self.timeout if response_timeout is None else response_timeout
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        try:
            if confirm_state:
                return self._wait_transition(client, request, future, label, timeout)
            if interrupt is not None:
                return self._wait(future, label, timeout, interrupt=interrupt)
            return self._wait(future, label, timeout)
        except Exception:
            if read_only:
                # No waiter owns this future after we return. Ignore late
                # replies without invoking cancellation callbacks in this lock.
                client.remove_pending_request(future)
            else:
                # Keep the original reply: timeout is not cancellation. Do
                # not resend a mutation just because the machine is slow.
                self._pending_command = (client, request, future)
                self._uncertain = True
                self._report_usage(f'{label}: response unconfirmed')
            raise

    def _wait_transition(self, client, request, future, label, timeout):
        # Only commands with a verified pre-transition state use this path.
        # Check the postcondition within the original wait budget: a mission
        # can already have expired by the time that budget is used up.
        deadline = time.monotonic() + timeout
        interval = min(self.startup_state_response_timeout, timeout / 2)
        while True:
            try:
                return self._wait(future, label, min(interval, deadline - time.monotonic()))
            except ResponseTimeout:
                now = time.monotonic()
                if now >= deadline:
                    raise
            verified = self._read_back_transition(
                client, request, future, min(deadline, now + interval))
            if future.done():
                return future.result()  # An explicit refusal still takes precedence.
            if (verified is not None and not self._closing and not self._recovery_pending
                    and time.monotonic() < deadline):
                client.remove_pending_request(future)
                self.get_logger().warning(f'{label}: verified state without service reply')
                return verified

    def _read_back_transition(self, client, request, future, deadline):
        if future.done() or self._closing or self._recovery_pending:
            return None

        def read(state_client, state_request, label):
            return self._readback_call(state_client, state_request, label, deadline, future)

        try:
            if isinstance(request, ChangeState.Request):
                for name, (state, change) in self._node_states.items():
                    if (client is change
                            and request.transition.id == Transition.TRANSITION_CONFIGURE):
                        reply = read(state, GetState.Request(), name)
                        if reply.current_state.id == State.PRIMARY_STATE_INACTIVE:
                            return ChangeState.Response(success=True)
                        return None
            elif isinstance(request, ManageLifecycleNodes.Request):
                for group, manager in self._managers.items():
                    if client is manager:
                        expected = request.command == ManageLifecycleNodes.Request.RESUME
                        if (request.command in (ManageLifecycleNodes.Request.RESUME,
                                                ManageLifecycleNodes.Request.PAUSE)
                                and self._group_active(group, readback=read) == expected):
                            return ManageLifecycleNodes.Response(success=True)
                        return None
        except Exception:
            pass  # Readback is optional; retain the original unconfirmed command.
        return None

    def _readback_call(self, client, request, label, deadline, future):
        def interrupt():
            if future.done() or self._closing or self._recovery_pending:
                raise RuntimeError(f'{label}: state readback interrupted')

        interrupt()
        if time.monotonic() >= deadline:
            raise RuntimeError(f'{label}: state readback unavailable')
        return self._call(client, request, label, read_only=True, deadline=deadline,
                          interrupt=interrupt)

    def _settle_command(self):
        if self._pending_command is None:
            return False
        client, request, future = self._pending_command
        if not future.done() or future.cancelled():
            return False
        try:
            reply = future.result()
        except Exception:
            return False  # Transport completion is not a remote acknowledgement.
        if reply is None:
            return False
        self._pending_command = None
        if hasattr(reply, 'success') and not reply.success:
            return False  # A rejected command can leave a partially changed group.
        if client is self._localization:
            command = request.command
            self._localization_active = command in (
                ManageLifecycleNodes.Request.STARTUP, ManageLifecycleNodes.Request.RESUME)
            self._localization_started = command != ManageLifecycleNodes.Request.RESET
        self._uncertain = False
        self._synced_demand = None
        return True

    def _wait(self, future, label, timeout, *, interrupt=None):
        deadline = time.monotonic() + timeout
        while not future.done():
            if interrupt is not None:
                interrupt()
            if self._closing:
                raise RuntimeError(f'{label}: response unconfirmed')
            if time.monotonic() >= deadline:
                raise ResponseTimeout(f'{label}: response unconfirmed')
            self._advance_follow_inputs()
            time.sleep(0.02)
        return future.result()

    def _manage(self, client, command, *, confirm_state=False):
        request = ManageLifecycleNodes.Request(command=command)
        if not self._call(client, request, 'Nav2 lifecycle',
                          confirm_state=confirm_state).success:
            self._uncertain = True
            self._report_usage(f'Nav2 lifecycle rejected command {command}')
            raise RuntimeError(f'Nav2 lifecycle rejected command {command}')

    def _map_provider(self, path, pose=None, *, restore_on_start=True):
        self._map_initialized = False
        self._synced_demand = None
        self._publish_map(False, 'preparing map provider')
        request = LoadMap.Request(map_url=path)
        # The configured map_server is activated together with AMCL, as before.
        if not self._localization_started:
            self._manage(self._localization, ManageLifecycleNodes.Request.STARTUP)
            self._localization_started = True
            self._localization_active = True
        elif not self._localization_active:
            self._manage(self._localization, ManageLifecycleNodes.Request.RESUME)
            self._localization_active = True
        with self._data_lock:
            self._pose_not_before_ns = self.get_clock().now().nanoseconds
            self._pose = None
            self._pose_sequence += 1
            self._cached_map_odom = None
            self._cached_pose_sequence = -1
        reply = self._call(self._map_server, request, 'load map')
        if reply.result != LoadMap.Response.RESULT_SUCCESS:
            raise RuntimeError(f'map_server rejected {path}: {reply.result}')
        self.map_path = path
        no_walls = path in (self.default_map, self.blank_map) or map_has_no_walls(path)
        self._configure_amcl_for_map(no_walls)
        self._publish_map(False, 'map loaded; preparing robot pose')
        if pose is not None or no_walls:
            before = self._pose_sequence
            request = SetInitialPose.Request()
            if pose is not None:
                request.pose = deepcopy(pose)
            else:
                request.pose.header.frame_id = 'map'
                request.pose.pose.pose.orientation.w = 1.0
                if no_walls:
                    cov = [0.0] * 36
                    cov[0] = cov[7] = cov[35] = BLANK_INITIAL_COVARIANCE_DIAG
                    request.pose.pose.covariance = cov
            request.pose.header.stamp = self.get_clock().now().to_msg()
            self._call(self._initial_pose, request, 'AMCL initial pose')
            # Map-source replacement needs a real estimate, not just the
            # service acknowledgement. Normal idle never pauses AMCL.
            self._wait_amcl_pose(before)
        elif restore_on_start and self._relocalize is not None:
            deadline = time.monotonic() + self.timeout
            while not self._relocalize.server_is_ready():
                if self._closing or time.monotonic() >= deadline:
                    raise RuntimeError('pose restore: Action server unavailable')
                time.sleep(0.02)
            # Preserve the existing optional saved-pose restore, but keep it
            # out of the manager. Only its local Spin dependencies wake.
            if not self._active['motion']:
                self._manage(self._managers['motion'], ManageLifecycleNodes.Request.RESUME)
                self._active['motion'] = True
            goal = Relocalize.Goal(method=Relocalize.Goal.AUTO)
            pending = self._pending_restore = {
                'path': path, 'response': None, 'handle': None, 'result': None,
                'cancel_sent': False,
            }
            try:
                pending['response'] = self._relocalize.send_goal_async(goal)
                handle = self._wait(pending['response'], 'pose restore', self.timeout)
                pending['handle'] = handle
                if handle.accepted:
                    finished = pending['result'] = handle.get_result_async()
                    try:
                        result = self._wait(finished, 'pose restore', 90.0).result
                        if not result.success:
                            self.get_logger().warning(result.message)
                    except RuntimeError:
                        handle.cancel_goal_async()
                        pending['cancel_sent'] = True
                        # Cancellation acknowledgement is not completion.
                        self._wait(finished, 'pose restore cancellation', self.timeout)
            except Exception:
                self._uncertain = True
                raise
            self._pending_restore = None
        self._finish_map_provider(path)

    def _settle_restore(self):
        pending = self._pending_restore
        if pending is None or pending['response'] is None:
            return False
        try:
            if pending['handle'] is None:
                if not pending['response'].done():
                    return False
                pending['handle'] = pending['response'].result()
            handle = pending['handle']
            if handle.accepted:
                if pending['result'] is None:
                    pending['result'] = handle.get_result_async()
                if not pending['cancel_sent'] and not pending['result'].done():
                    handle.cancel_goal_async()
                    pending['cancel_sent'] = True
                if not pending['result'].done():
                    return False
                # A terminal result, not just a CancelGoal response, proves
                # that the old Spin can no longer overlap the next mission.
                pending['result'].result()
        except Exception:
            return False
        self._pending_restore = None
        self._uncertain = False
        self._finish_map_provider(pending['path'])
        return True

    def _finish_map_provider(self, path):
        self._map_initialized = True
        # Pose restore can temporarily wake motion without a mission owner.
        self._synced_demand = None
        self._publish_map(
            True, '지도 적용 완료 · 위치를 지정하거나 위치 보정을 실행하세요.'
            if self._pose is None else 'map provider ready')
        if path != self.default_map:
            try:
                remember_map(self.map_selection_file, path)
            except OSError as error:
                # Persistence failure must not undo a working map provider.
                self.get_logger().warning(f'Could not remember selected map: {error}')

    def _sync(self):
        # Map RPCs also call _sync directly. A new attempt supersedes an old
        # retry; only its own confirmed refusal may schedule another one.
        self._sync_retry_at = None
        capabilities = self._enabled_capabilities(self._capabilities_now())
        if 'recovery' in capabilities:
            self._report_usage('manual recovery in progress')
            return
        if self._recovery_pending:
            # One readback after the existing recovery Action, not a new
            # recovery loop. It may have activated or replaced our servers.
            self._synced_demand = None
            try:
                self._adopt_recovered_groups()
            except Exception:
                self._uncertain = True
                raise
            self._recovery_pending = False
            capabilities = self._enabled_capabilities(self._capabilities_now())
            if 'recovery' in capabilities:
                self._report_usage('manual recovery in progress')
                return
        if self._uncertain:
            # Nav2 may still finish its transition remotely. Once tracking has
            # no owner we can still stop its independent camera pipeline.
            if 'follow_person' not in capabilities and any(
                    self._processing_active[service] or service in self._processing_pending
                    for service in PROCESSING_GROUPS['person_perception']):
                try:
                    self._process_group('person_perception', False, wait=False)
                except ProcessingRejected as error:
                    self._group_errors['person_perception'] = str(error)
                    self._sync_retry_at = time.monotonic() + 1.0
                except Exception as error:
                    self._group_errors['person_perception'] = str(error)
            raise RuntimeError('previous lifecycle transition is unconfirmed')
        if self._map_rollback is not None:
            raise RuntimeError('previous map is being restored')
        demand = (frozenset(capabilities), self._mapping_ready)
        with self._data_lock:
            verify = self._verify_requested
            self._verify_requested = False
        if demand == self._synced_demand and not verify and not self._group_errors:
            return
        # A partial transition must not leave the previous successful demand
        # cached: that previous list can return while cleanup is still needed.
        self._synced_demand = None
        self._ready_groups.clear()
        self._group_errors.clear()
        needed = required_groups(capabilities, self._mapping_ready)
        eligible = needed
        if self._mapping and (capabilities - {'autoslam'}) & set(PROFILES):
            raise RuntimeError('mapping source handoff has not finished')
        if 'planning' in needed and not self._mapping:
            if not self._map_initialized:
                self._group_errors['planning'] = 'map provider unavailable; select a valid map'
            elif self._pose is None:
                self._group_errors['planning'] = '로봇 위치를 먼저 지정하거나 위치 보정을 실행하세요.'
            if 'planning' in self._group_errors:
                eligible = required_groups(
                    (capability for capability in capabilities
                     if 'planning' not in PROFILES.get(capability, ())))
        with self._data_lock:
            self._checking_demand = demand
        try:
            self._sync_optional_modules(capabilities, eligible)
            self._sync_groups(needed, eligible)
        finally:
            with self._data_lock:
                self._checking_demand = None
        self._synced_demand = demand
        if self._group_errors:
            self._sync_retry_at = time.monotonic() + 1.0
        self._report_usage()

    def _sync_groups(self, needed, eligible):
        # ROS clients can be in flight together while the transition lock stays
        # with one owner. Start the camera chain before waiting on Nav2, and
        # advance it between lifecycle polls without creating another worker.
        self._overlap_follow_inputs = 'person_perception' in eligible
        try:
            self._advance_follow_inputs()
            self._wake_navigation(eligible)
        finally:
            self._overlap_follow_inputs = False

        for group in PROCESSING_GROUPS:
            if not self._optional_processing_available(group, needed):
                continue
            if group in self._ready_groups or group in self._group_errors:
                continue
            try:
                if group in eligible:
                    if (group == 'person_perception'
                            and 'follow_person' not in self._capabilities_now()):
                        continue
                    self._process_group(group, True)
                    self._ready_groups.add(group)
                elif group not in needed:
                    # Cleanup is best effort, without waiting for a dead
                    # optional module before admitting unrelated navigation.
                    self._process_group(group, False, wait=False)
            except MotionPreparationPending:
                raise
            except Exception as error:
                self._group_errors[group] = str(error)
                if self._uncertain:
                    raise
            self._resolve_preparations()

        self._pause_unused_navigation(needed)

    def _configured_modules(self):
        manager = getattr(self, '_on_demand', None)
        return manager.configured_modules() if manager is not None else frozenset()

    def _module_ready(self, module):
        action = getattr(self, '_module_actions', {}).get(module)
        group = MODULE_PROCESSING_GROUP[module]
        return ((action is None or action.server_is_ready())
                and (group is None or all(self._processing_clients[name].service_is_ready()
                                          for name in PROCESSING_GROUPS[group])))

    def _module_work_done(self, _future):
        # Worker threads never wait for a ROS callback or own a transition.
        with self._data_lock:
            if self._closing:
                return
            self._verify_requested = True
        self._demand_changed.trigger()

    def _sync_optional_modules(self, capabilities, eligible):
        configured = self._configured_modules()
        if not configured:
            return
        manager = self._on_demand
        self._settle_reaped_modules()
        needed = required_modules(capabilities, self._mapping, configured)
        for group, owner in PROCESSING_GROUP_MODULE.items():
            if group not in eligible:
                needed.discard(owner)
        manager.mark_needed(needed)
        for module, task in list(self._module_starts.items()):
            if module not in needed and task.done():
                self._module_starts.pop(module)
        for module in sorted(needed):
            if self._module_reaping is not None:
                continue  # Wait asynchronously for the previous process to exit.
            key = f'module:{module}'
            task = self._module_starts.get(module)
            if task is not None:
                if not task.done():
                    continue
                try:
                    task.result()
                except Exception as error:
                    self._group_errors[key] = str(error)
                    continue
                self._module_starts.pop(module)
            running = manager.is_running(module)
            if not running:
                # A fresh process has not enabled any inputs from its predecessor.
                self._clear_module_processing(module)
            if running and self._module_ready(module):
                self._ready_groups.add(key)
                continue
            task = self._module_workers.submit(
                manager.ensure_started, module, is_ready=partial(self._module_ready, module),
                closing=lambda: self._closing)
            self._module_starts[module] = task
            task.add_done_callback(self._module_work_done)

    def _optional_processing_available(self, group, needed):
        owner = PROCESSING_GROUP_MODULE.get(group)
        if owner not in self._configured_modules():
            return True
        if f'module:{owner}' in self._ready_groups:
            return True
        if group in needed or self._module_reaping is not None:
            return False
        if self._on_demand.is_running(owner):
            return True  # Shut off inputs before the idle timer stops the process.
        self._clear_module_processing(owner)
        return False

    def _clear_module_processing(self, module):
        self._ready_groups.discard(f'module:{module}')
        group = MODULE_PROCESSING_GROUP[module]
        if group is not None:
            for service in PROCESSING_GROUPS[group]:
                self._processing_active[service] = False
                self._processing_pending.pop(service, None)

    def _settle_reaped_modules(self):
        task = self._module_reaping
        if task is None or not task.done():
            return
        self._module_reaping = None
        for module in task.result():
            self._clear_module_processing(module)

    def _reap_idle_modules(self):
        configured = self._configured_modules()
        if not configured:
            return
        self._settle_reaped_modules()
        if self._module_reaping is not None:
            return
        protected = required_modules(self._capabilities_now(), self._mapping, configured)
        protected.update(module for module, task in self._module_starts.items() if not task.done())
        for group, owner in PROCESSING_GROUP_MODULE.items():
            if group in self._group_errors or any(
                self._processing_active[service] or service in self._processing_pending
                for service in PROCESSING_GROUPS[group]
            ):
                protected.add(owner)
        if self._on_demand.has_expired_idle(protected=protected):
            self._module_reaping = self._module_workers.submit(
                self._on_demand.reap_idle, protected=protected)
            self._module_reaping.add_done_callback(self._module_work_done)

    def _stop_optional_modules(self):
        if self._module_workers is not None:
            self._module_workers.shutdown(wait=True, cancel_futures=True)
            self._on_demand.stop_all()

    def _capability_requirements(self, capability):
        module = MODULE_FOR_CAPABILITY.get(capability)
        return (PROFILES[capability] + (f'module:{module}',)
                if module in self._configured_modules() else PROFILES[capability])

    def _advance_follow_inputs(self):
        if not self._overlap_follow_inputs or self._closing or self._uncertain:
            return
        group = 'person_perception'
        if (group in self._ready_groups or group in self._group_errors
                or 'follow_person' not in self._capabilities_now()
                or not self._optional_processing_available(group, {group})):
            return
        try:
            if self._process_group(group, True, wait=False, defer=True):
                self._ready_groups.add(group)
        except Exception as error:
            self._group_errors[group] = str(error)

    def _wake_navigation(self, eligible):
        # Navigation and feature input processing sleep. map_server/AMCL stay
        # active: particles, location, TF and fall geometry need no wake logic.
        for group in ('motion', 'planning'):
            if group not in eligible:
                continue
            try:
                # Native bond failure/recovery can change state without this
                # process knowing. Check the manager AND its member nodes.
                self._active[group] = self._group_active(group)
                if not self._active[group]:
                    if group == 'planning':
                        self._wait_map_tf()
                    self._manage(self._managers[group], ManageLifecycleNodes.Request.RESUME,
                                 confirm_state=True)
                    self._active[group] = True
                    if not self._group_active(group):
                        raise RuntimeError(f'{group}: activation was not confirmed')
                self._ready_groups.add(group)
            except MotionPreparationPending:
                raise
            except Exception as error:
                self._group_errors[group] = str(error)
                if self._uncertain:
                    raise  # Never overlap an unconfirmed lifecycle command.
            self._resolve_preparations()

    def _pause_unused_navigation(self, needed):
        # Preserve the old conservative cleanup order: a busy former consumer
        # keeps its Nav2 dependencies awake until it confirms processing stop.
        # This must not prevent preparing an unrelated function above.
        cleanup_pending = any(group not in needed and group in self._group_errors
                              for group in PROCESSING_GROUPS)
        if not cleanup_pending:
            for group in ('planning', 'motion'):
                if self._active[group] and group not in needed:
                    try:
                        self._active[group] = self._group_active(group)
                        if self._active[group]:
                            self._manage(self._managers[group], ManageLifecycleNodes.Request.PAUSE,
                                         confirm_state=True)
                            self._active[group] = False
                    except MotionPreparationPending:
                        raise
                    except Exception as error:
                        self._group_errors[group] = str(error)
                        if self._uncertain:
                            raise

    def _process_group(self, group, enabled, *, wait=True, defer=False):
        services = PROCESSING_GROUPS[group]
        for service in (services if enabled else reversed(services)):
            if wait:
                self._prioritize_motion()
            pending = self._processing_pending.get(service)
            if pending is not None:
                previous, future = pending
                if future is None:
                    raise RuntimeError(f'{service}: processing dispatch is unconfirmed')
                if wait:
                    self._wait_processing(future, service)
                if not future.done():
                    if defer:
                        return False
                    raise ProcessingRejected(f'{service}: processing response pending')
                # Keep an exceptional/canceled transport result unresolved.
                # It is not proof that the remote side effect did not occur.
                reply = future.result()
                self._processing_pending.pop(service)
                if not reply.success:
                    raise ProcessingRejected(
                        reply.message or f'{service}: processing change rejected')
                self._processing_active[service] = previous
            if self._processing_active[service] == enabled:
                continue
            client = self._processing_clients[service]
            if not client.service_is_ready():
                if defer:
                    return False  # Allow discovery while Nav2 is waking.
                raise ProcessingRejected(f'{service}: service unavailable')
            try:
                future = client.call_async(SetBool.Request(data=enabled))
            except Exception:
                self._processing_pending[service] = (enabled, None)
                raise
            # Retain the response, even after timeout, and never send an
            # opposite command while this one can still finish remotely.
            self._processing_pending[service] = (enabled, future)
            if not future.done():
                future.add_done_callback(self._processing_changed)
            if wait:
                self._wait_processing(future, service)
            if not future.done():
                if defer:
                    return False
                raise ProcessingRejected(f'{service}: processing response pending')
            reply = future.result()
            self._processing_pending.pop(service)
            if not reply.success:
                raise ProcessingRejected(
                    reply.message or f'{service}: processing change rejected')
            self._processing_active[service] = enabled
        return True

    def _wait_processing(self, future, service):
        self._wait(future, service, self.timeout, interrupt=self._prioritize_motion)

    def _processing_changed(self, future):
        # Revisit any still-pending work without invalidating the Nav2
        # readback. A refusal must stay on the bounded retry timer.
        try:
            reply = future.result()
        except Exception:
            return
        if reply is not None and reply.success:
            self._demand_changed.trigger()

    def _prioritize_motion(self):
        with self._data_lock:
            if self._mapping or self._checking_demand is None:
                return
            checked_demand = self._checking_demand[0]
            if any((self._verify_requested or capability not in checked_demand)
                   and capability in self._capabilities
                   and PROFILES[capability] == ('motion',) and not future.done()
                   for capability, _, _, future in self._preparations):
                raise MotionPreparationPending()

    def _group_active(self, group, *, readback=None):
        options = {'read_only': True}
        if group == 'planning' and self._checking_demand is not None:
            options['interrupt'] = self._prioritize_motion

        def read(client, request, label):
            if readback is not None:
                return readback(client, request, label)
            return self._call(client, request, label, **options)

        # Nav2 serves is_active in the same mutually exclusive group as
        # manage_nodes. Check the manager, then verify each member's state.
        active = read(self._manager_states[group], Trigger.Request(), group + ' state').success
        expected = (State.PRIMARY_STATE_ACTIVE if active else State.PRIMARY_STATE_INACTIVE)
        names = MOTION_NODES if group == 'motion' else PLANNING_NODES
        for name in names:
            state = read(self._node_states[name][0], GetState.Request(), name).current_state.id
            if state != expected:
                raise RuntimeError(f'{group}: {name} lifecycle state is inconsistent ({state})')
        return active

    def _adopt_recovered_groups(self):
        """Read native lifecycle state once after manual recovery finishes."""
        if self._pending_restore is not None and not self._settle_restore():
            raise RuntimeError('previous pose restore still has no terminal result')
        if self._pending_command is not None:
            self._settle_command()
            if self._pending_command is not None:
                raise RuntimeError('previous lifecycle command is still awaiting acknowledgement')
        active = {}
        for group, names in (('motion', MOTION_NODES), ('planning', PLANNING_NODES)):
            active[group] = self._call(
                self._manager_states[group], Trigger.Request(), group + ' state',
                read_only=True).success
            expected = (State.PRIMARY_STATE_ACTIVE if active[group]
                        else State.PRIMARY_STATE_INACTIVE)
            for name in names:
                state = self._call(
                    self._node_states[name][0], GetState.Request(), name,
                    read_only=True).current_state.id
                if state != expected:
                    raise RuntimeError(f'{group}: lifecycle state remains inconsistent')
        localization_active = self._call(
            self._manager_states['localization'], Trigger.Request(), 'map provider state',
            read_only=True).success
        if not self._mapping and not localization_active:
            raise RuntimeError('manual recovery did not restore the map provider')
        self._active = active
        self._localization_active = localization_active
        self._localization_started = localization_active
        self._uncertain = False

    def _report_usage(self, error=''):
        if self._closing:
            return
        error = error or '; '.join(self._group_errors.values())
        payload = {
            'ready': (self._initialized and not self._uncertain and not error
                      and (self._map_initialized or self._mapping_ready)),
            'error': error, 'active_groups': sorted(
                [name for name, active in self._active.items() if active]
                + [group for group, services in PROCESSING_GROUPS.items()
                   if any(self._processing_active[service] for service in services)]),
            'capabilities': sorted(self._capabilities_now()),
            'localization_active': self._localization_active,
        }
        configured = self._configured_modules()
        if configured:
            payload['active_modules'] = self._on_demand.active_modules()
            payload['on_demand_modules'] = sorted(configured)
        self._publish_report(self._usage, payload)

    def _publish_report(self, publisher, payload):
        with self._report_lock:
            self._pending_reports[publisher] = String(data=json.dumps(payload))
            self._flush_reports_locked()

    def _flush_reports_locked(self):
        for publisher, message in list(self._pending_reports.items()):
            try:
                publisher.publish(message)
            except Exception as error:
                self.get_logger().warning(f'Could not publish runtime status: {error}')
            else:
                self._pending_reports.pop(publisher)

    def _startup_node_state(self, client, name):
        quick_wait = self.startup_state_response_timeout
        if quick_wait < self.timeout:
            try:
                return self._call(client, GetState.Request(), name, read_only=True,
                                  response_timeout=quick_wait).current_state.id
            except ResponseTimeout:
                if self._closing:
                    raise
                self.get_logger().warning(f'{name}: startup get_state timed out; retrying')
        # Keep the normal budget on the second read so a slow node can start.
        return self._call(client, GetState.Request(), name, read_only=True).current_state.id

    def _tick(self):
        with self._report_lock:
            self._flush_reports_locked()
        self._resolve_preparations()
        if self._closing:
            return
        self._refresh_map_odom()
        if not self._lock.acquire(blocking=False):
            return
        try:
            settled = self._settle_command() or self._settle_restore()
            if self._restore_failed_selection():
                return
            retry_due = (self._sync_retry_at is not None
                         and time.monotonic() >= self._sync_retry_at)
            if self._uncertain and not self._recovery_pending:
                if retry_due:
                    self._reconcile_demand()  # May stop perception; never mutate uncertain Nav2.
                return
            if not self._initialized:
                # Configure without activate: the Action endpoints exist while
                # costmap update threads remain asleep. RESUME is Nav2's
                # standard activation command for these configured groups.
                for name, (state_client, change_client) in self._node_states.items():
                    if name in self._configured:
                        continue
                    state = self._startup_node_state(state_client, name)
                    if state == State.PRIMARY_STATE_UNCONFIGURED:
                        request = ChangeState.Request()
                        request.transition.id = Transition.TRANSITION_CONFIGURE
                        if not self._call(change_client, request, f'configure {name}',
                                          confirm_state=True).success:
                            raise RuntimeError(f'could not configure {name}')
                    elif state != State.PRIMARY_STATE_INACTIVE:
                        raise RuntimeError(f'{name}: unexpected startup state {state}')
                    self._configured.add(name)
                if not self._map_initialized:
                    self._map_provider(self.map_path)
                    self._map_initialized = True
                self._initialized = True
                # The first state event may precede initialization. After this
                # one reconciliation, only demand/map events and confirmed
                # processing-refusal retries perform _sync.
                if self._have_state:
                    self._reconcile_demand()
            elif settled or retry_due:
                with self._data_lock:
                    self._verify_requested = True
                self._reconcile_demand()
            if self._initialized and not self._uncertain:
                self._reap_idle_modules()
        except Exception as error:
            if not self._closing:
                self.get_logger().error(str(error))
                self._report_usage(str(error))
        finally:
            self._lock.release()
            self._resolve_preparations()

    async def _prepare(self, capability, request, response):
        # A canceled Trigger RPC cannot be recalled. Await readiness without
        # holding the transition callback group or parking an executor worker.
        # Only the existing state-change handler performs dependency changes.
        future = Future()
        timeout = self.timeout
        if MODULE_FOR_CAPABILITY.get(capability) in self._configured_modules():
            timeout = max(timeout, self._on_demand.start_timeout_s + 5.0)
        with self._data_lock:
            if self.local_only and capability in SAVED_MAP_CAPABILITIES:
                response.success, response.message = False, SAVED_MAP_REQUIRED
                return response
            self._verify_requested = True
            # Do not let an earlier cached success resolve this new request
            # before its endpoints have been checked again.
            self._preparations.append(
                (capability, response, time.monotonic() + timeout, future))
        self._demand_changed.trigger()
        self._resolve_preparations()
        try:
            return await future
        finally:
            with self._data_lock:
                self._preparations = [item for item in self._preparations if item[3] is not future]

    def _resolve_preparations(self, error=''):
        with self._data_lock:
            capabilities = self._enabled_capabilities(self._capabilities)
            current = (frozenset(capabilities), self._mapping_ready)
            checked = (not self._verify_requested
                       and current in (self._synced_demand, self._checking_demand))
            for capability, response, deadline, future in self._preparations:
                # Keep resolved RPCs until their coroutine actually returned.
                if future.done():
                    continue
                if self.local_only and capability in SAVED_MAP_CAPABILITIES:
                    response.success, response.message = False, SAVED_MAP_REQUIRED
                    future.set_result(response)
                    continue
                requirements = self._capability_requirements(capability)
                ready = (self._initialized and self._map_rollback is None
                         and capability in capabilities
                         and (capability == 'recovery'
                              or (not self._uncertain and checked
                                  and all(group in self._ready_groups
                                          for group in requirements))))
                problem = error or (next((message for group in requirements
                                          if (message := self._group_errors.get(group))), '')
                                    if checked else '')
                expired = time.monotonic() >= deadline
                failed = problem or self._closing or self._uncertain or expired
                if ready or failed:
                    response.success = bool(ready and not self._closing and not expired)
                    response.message = ('dependencies ready' if response.success else
                                        problem or 'mission demand/preparation unavailable')
                    # This private Future schedules the waiting ROS callback;
                    # finish it atomically with its response, including shutdown.
                    future.set_result(response)

    def _wait_map_tf(self):
        deadline = time.monotonic() + self.timeout
        requested_at = self.get_clock().now().nanoseconds
        while not self._closing:
            self._prioritize_motion()
            if self.tf.can_transform('map', 'base_footprint', Time()):
                transform = self.tf.lookup_transform('map', 'base_footprint', Time())
                stamp = Time.from_msg(transform.header.stamp).nanoseconds
                if stamp >= requested_at:
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError('fresh map->base TF unavailable; set or restore the robot pose')
            self._advance_follow_inputs()
            time.sleep(0.02)
        raise RuntimeError('runtime is shutting down')

    def _wait_amcl_pose(self, before):
        deadline = time.monotonic() + self.timeout
        while (self._pose_sequence <= before
               or self._cached_pose_sequence != self._pose_sequence):
            self._refresh_map_odom()
            if self._closing or time.monotonic() >= deadline:
                raise RuntimeError('AMCL did not publish its restored pose')
            time.sleep(0.02)

    def _read_amcl_thresholds(self):
        reader = getattr(self, '_amcl_param_reader', None)
        if reader is None:
            return (AMCL_DEFAULT_UPDATE_MIN_D, AMCL_DEFAULT_UPDATE_MIN_A)
        try:
            reply = self._call(
                reader,
                GetParameters.Request(names=['update_min_d', 'update_min_a']),
                'AMCL read thresholds',
                read_only=True,
            )
            if (len(reply.values) == 2 and all(
                    v.type == ParameterType.PARAMETER_DOUBLE
                    and math.isfinite(v.double_value)
                    and 0.0 <= v.double_value < 100.0
                    for v in reply.values)):
                return tuple(v.double_value for v in reply.values)
        except Exception:  # noqa: B902 - fallback to default thresholds
            pass
        return (AMCL_DEFAULT_UPDATE_MIN_D, AMCL_DEFAULT_UPDATE_MIN_A)

    def _configure_amcl_for_map(self, no_walls):
        """Lock AMCL particle updates on zero-wall maps so odom tracks cleanly."""
        writer = getattr(self, '_amcl_param_writer', None)
        if writer is None:
            return
        locked = getattr(self, '_amcl_updates_locked', False)
        if not no_walls and not locked:
            return
        try:
            if no_walls:
                if getattr(self, '_amcl_normal_thresholds', None) is None:
                    self._amcl_normal_thresholds = self._read_amcl_thresholds()
                targets = (AMCL_LOCK_UPDATE_THRESHOLD, AMCL_LOCK_UPDATE_THRESHOLD)
            else:
                targets = (getattr(self, '_amcl_normal_thresholds', None)
                           or (AMCL_DEFAULT_UPDATE_MIN_D, AMCL_DEFAULT_UPDATE_MIN_A))
            request = SetParametersAtomically.Request(parameters=[
                Parameter(name=name, value=ParameterValue(
                    type=ParameterType.PARAMETER_DOUBLE, double_value=float(value)))
                for name, value in zip(('update_min_d', 'update_min_a'), targets)
            ])
            reply = self._call(writer, request, 'AMCL update thresholds', read_only=True)
            if not reply.result.successful:
                self.get_logger().warning(
                    f'AMCL rejected update thresholds: {reply.result.reason}')
                return
            self._amcl_updates_locked = bool(no_walls)
        except Exception as error:  # noqa: B902 - non-fatal fallback if AMCL param service absent
            self.get_logger().warning(f'Could not update AMCL thresholds: {error}')

    def _start_mapping(self, request, response):
        del request
        with self._lock:
            try:
                if not self._initialized or self._uncertain:
                    raise RuntimeError('runtime preparation is not confirmed')
                if self._mapping:
                    raise RuntimeError('SLAM source is already reserved')
                if (self._capabilities_now() - {'autoslam'}) & set(PROFILES):
                    raise RuntimeError('finish motion before changing the map provider')
                if not self._map_initialized:
                    raise RuntimeError('map provider unavailable; select a valid map')
                if self._active['planning']:
                    self._manage(self._managers['planning'], ManageLifecycleNodes.Request.PAUSE)
                    self._active['planning'] = False
                if not self._localization_active:
                    raise RuntimeError('AMCL map provider is not active')
                self._restore_pose = self._pose
                self._refresh_map_odom()
                if self._cached_map_odom is None:
                    raise RuntimeError('AMCL map/odom estimate is unavailable')
                self._map_odom = self._cached_map_odom
                # Cleanup removes the old transient-local /map publisher too.
                self._reset_localization()
                self._mapping, self._mapping_ready = True, False
                self._publish_map(False, 'SLAM source reserved')
                response.success = True
            except Exception as error:
                response.success, response.message = False, str(error)
                self._report_usage(str(error))
        return response

    def _ready_mapping(self, request, response):
        del request
        with self._lock:
            try:
                if self._uncertain:
                    raise RuntimeError('runtime transition is unconfirmed')
                if not self._mapping:
                    raise RuntimeError('SLAM source is not reserved')
                self._mapping_ready = True
                self._sync()
                missing = MAPPING_GROUPS - self._ready_groups
                if missing:
                    raise RuntimeError('; '.join(
                        self._group_errors.get(group, f'{group} is not ready')
                        for group in sorted(missing)))
                self._publish_map(True, 'SLAM source ready')
                response.success = True
            except Exception as error:
                # A failed preparation must not let a demand event reactivate
                # consumers while AutoSLAM is already stopping its provider.
                if self._mapping:
                    self._mapping_ready = False
                    self._synced_demand = None
                    self._publish_map(False, str(error))
                response.success, response.message = False, str(error)
                self._report_usage(str(error))
        return response

    def _stop_mapping(self, request, response):
        del request
        with self._lock:
            try:
                if self._uncertain:
                    raise RuntimeError('runtime transition is unconfirmed')
                if self._mapping:
                    self._mapping_ready = False
                    if self._active['planning']:
                        self._manage(self._managers['planning'],
                                     ManageLifecycleNodes.Request.PAUSE)
                        self._active['planning'] = False
                    self._map_provider(self.map_path, self._pose_after_mapping())
                    self._mapping = False
                    self._publish_map(True, 'map provider restored')
                    self._sync()
                response.success = True
            except Exception as error:
                response.success, response.message = False, str(error)
                self._publish_map(False, str(error))
                self._report_usage(str(error))
        return response

    def _load_map(self, request, response):
        path = Path(request.map_url).expanduser()
        response.result = LoadMap.Response.RESULT_UNDEFINED_FAILURE
        changing_provider = False
        previous = None
        with self._lock:
            try:
                if not self._initialized or self._uncertain or self._map_rollback is not None:
                    raise RuntimeError('runtime preparation is not confirmed')
                if self._mapping or self._capabilities_now() & set(PROFILES):
                    raise RuntimeError('finish motion/mapping before selecting a map')
                if path.suffix not in ('.yaml', '.yml') or not path.is_file():
                    response.result = LoadMap.Response.RESULT_MAP_DOES_NOT_EXIST
                    return response
                selected = str(path.resolve())
                if self._map_initialized and selected == self.map_path:
                    response.result = LoadMap.Response.RESULT_SUCCESS
                    return response
                previous = (self.map_path, self._pose) if self._map_initialized else None
                changing_provider = True
                self._reset_localization()
                self._map_provider(selected, restore_on_start=False)
                response.result = LoadMap.Response.RESULT_SUCCESS
            except Exception as error:
                self.get_logger().error(str(error))
                if changing_provider:
                    self._map_rollback = previous
                    self._publish_map(False, str(error))
                    self._report_usage(str(error))
                    self._restore_failed_selection()
            else:
                # Map commit is complete. Later mission checks must not delay
                # this LoadMap response.
                self._demand_changed.trigger()
        return response

    def _restore_failed_selection(self):
        """Restore once, after the failed command is confirmed no longer in flight."""
        if self._map_rollback is None:
            return False
        if self._uncertain or self._closing:
            return True
        path, pose = self._map_rollback
        try:
            self._reset_localization()
            self._map_provider(path, pose, restore_on_start=False)
        except Exception as error:
            message = f'Previous map could not be restored: {error}'
            self.get_logger().error(message)
            self._publish_map(False, message)
            self._report_usage(message)
        finally:
            # An unsuccessful rollback is reported and never retried in a loop.
            self._map_rollback = None
        if self._map_initialized:
            self._demand_changed.trigger()
        return True

    def _reset_localization(self):
        self._map_initialized = False
        self._synced_demand = None
        self._publish_map(False, 'changing map provider')
        # Nav2 RESET expects active nodes. PAUSE retained configuration; resume
        # before RESET rather than asking it to deactivate an inactive node.
        if self._localization_started:
            if not self._localization_active:
                self._manage(self._localization, ManageLifecycleNodes.Request.RESUME)
                self._localization_active = True
            self._manage(self._localization, ManageLifecycleNodes.Request.RESET)
            self._localization_started = self._localization_active = False
        with self._data_lock:
            self._pose = None
            self._pose_sequence += 1
            self._cached_map_odom = None
            self._cached_pose_sequence = -1
            # Invalidate TF work that began with an estimate from the old map.
            # Mapping already saved its own restore pose/transform separately.

    def _pose_after_mapping(self):
        # Preserve the old map's coordinate system using continuous odometry;
        # SLAM may have chosen a different origin. No extra TF publisher.
        pose = deepcopy(self._restore_pose) or PoseWithCovarianceStamped()
        pose.header.frame_id = 'map'
        old = self._map_odom.transform
        current = self.tf.lookup_transform('odom', 'base_footprint', Time()).transform
        q = old.rotation
        yaw = math.atan2(2 * (q.w*q.z + q.x*q.y), 1 - 2 * (q.y*q.y + q.z*q.z))
        x, y = current.translation.x, current.translation.y
        pose.pose.pose.position.x = old.translation.x + math.cos(yaw)*x - math.sin(yaw)*y
        pose.pose.pose.position.y = old.translation.y + math.sin(yaw)*x + math.cos(yaw)*y
        q = current.rotation
        yaw += math.atan2(2 * (q.w*q.z + q.x*q.y), 1 - 2 * (q.y*q.y + q.z*q.z))
        pose.pose.pose.orientation.z = math.sin(yaw / 2)
        pose.pose.pose.orientation.w = math.cos(yaw / 2)
        return pose

    def _map_odom_from_pose(self, message=None):
        # After SLAM exits, a TF buffer may still contain its last map->odom.
        # Derive the old map transform from the AMCL-only pose topic instead,
        # using odometry at exactly that estimate's acquisition timestamp.
        message = self._pose if message is None else message
        if message is None:
            raise RuntimeError('AMCL pose has not been observed')
        pose = message.pose.pose
        odom = self.tf.lookup_transform(
            'odom', 'base_footprint', Time.from_msg(message.header.stamp)).transform

        def yaw(q):
            return math.atan2(2 * (q.w*q.z + q.x*q.y), 1 - 2 * (q.y*q.y + q.z*q.z))

        angle = yaw(pose.orientation) - yaw(odom.rotation)
        result = TransformStamped()
        result.header.frame_id, result.child_frame_id = 'map', 'odom'
        x, y = odom.translation.x, odom.translation.y
        result.transform.translation.x = pose.position.x - math.cos(angle)*x + math.sin(angle)*y
        result.transform.translation.y = pose.position.y - math.sin(angle)*x - math.cos(angle)*y
        result.transform.rotation.z = math.sin(angle / 2)
        result.transform.rotation.w = math.cos(angle / 2)
        return result

    def _publish_map(self, ready, message):
        # Status is informational. Admission reads live state via Trigger.
        self._publish_report(self._status, {
            'source': 'slam' if self._mapping else 'amcl', 'ready': ready,
            'mode': ('MAPPING' if self._mapping else 'LOCALIZATION') if ready else 'SWITCHING',
            'map': None if self._mapping else self.map_path, 'message': message,
            'local_only': self.local_only,
        })

    def _spin_tf(self):
        try:
            self._tf_executor.spin()
        except Exception:
            if self.context.ok():
                raise

    def destroy_node(self):
        """Stop the private TF listener before destroying the main node."""
        tf_executor = getattr(self, '_tf_executor', None)
        if tf_executor is not None:
            tf_executor.shutdown(timeout_sec=1.0)
        tf_thread = getattr(self, '_tf_thread', None)
        if tf_thread is not None:
            tf_thread.join(timeout=1.0)
        tf_node = getattr(self, '_tf_node', None)
        if tf_node is not None:
            tf_node.destroy_node()
        return super().destroy_node()


def main(args=None):
    """Run the common dependency owner independently of optional modules."""
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    node = RuntimeControl()
    executor = MultiThreadedExecutor(num_threads=8)
    executor.add_node(node)
    signaled = False

    def stop(_signum, _frame):
        # Finish callbacks before invalidating their ROS clients/publishers.
        nonlocal signaled
        signaled = True
        node._closing = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        while rclpy.ok() and not node._closing:
            executor.spin_once(timeout_sec=0.5)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node._closing = True
        node._resolve_preparations()
        # Let awaited service callbacks send their final response before the
        # executor stops. Joining workers alone cannot resume a suspended RPC.
        while rclpy.ok() and node._preparations:
            executor.spin_once(timeout_sec=0.02)
        executor.shutdown()
        # Humble does not join MultiThreadedExecutor's worker pool (#893).
        # Drain queued callbacks before destroying their ROS entities.
        executor._executor.shutdown(wait=True)
        if getattr(node, '_module_workers', None) is not None:
            node._stop_optional_modules()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        # Launch can forward SIGINT after the process group already got it.
        # Keep the idempotent handler until exit on an interrupted CLI run.
        if not signaled:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
