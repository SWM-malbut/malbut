"""ROS node exposing the unified Malbut mission execution contract."""

from dataclasses import dataclass
import json
import math
import signal
from threading import RLock
import time

import rclpy
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.clock import Clock, ClockType
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from rclpy.signals import SignalHandlerOptions
from rclpy.task import Future

from malbut_interfaces.action import ExecuteMission
from malbut_interfaces.msg import MissionStatus, SystemState as SystemStateMsg
from std_msgs.msg import String
from std_srvs.srv import Trigger

from .manifest_registry import (
    ManifestError,
    ManifestRegistry,
    RequestValidationError,
)
from .mission_executor import MissionExecutor
from .mission_scheduler import MissionScheduler
from .models import (
    ControlMode,
    ExecutionMode,
    ExecutionResource,
    MissionCompletion,
    MissionPriority,
    MissionRecord,
    MissionState,
    SchedulerEffects,
    SystemState,
    TerminalOutcome,
)
from .state_store import StateStore
from .speech_coordinator import SpeechCoordinator
from .scheduled_patrol import ScheduledPatrol


EXECUTE_MISSION_ACTION = '/malbut/mission/execute'
STATE_TOPIC = '/malbut/state'


@dataclass
class _MissionContext:
    goal_handle: object
    completion: Future
    last_feedback_yaml: str = ''


class SystemManagerNode(Node):
    """Validate, schedule, and report registered Action or Service missions."""

    def __init__(
        self,
        *,
        manifest_directory: str | None = None,
    ) -> None:
        super().__init__('system_manager')
        self._lock = RLock()
        self._effects_lock = RLock()
        self._accepting_goals = False
        self._early_cancellations: set[str] = set()
        self._deferred_downstream_cancellations: set[str] = set()
        self._contexts: dict[str, _MissionContext] = {}
        self._speaker_waiting: dict[str, float] = {}
        self._state = StateStore()
        self._scheduler = MissionScheduler(self._state)
        self._server_group = ReentrantCallbackGroup()
        self._client_group = ReentrantCallbackGroup()

        configured_directory = self.declare_parameter(
            'manifest_directory',
            manifest_directory or '',
        ).value
        self._shutdown_timeout_s = float(
            self.declare_parameter('shutdown_timeout_s', 3.0).value
        )
        goal_response_timeout_s = float(
            self.declare_parameter('goal_response_timeout_s', 5.0).value
        )
        cancel_completion_timeout_s = float(
            self.declare_parameter(
                'cancel_completion_timeout_s',
                5.0,
            ).value
        )
        _require_positive_finite(
            'shutdown_timeout_s',
            self._shutdown_timeout_s,
        )
        _require_positive_finite(
            'goal_response_timeout_s',
            goal_response_timeout_s,
        )
        _require_positive_finite(
            'cancel_completion_timeout_s',
            cancel_completion_timeout_s,
        )
        self._speech_stop_timeout_s = cancel_completion_timeout_s
        speech_timeout_s = float(self.declare_parameter(
            'speech_playback_timeout_s', 180.0).value)
        _require_positive_finite('speech_playback_timeout_s', speech_timeout_s)
        # Bringup gates admission on its readiness report; standalone use
        # (simulation experiments, tests) stays ready immediately.
        ready_topic = self.declare_parameter('ready_topic', '').value
        state_qos = QoSProfile(depth=1)
        state_qos.reliability = ReliabilityPolicy.RELIABLE
        state_qos.durability = DurabilityPolicy.TRANSIENT_LOCAL
        check_service = self.declare_parameter('admission_check_service', '').value
        guarded = self.declare_parameter('admission_guarded_capabilities', ['']).value
        self._admission_guarded = frozenset(filter(None, guarded))
        self._admission_client = (self.create_client(
            Trigger, check_service, callback_group=self._client_group) if check_service else None)
        self._admission_checks = {}
        self._admission_timeout_s = goal_response_timeout_s
        self._disabled_capabilities = frozenset(filter(None, self.declare_parameter(
            'disabled_capabilities', ['']).value))
        self._state_publisher = self.create_publisher(
            SystemStateMsg,
            STATE_TOPIC,
            state_qos,
        )
        state_retry_period = float(self.declare_parameter(
            'state_publish_retry_period_s', 1.0).value)
        _require_positive_finite('state_publish_retry_period_s', state_retry_period)
        self._state_publish_pending = False
        self._state_retry_timer = self.create_timer(
            state_retry_period, self._housekeeping,
            callback_group=self._server_group,
            clock=Clock(clock_type=ClockType.STEADY_TIME))
        self._publish_state()

        self._registry = ManifestRegistry(configured_directory or None)
        self._executor_bridge = MissionExecutor(
            self,
            self._client_group,
            on_feedback=self._on_downstream_feedback,
            on_terminal=self._on_downstream_terminal,
            on_cancel_rejected=self._on_cancel_rejected,
            on_dispatch_timeout=self._on_dispatch_timeout,
            goal_response_timeout_s=goal_response_timeout_s,
            cancel_completion_timeout_s=cancel_completion_timeout_s,
            prepare_service_prefix=self.declare_parameter(
                'prepare_service_prefix', '').value,
            prepared_capabilities=self.declare_parameter(
                'prepared_capabilities', ['']).value,
        )
        self._executor_bridge.prewarm(
            manifest for manifest in self._registry.all()
            if manifest.capability_id not in self._disabled_capabilities
        )
        self._speech = SpeechCoordinator(
            self, lock=self._effects_lock, state=self._state,
            mission_for_goal=self._executor_bridge.mission_for_goal,
            changed=self._resume_speaker_missions,
            control_timeout_s=cancel_completion_timeout_s,
            playback_timeout_s=speech_timeout_s,
        )
        self._action_server = ActionServer(
            self,
            ExecuteMission,
            EXECUTE_MISSION_ACTION,
            execute_callback=self._execute,
            goal_callback=self._goal,
            cancel_callback=self._cancel,
            callback_group=self._server_group,
        )

        self._ready_subscription = None
        if ready_topic:
            ready_qos = QoSProfile(depth=1)
            ready_qos.reliability = ReliabilityPolicy.RELIABLE
            ready_qos.durability = DurabilityPolicy.TRANSIENT_LOCAL
            self._ready_subscription = self.create_subscription(
                String, ready_topic, self._on_readiness, ready_qos,
                callback_group=self._server_group,
            )
        with self._lock:
            effects = (
                SchedulerEffects() if ready_topic
                else self._scheduler.set_ready(True)
            )
            self._accepting_goals = True
        self._apply_effects(effects)
        self._publish_state()
        self._scheduled_patrol = ScheduledPatrol(self)
        capabilities = ', '.join(
            manifest.capability_id for manifest in self._registry.all()
        )
        self.get_logger().info(
            f'System manager ready with capabilities: {capabilities}'
        )

    def _on_readiness(self, message: String) -> None:
        try:
            ready = json.loads(message.data).get('state') == 'READY'
        except (AttributeError, ValueError):
            return
        with self._effects_lock:
            with self._lock:
                if not ready or self._state.ready:
                    return
                effects = self._scheduler.set_ready(True)
            self.get_logger().info('Bringup reported READY; accepting missions')
            self._apply_effects(effects)
            self._publish_state()

    async def _check_admission(self, mission_id, capability):
        """Ask for current permission without changing resource ownership."""
        if capability in self._disabled_capabilities:
            return '이 Bringup에서는 이 기능을 사용할 수 없습니다.'
        if capability not in self._admission_guarded:
            return ''
        unavailable = '현재 기능 실행 조건을 확인하지 못했습니다.'
        client = self._admission_client
        try:
            if client is None or not client.service_is_ready():
                return unavailable
        except Exception:
            return unavailable
        settled = Future()
        deadline = time.monotonic() + self._admission_timeout_s
        with self._lock:
            if not self._accepting_goals or mission_id in self._early_cancellations:
                return unavailable
            self._admission_checks[mission_id] = (settled, deadline)

        def finish(message):
            with self._lock:
                if not settled.done():
                    settled.set_result(message if time.monotonic() < deadline else unavailable)

        def received(future):
            try:
                reply = future.result()
                finish('' if reply.success else reply.message or unavailable)
            except Exception:
                finish(unavailable)

        request = None
        try:
            request = client.call_async(Trigger.Request())
            request.add_done_callback(received)
            return await settled
        except Exception:
            return unavailable
        finally:
            if request is not None and not request.done():
                # Detach the client request. Its server may still reply, but
                # no callback from it may affect this admission decision.
                client.remove_pending_request(request)

    def destroy_node(self) -> bool:
        """Stop accepting work and release dynamic Action clients."""
        self._accepting_goals = False
        if hasattr(self, '_scheduled_patrol'):
            self._scheduled_patrol.close()
        if hasattr(self, '_speech'):
            self._speech.close()
        if hasattr(self, '_action_server'):
            self._action_server.destroy()
        if hasattr(self, '_executor_bridge'):
            self._executor_bridge.destroy()
        return super().destroy_node()

    def begin_shutdown(self) -> int:
        """Stop admission and cancel every non-terminal managed mission."""
        with self._effects_lock:
            self._accepting_goals = False
            self._scheduled_patrol.close()
            self._speech.close()
            with self._lock:
                for pending, _ in self._admission_checks.values():
                    if not pending.done():
                        pending.set_result('system manager is shutting down')
                effects = self._scheduler.request_shutdown()
            self._apply_effects(effects)
            self._publish_state()
            self._executor_bridge.begin_shutdown()
            return self.downstream_execution_count

    def force_shutdown(self) -> None:
        """Resolve manager goals that cannot finish during bounded shutdown."""
        with self._effects_lock:
            with self._lock:
                effects = self._scheduler.force_shutdown()
                completed_ids = {
                    completion.mission_id
                    for completion in effects.complete
                }
                for mission_id, context in self._contexts.items():
                    if (
                        mission_id not in completed_ids
                        and not context.completion.done()
                    ):
                        effects.complete.append(
                            MissionCompletion(
                                mission_id,
                                TerminalOutcome.ABORTED,
                                message='system manager shutdown timed out',
                            )
                        )
            self._apply_effects(effects)
            self._publish_state()

    @property
    def downstream_execution_count(self) -> int:
        """Return active downstream generations during bounded shutdown."""
        return self._executor_bridge.active_count + len(self._speech.playbacks)

    @property
    def unresolved_context_count(self) -> int:
        """Return public Action requests without a terminal completion."""
        with self._lock:
            return sum(
                not context.completion.done()
                for context in self._contexts.values()
            )

    @property
    def public_context_count(self) -> int:
        """Return public Action callbacks that have not returned yet."""
        with self._lock:
            return len(self._contexts) + len(self._admission_checks)

    @property
    def shutdown_timeout_s(self) -> float:
        """Return the configured bound for each shutdown phase."""
        return self._shutdown_timeout_s

    def _goal(self, request: ExecuteMission.Goal) -> GoalResponse:
        del request
        with self._effects_lock:
            accepting_goals = self._accepting_goals
        return GoalResponse.ACCEPT if accepting_goals else GoalResponse.REJECT

    def _cancel(self, goal_handle) -> CancelResponse:
        mission_id = _goal_uuid(goal_handle)
        with self._effects_lock:
            with self._lock:
                if mission_id not in self._contexts:
                    self._early_cancellations.add(mission_id)
                    check = self._admission_checks.get(mission_id)
                    if check is not None and not check[0].done():
                        check[0].set_result('mission canceled before admission')
                    return CancelResponse.ACCEPT
                accepted, effects = self._scheduler.request_cancel(mission_id)
            if accepted:
                self._apply_effects(effects)
                self._publish_state()
                return CancelResponse.ACCEPT
            return CancelResponse.REJECT

    async def _execute(self, goal_handle) -> ExecuteMission.Result:
        mission_id = _goal_uuid(goal_handle)
        try:
            manifest = self._registry.get(
                goal_handle.request.capability_id.strip()
            )
            arguments, _ = self._registry.parse_arguments(
                manifest,
                goal_handle.request.arguments_yaml,
            )
        except (ManifestError, RequestValidationError) as error:
            result = _public_result(mission_id, message=str(error))
            with self._effects_lock:
                with self._lock:
                    canceled_early = (
                        mission_id in self._early_cancellations
                        or goal_handle.is_cancel_requested
                    )
                    self._early_cancellations.discard(mission_id)
            if canceled_early:
                await self._wait_for_public_cancel_state(goal_handle)
                goal_handle.canceled()
            else:
                goal_handle.abort()
            return result

        denial = await self._check_admission(mission_id, manifest.capability_id)
        context = _MissionContext(goal_handle, Future())
        mission = MissionRecord(mission_id, manifest, arguments)
        with self._effects_lock:
            with self._lock:
                self._contexts[mission_id] = context
                self._admission_checks.pop(mission_id, None)
                canceled_early = (
                    mission_id in self._early_cancellations
                    or goal_handle.is_cancel_requested
                )
                self._early_cancellations.discard(mission_id)
                if canceled_early:
                    effects = SchedulerEffects(
                        complete=[
                            MissionCompletion(
                                mission_id,
                                TerminalOutcome.CANCELED,
                                message='mission canceled before admission',
                            )
                        ]
                    )
                elif not self._accepting_goals:
                    effects = SchedulerEffects(
                        complete=[
                            MissionCompletion(
                                mission_id,
                                TerminalOutcome.ABORTED,
                                message='system manager is shutting down',
                            )
                        ]
                    )
                elif denial:
                    # A refused mission must never reach conflict arbitration:
                    # that would cancel a running mission before preparation.
                    effects = SchedulerEffects(complete=[MissionCompletion(
                        mission_id, TerminalOutcome.ABORTED, message=denial,
                    )])
                elif (mission_id in self._scheduled_patrol.goal_ids
                      and not self._scheduled_patrol.available()):
                    effects = SchedulerEffects(complete=[MissionCompletion(
                        mission_id, TerminalOutcome.ABORTED,
                        message='scheduled patrol skipped: manager is busy',
                    )])
                else:
                    effects = self._scheduler.submit(mission)

            self._apply_effects(effects)
            self._publish_state()
        completion: MissionCompletion = await context.completion

        result = _public_result(
            mission_id,
            result_yaml=completion.result_yaml,
            message=completion.message,
        )
        try:
            if completion.outcome is TerminalOutcome.SUCCEEDED:
                goal_handle.succeed()
            elif completion.outcome is TerminalOutcome.CANCELED:
                await self._wait_for_public_cancel_state(goal_handle)
                goal_handle.canceled()
            else:
                goal_handle.abort()
        finally:
            with self._lock:
                self._contexts.pop(mission_id, None)
        return result

    def _on_downstream_feedback(
        self,
        mission_id: str,
        generation: int,
        feedback_yaml: str,
    ) -> None:
        with self._effects_lock:
            with self._lock:
                mission = self._state.get(mission_id)
                context = self._contexts.get(mission_id)
                if (
                    mission is None
                    or context is None
                    or mission.generation != generation
                ):
                    return
                context.last_feedback_yaml = feedback_yaml
            self._publish_mission_feedback(mission_id)

    def _on_downstream_terminal(
        self,
        mission_id: str,
        generation: int,
        outcome: TerminalOutcome,
        result_yaml: str,
        message: str,
    ) -> None:
        with self._effects_lock:
            with self._lock:
                mission = self._state.get(mission_id)
                if mission is None or mission.generation != generation:
                    return
                self._deferred_downstream_cancellations.discard(mission_id)
                effects = self._scheduler.handle_terminal(
                    mission_id,
                    outcome,
                    result_yaml=result_yaml,
                    message=message,
                )
            self._apply_effects(effects)
            self._publish_state()

    def _on_cancel_rejected(
        self,
        mission_id: str,
        generation: int,
        message: str,
    ) -> None:
        with self._effects_lock:
            with self._lock:
                mission = self._state.get(mission_id)
                if mission is None or mission.generation != generation:
                    return
                effects = self._scheduler.handle_cancel_rejected(
                    mission_id,
                    message,
                )
            self.get_logger().warning(message)
            self._apply_effects(effects)
            self._publish_state()

    def _on_dispatch_timeout(
        self,
        mission_id: str,
        generation: int,
        message: str,
    ) -> None:
        with self._effects_lock:
            with self._lock:
                mission = self._state.get(mission_id)
                if mission is None or mission.generation != generation:
                    return
                effects = self._scheduler.handle_dispatch_timeout(
                    mission_id,
                    message,
                )
            self.get_logger().error(message)
            self._apply_effects(effects)
            self._publish_state()

    def _apply_effects(self, effects: SchedulerEffects) -> None:
        with self._effects_lock:
            with self._lock:
                for mission_id in effects.start:
                    context = self._contexts.get(mission_id)
                    if context is not None:
                        context.last_feedback_yaml = ''
            for mission_id in effects.updated:
                self._publish_mission_feedback(mission_id)
            for completion in effects.complete:
                self._speaker_waiting.pop(completion.mission_id, None)
                if completion.outcome is not TerminalOutcome.SUCCEEDED:
                    self._speech.cancel_owner(completion.mission_id)
                with self._lock:
                    self._deferred_downstream_cancellations.discard(
                        completion.mission_id
                    )
                    context = self._contexts.get(completion.mission_id)
                    if context is not None and not context.completion.done():
                        context.completion.set_result(completion)
            for mission_id in effects.cancel:
                self._speech.cancel_owner(mission_id)
                if mission_id in self._speaker_waiting:
                    self._speaker_waiting.pop(mission_id)
                    with self._lock:
                        canceled = self._scheduler.handle_terminal(
                            mission_id, TerminalOutcome.CANCELED)
                    self._apply_effects(canceled)
                    continue
                if self._executor_bridge.cancel(mission_id):
                    continue
                with self._lock:
                    if self._state.get(mission_id) is not None:
                        self._deferred_downstream_cancellations.add(
                            mission_id
                        )
            # Publish demand before dispatch/preparation; Bringup owns dependencies.
            self._publish_state()
            for mission_id in effects.start:
                with self._lock:
                    mission = self._state.get(mission_id)
                    if mission is None:
                        continue
                    if (ExecutionResource.SPEAKER in mission.resources
                            and not self._speech.prepare_mission()):
                        self._speaker_waiting.setdefault(
                            mission_id, time.monotonic() + self._speech_stop_timeout_s)
                        continue
                    try:
                        request = self._registry.build_message(
                            mission.capability,
                            mission.arguments,
                        )
                    except RequestValidationError as error:
                        failure = self._scheduler.handle_terminal(
                            mission_id,
                            TerminalOutcome.ABORTED,
                            message=str(error),
                        )
                        self._apply_effects(failure)
                        continue
                self._executor_bridge.start(mission, request)
                with self._lock:
                    deferred_cancel = (
                        mission_id
                        in self._deferred_downstream_cancellations
                    )
                    self._deferred_downstream_cancellations.discard(
                        mission_id
                    )
                if deferred_cancel:
                    self._executor_bridge.cancel(mission_id)

    def _resume_speaker_missions(self) -> None:
        """Dispatch reserved missions only after earlier audio really stops."""
        with self._effects_lock:
            for mission_id, deadline in list(self._speaker_waiting.items()):
                with self._lock:
                    mission = self._state.get(mission_id)
                    if mission is None:
                        self._speaker_waiting.pop(mission_id, None)
                        continue
                    if not self._speech.playbacks:
                        self._speaker_waiting.pop(mission_id, None)
                        effects = SchedulerEffects(start=[mission_id])
                    elif time.monotonic() >= deadline:
                        self._speaker_waiting.pop(mission_id, None)
                        effects = self._scheduler.handle_terminal(
                            mission_id, TerminalOutcome.ABORTED,
                            message='TTS did not confirm SPEAKER release')
                    else:
                        continue
                self._apply_effects(effects)
                self._publish_state()

    async def _wait_for_public_cancel_state(self, goal_handle) -> None:
        """Wait until rclpy applies ACCEPT from the cancel callback."""
        if goal_handle.is_cancel_requested:
            return
        ready = Future()
        timer = self.create_timer(
            0.01,
            lambda: _set_ready_when_canceling(goal_handle, ready),
            callback_group=self._server_group,
        )
        try:
            _set_ready_when_canceling(goal_handle, ready)
            if not ready.done():
                await ready
        finally:
            timer.cancel()
            self.destroy_timer(timer)

    def _publish_mission_feedback(self, mission_id: str) -> None:
        with self._lock:
            mission = self._state.get(mission_id)
            context = self._contexts.get(mission_id)
            if mission is None or context is None:
                return
            feedback = ExecuteMission.Feedback()
            feedback.mission_id = mission_id
            feedback.state = mission.state.value
            feedback.feedback_yaml = context.last_feedback_yaml
            goal_handle = context.goal_handle
        try:
            goal_handle.publish_feedback(feedback)
        except RuntimeError:
            pass

    def _publish_state(self) -> None:
        # Serialize snapshots with mission effects, including retries: an older
        # idle snapshot must not overwrite the demand of a newly started goal.
        with self._effects_lock:
            message = self._state_message()
            try:
                self._state_publisher.publish(message)
            except Exception as error:
                # A transport/reporting failure does not undo a scheduler
                # decision or justify releasing a live downstream resource.
                if not self._state_publish_pending:
                    self.get_logger().error(f'Could not publish system state: {error}')
                self._state_publish_pending = True
            else:
                self._state_publish_pending = False

    def _housekeeping(self) -> None:
        # Use the existing steady-clock tick. No per-request timers or extra
        # callbacks that need to survive cancellation of the public goal.
        with self._lock:
            now = time.monotonic()
            for pending, deadline in self._admission_checks.values():
                if now >= deadline and not pending.done():
                    pending.set_result('현재 기능 실행 조건을 확인하지 못했습니다.')
        self._retry_state_publication()

    def _retry_state_publication(self) -> None:
        with self._effects_lock:
            if self._state_publish_pending:
                # Rebuild from current state, never replay an obsolete message.
                self._publish_state()

    def _state_message(self) -> SystemStateMsg:
        with self._lock:
            message = SystemStateMsg()
            message.system_state = _system_state_value(
                self._state.system_state
            )
            message.control_mode = _control_mode_value(
                self._state.control_mode
            )
            message.active_foreground_missions = [
                _mission_status(item)
                for item in self._state.active_foreground.values()
            ]
            message.active_background_missions = [
                _mission_status(item)
                for item in self._state.active_background.values()
            ]
            message.suspended_missions = [
                _mission_status(item)
                for item in self._state.suspended.values()
            ]
            message.pending_missions = [
                _mission_status(item)
                for item in self._state.pending.values()
            ]
        return message


def _goal_uuid(goal_handle) -> str:
    return bytes(goal_handle.goal_id.uuid).hex()


def _public_result(
    mission_id: str,
    *,
    result_yaml: str = '',
    message: str = '',
) -> ExecuteMission.Result:
    result = ExecuteMission.Result()
    result.mission_id = mission_id
    result.result_yaml = result_yaml
    result.message = message
    return result


def _mission_status(mission: MissionRecord) -> MissionStatus:
    message = MissionStatus()
    message.mission_id = mission.mission_id
    message.capability_id = mission.capability.capability_id
    message.mode = {
        ExecutionMode.FOREGROUND: MissionStatus.FOREGROUND,
        ExecutionMode.BACKGROUND: MissionStatus.BACKGROUND,
    }[mission.mode]
    message.priority = {
        MissionPriority.LOW: MissionStatus.LOW,
        MissionPriority.NORMAL: MissionStatus.NORMAL,
        MissionPriority.HIGH: MissionStatus.HIGH,
        MissionPriority.URGENT: MissionStatus.URGENT,
    }[mission.priority]
    message.state = {
        MissionState.PENDING: MissionStatus.PENDING,
        MissionState.RUNNING: MissionStatus.RUNNING,
        MissionState.CANCELING: MissionStatus.CANCELING,
        MissionState.SUSPENDED: MissionStatus.SUSPENDED,
    }[mission.state]
    return message


def _system_state_value(state: SystemState) -> int:
    return {
        SystemState.BOOTING: SystemStateMsg.BOOTING,
        SystemState.IDLE: SystemStateMsg.IDLE,
        SystemState.EXECUTING_MISSION: SystemStateMsg.EXECUTING_MISSION,
        SystemState.RECHARGING: SystemStateMsg.RECHARGING,
        SystemState.EMERGENCY: SystemStateMsg.EMERGENCY,
    }[state]


def _control_mode_value(mode: ControlMode) -> int:
    return {
        ControlMode.AUTONOMOUS: SystemStateMsg.AUTONOMOUS,
        ControlMode.MANUAL: SystemStateMsg.MANUAL,
    }[mode]


def main(args=None) -> None:
    """Run the system manager on a multithreaded executor."""
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    node = None
    executor = MultiThreadedExecutor(num_threads=4)
    stopping = False

    def stop(_signum, _frame):
        # Launch may send a second signal while downstream goals are draining.
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        node = SystemManagerNode()
        executor.add_node(node)
        while rclpy.ok() and not stopping:
            executor.spin_once(timeout_sec=0.1)
    except (ExternalShutdownException, KeyboardInterrupt):
        pass
    finally:
        if node is not None:
            if rclpy.ok():
                node.begin_shutdown()
                deadline = time.monotonic() + node.shutdown_timeout_s
                while (
                    node.downstream_execution_count
                    and time.monotonic() < deadline
                    and rclpy.ok()
                ):
                    executor.spin_once(timeout_sec=0.05)
                if node.downstream_execution_count:
                    node.get_logger().error(
                        'Timed out while canceling downstream Actions '
                        'during shutdown'
                    )
                if (
                    node.downstream_execution_count
                    or node.unresolved_context_count
                ):
                    node.force_shutdown()
                drain_deadline = time.monotonic() + node.shutdown_timeout_s
                while (
                    node.public_context_count
                    and time.monotonic() < drain_deadline
                    and rclpy.ok()
                ):
                    executor.spin_once(timeout_sec=0.05)
                if node.public_context_count:
                    node.get_logger().error(
                        'Timed out while finishing public mission callbacks'
                    )
        executor_stopped = executor.shutdown(
            timeout_sec=(node.shutdown_timeout_s if node else 3.0)
        )
        if node is not None and not executor_stopped:
            node.get_logger().error(
                'Timed out while stopping the ROS executor'
            )
        # Humble's executor shutdown does not join its Python worker pool.
        # Drop handlers that have not started and join before destroying ROS.
        executor._executor.shutdown(wait=True, cancel_futures=True)
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        if not stopping:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _set_ready_when_canceling(goal_handle, ready: Future) -> None:
    if goal_handle.is_cancel_requested and not ready.done():
        ready.set_result(None)


def _require_positive_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f'{name} must be a finite number greater than zero')


if __name__ == '__main__':
    main()
