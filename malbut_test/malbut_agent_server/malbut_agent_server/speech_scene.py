"""One transient RGB snapshot and small observations on the existing Agent node."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import io
import math
import os
import re
from threading import Event, RLock
import time
import unicodedata


MAX_FRAME_AGE_S = 2.0
MAX_SETTINGS_AGE_S = 30.0
MAX_JPEG_BYTES = 256 * 1024
SCENE_INPUT_TIMEOUT_S = 1.0
_TURN_IMAGE_PATTERN = re.compile(
    r'카메라|화면|사진|영상|보여|보이|봐줘|봐봐|보세요|살펴|둘러|'
    r'눈앞|앞에|앞(?:좀)?봐|뒤에|옆에|왼쪽|오른쪽|주변|근처|어디야|어디에|어디있|'
    r'여기(?!까지)|저기|거기|이쪽|저쪽|그쪽|누구|사람|불켜|불꺼|문열|문닫|'
    r'장애물|물건|놓여|어지러|깨끗|무슨색|표정|생겼|'
    r'(?:지금|입은|입고|옷|얼굴|머리|방|벽|바닥|하늘|앞|옆|뒤|여기|저기|이거|저거|이것|저것).*색깔|'
    r'색깔.*(?:보여|보이|알수있|맞춰|확인)|'
    r'이동|가줘|(?<!돌아)가자|가봐|가줄|와줘|와봐|이리|저리|앞으로|뒤로|후진|'
    r'회전|돌아(?!가[자고며면니])|돌려|틀어|움직(?!임)|비켜|따라|순찰|정찰|'
    r'(?<![가-힣])지도|(?:새|저장|현재|기존|내|우리집)지도|맵|탐색|위치|좌표|경유|안내'
)
_DEICTIC_COLOR_PATTERN = re.compile(r'(?:^|[\s,])(?:이|저)\s+[^\n]{0,12}색깔')
_NON_VISUAL_WEATHER_PATTERN = re.compile(
    r'날씨|기온|최고기온|최저기온|강수|예보|미세먼지'
)
_NON_VISUAL_HOMECAM_PATTERN = re.compile(r'홈캠')
_NON_VISUAL_PAST_PATROL_PATTERN = re.compile(
    r'(?:지난|아까|방금|그|이전|최근)순찰|순찰(?:사진|기록|영상|결과|이력|내역)|순찰에서'
)
_LIVE_ROBOT_MOTION_OR_VIEW_PATTERN = re.compile(
    r'이동|움직(?!임)|앞으로|뒤로|후진|왼쪽|오른쪽|회전|돌아줘|돌려|따라와|비켜|'
    r'눈앞|앞에|앞(?:좀)?봐|뒤에|옆에|주변|장애물|표정|생겼|입은|옷'
)


def needs_turn_image(
    utterance: str,
    *,
    navigation_locations=(),
    navigation_confirmation: str = '',
    mapping_name_requested: bool = False,
) -> bool:
    """Capture a live RGB frame only when the utterance asks for visual or spatial context."""
    if navigation_confirmation or mapping_name_requested:
        return True
    if not isinstance(utterance, str) or not utterance.strip():
        return False
    from malbut_agent_server.companion_dialogue import requests_current_view

    if requests_current_view(utterance):
        return True
    normalized = unicodedata.normalize('NFC', utterance)
    compact = re.sub(r'[\s.!?~。！？,]', '', normalized).lower()
    if (
        (_NON_VISUAL_WEATHER_PATTERN.search(compact)
         or _NON_VISUAL_HOMECAM_PATTERN.search(compact)
         or _NON_VISUAL_PAST_PATROL_PATTERN.search(compact))
        and not _LIVE_ROBOT_MOTION_OR_VIEW_PATTERN.search(compact)
    ):
        return False
    if _TURN_IMAGE_PATTERN.search(compact) or _DEICTIC_COLOR_PATTERN.search(normalized):
        return True
    for location in navigation_locations or ():
        if isinstance(location, str):
            target = re.sub(r'\s+', '', unicodedata.normalize('NFC', location)).lower()
            if target and target in compact:
                return True
    return False


@dataclass(frozen=True)
class TurnImage:
    """Keep bytes out of request JSON, SQLite, traces and conversation history."""

    jpeg: bytes = field(repr=False)
    allowed: object = field(repr=False, compare=False)

    def usable(self):
        """Recheck freshness and permission at the actual provider boundary."""
        return (isinstance(self.jpeg, bytes) and 0 < len(self.jpeg) <= MAX_JPEG_BYTES
                and bool(self.allowed()))


@dataclass(eq=False)
class PendingTurnScene:
    """Capture once after memory lookup, immediately before model preparation."""

    capture: object = field(repr=False, compare=False)
    _lock: object = field(default_factory=RLock, repr=False, compare=False)
    _result: object = field(default=None, init=False, repr=False, compare=False)

    def resolve(self):
        with self._lock:
            if self._result is None:
                # Failures are final too; a retry must never silently change views.
                self._result = ({'image': {'available': False, 'reason': 'capture_failed'}}, None)
                try:
                    self._result = self.capture()
                except Exception:
                    pass  # Text dialogue still works without a camera.
            metadata, image = self._result
            return dict(metadata), image

    def __deepcopy__(self, memo):
        return self  # Internal request copies share this turn's capture.


class LatestScene:
    """Retain at most one RGB frame; compress only when a speech turn needs it."""

    def __init__(self, *, cloud_settings_required, enabled=True, clock=time.monotonic):
        self.clock = clock
        self.enabled = enabled
        self.required = cloud_settings_required
        self._lock = RLock()
        self._frame = None
        self._permission = None
        self._epoch = 0

    def observe_settings(self, message):
        """Camera/cloud consent is independent of the fall-monitor enabled switch."""
        now = self.clock()
        checked = message.server_checked_at
        fresh_checked = math.isfinite(checked) and 0 <= now - checked <= MAX_SETTINGS_AGE_S
        confirmed = message.check_state == 'confirmed' and fresh_checked
        camera_on = bool(message.camera_enabled)
        consent_on = bool(message.cloud_consent)
        valid = confirmed and camera_on and consent_on
        if valid:
            block_reason = None
        elif not confirmed:
            block_reason = 'settings_unavailable'
        elif not camera_on:
            block_reason = 'camera_disabled'
        else:
            block_reason = 'cloud_consent_required'
        with self._lock:
            if self._permission is not None and valid:
                previous_valid, previous_checked, _ = self._permission
                if checked < previous_checked or (
                    checked == previous_checked and not previous_valid
                ):
                    return  # A replay must not undo an observed OFF/failed check.
            previous = self._permitted(now)
            self._permission = (valid, checked, block_reason)
            if not valid or previous != valid:
                self._epoch += 1
                self._frame = None

    def _unavailability_reason(self, now):
        if not self.enabled:
            return 'scene_images_disabled'
        if self._permission is None:
            return 'settings_unavailable' if self.required else None
        valid, checked, block_reason = self._permission
        if not valid:
            return block_reason or 'settings_unavailable'
        if not (0 <= now - checked <= MAX_SETTINGS_AGE_S):
            return 'settings_stale'
        return None

    def _permitted(self, now):
        return self._unavailability_reason(now) is None

    def unavailability_reason(self):
        """Return why image capture is currently blocked, or None when permitted."""
        with self._lock:
            return self._unavailability_reason(self.clock())

    def permitted(self):
        """Check permission before subscribing to the camera for a turn."""
        with self._lock:
            return self._permitted(self.clock())

    def clear_frame(self):
        """Release raw pixels without revoking an already frozen turn image."""
        with self._lock:
            self._frame = None

    def observe_image(self, image, source_stamp, source_age):
        """Never accumulate camera frames or accept stale/future source timestamps."""
        now = self.clock()
        with self._lock:
            if (self._permitted(now) and math.isfinite(source_age)
                    and 0 <= source_age <= MAX_FRAME_AGE_S):
                self._frame = (image, now, source_stamp, self._epoch, source_age)
                return True
            else:
                self._frame = None
                return False

    def capture(self, encode):
        """Freeze this turn's image; retries may reuse it but never silently recapture."""
        with self._lock:
            frame = self._frame
            reason = self._unavailability_reason(self.clock())
            if reason is not None:
                return {'available': False, 'reason': reason}, None
            if frame is None:
                return {'available': False, 'reason': 'camera_frame_unavailable'}, None
        raw, received, stamp, epoch, initial_age = frame

        def allowed():
            with self._lock:
                age = self.clock() - received
                return (self._permitted(self.clock()) and self._epoch == epoch
                        and 0 <= age and initial_age + age <= MAX_FRAME_AGE_S)

        if not allowed():
            return {'available': False, 'reason': 'stale_frame'}, None
        try:
            jpeg = encode(raw)
        except Exception:
            return {'available': False, 'reason': 'encoding_failed'}, None
        if not isinstance(jpeg, bytes) or not 0 < len(jpeg) <= MAX_JPEG_BYTES or not allowed():
            return {'available': False, 'reason': 'frame_unavailable'}, None
        return {
            'available': True, 'source_stamp_s': stamp,
            'age_s': round(initial_age + self.clock() - received, 3),
            'sha256': hashlib.sha256(jpeg).hexdigest(),
        }, TurnImage(jpeg, allowed)


def _decode_ros_image_rgb(message):
    """Convert a ROS sensor_msgs/Image into a PIL RGB Image without cv_bridge/cv2."""
    import numpy as np
    from PIL import Image

    height = int(message.height)
    width = int(message.width)
    if height <= 0 or width <= 0:
        raise ValueError('invalid image dimensions')
    encoding = str(getattr(message, 'encoding', '') or '').strip().lower()
    data = message.data
    try:
        raw = np.frombuffer(data, dtype=np.uint8)
    except TypeError:
        raw = np.asarray(data, dtype=np.uint8)
    step = int(getattr(message, 'step', 0) or 0)

    def rows(channels: int, itemsize: int = 1) -> np.ndarray:
        min_step = width * channels * itemsize
        row_bytes = step or min_step
        if row_bytes < min_step or raw.size < height * row_bytes:
            raise ValueError('truncated image buffer')
        trimmed = raw[:height * row_bytes].reshape(height, row_bytes)[:, :min_step]
        if itemsize == 1:
            if channels == 1:
                return trimmed.reshape(height, width)
            return trimmed.reshape(height, width, channels)
        dtype = '>u2' if getattr(message, 'is_bigendian', 0) else '<u2'
        array = np.ascontiguousarray(trimmed).view(dtype)
        return array.reshape(height, width) if channels == 1 else array.reshape(height, width, channels)

    if encoding in ('rgb8', '8uc3'):
        return Image.fromarray(np.ascontiguousarray(rows(3)), mode='RGB')
    if encoding == 'bgr8':
        return Image.fromarray(np.ascontiguousarray(rows(3)[:, :, ::-1]), mode='RGB')
    if encoding in ('rgba8', '8uc4'):
        return Image.fromarray(np.ascontiguousarray(rows(4)[:, :, :3]), mode='RGB')
    if encoding == 'bgra8':
        return Image.fromarray(np.ascontiguousarray(rows(4)[:, :, 2::-1]), mode='RGB')
    if encoding in ('mono8', '8uc1'):
        return Image.fromarray(np.ascontiguousarray(rows(1)), mode='L').convert('RGB')
    if encoding in ('mono16', '16uc1'):
        gray = np.ascontiguousarray((rows(1, itemsize=2) >> 8).astype(np.uint8))
        return Image.fromarray(gray, mode='L').convert('RGB')
    raise ValueError(f'unsupported image encoding: {encoding}')


class RosSpeechScene:
    """Add subscriptions to the existing communication node, not another ROS node."""

    def __init__(self, node, missions):
        from malbut_interfaces.msg import FallSettingsSnapshot, SystemState
        from rclpy.qos import DurabilityPolicy, QoSProfile
        from tf2_ros import Buffer, TransformListener

        self.node, self.missions = node, missions
        self._lock = RLock()
        self._sample_lock = RLock()
        self._closed = Event()
        self._frame_received = Event()
        self._sampling_images = False
        self._system = None
        self._buffer = Buffer()
        # Keep the small TF stream warm: reconnecting can miss a slow map edge.
        self._listener = TransformListener(self._buffer, node)
        self.robot_frame = node.declare_parameter('scene_robot_frame', 'base_footprint').value
        self._images = LatestScene(
            cloud_settings_required=bool(os.environ.get('HOMECAM_BACKEND_URL')),
            enabled=bool(node.declare_parameter('scene_images_enabled', True).value),
        )
        if self._images.enabled:
            try:
                self._warm_encoder()
            except Exception:
                node.get_logger().warning('speech_scene_encoder_warmup_failed')
        self._rgb_topic = node.declare_parameter(
            'scene_rgb_topic', '/depth_cam/rgb0/image_raw').value
        self._subscriptions = [
            node.create_subscription(SystemState, '/malbut/state', self._state,
                                     QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)),
            node.create_subscription(
                FallSettingsSnapshot, '/malbut/falls/settings/snapshot',
                self._images.observe_settings,
                QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)),
        ]

    def _image(self, message):
        stamp = message.header.stamp.sec + message.header.stamp.nanosec / 1e9
        now = self.node.get_clock().now().nanoseconds / 1e9
        # Keep one bounded original; no image decoding/inference in this callback.
        if not (0 < message.width <= 4096 and 0 < message.height <= 4096
                and len(message.data) <= 16 * 1024 * 1024):
            return
        with self._lock:
            if (self._sampling_images and not self._closed.is_set()
                    and self._images.observe_image(message, stamp, now - stamp)):
                self._frame_received.set()

    def _state(self, message):
        groups = ('active_foreground_missions', 'active_background_missions',
                  'pending_missions', 'suspended_missions')
        value = {'system_state': int(message.system_state), 'control_mode': int(message.control_mode)}
        for name in groups:
            value[name] = [{'capability_id': item.capability_id[:128], 'state': int(item.state)}
                           for item in getattr(message, name)[:16]]
        with self._lock:
            self._system = (time.monotonic(), value)

    @staticmethod
    def _warm_encoder():
        """Load codecs before receiving a frame with a two-second lifetime."""
        import numpy as np
        from PIL import Image

        np.zeros((1, 1, 3), dtype=np.uint8)
        Image.new('RGB', (1, 1)).save(io.BytesIO(), format='JPEG')

    @staticmethod
    def _encode(message):
        image = _decode_ros_image_rgb(message)
        image.thumbnail((640, 400))
        output = io.BytesIO()
        image.save(output, format='JPEG', quality=75)
        return output.getvalue()

    def _pose(self):
        try:
            from rclpy.time import Time

            transform = self._buffer.lookup_transform('map', self.robot_frame, Time())
            stamp = transform.header.stamp.sec + transform.header.stamp.nanosec / 1e9
            age = self.node.get_clock().now().nanoseconds / 1e9 - stamp
            p, q = transform.transform.translation, transform.transform.rotation
            yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y*q.y + q.z*q.z))
            if 0 <= age <= MAX_FRAME_AGE_S and all(math.isfinite(v) for v in (p.x, p.y, yaw)):
                return {'frame_id': 'map', 'x': p.x, 'y': p.y,
                        'yaw_deg': math.degrees(yaw), 'age_s': round(age, 3)}
        except Exception:
            pass  # Unknown TF is not a fabricated (0, 0) position.
        return None

    @contextmanager
    def _sensor_window(self):
        """Receive fresh inputs only while the dialogue worker prepares a turn."""
        from rclpy.qos import QoSProfile, ReliabilityPolicy
        from sensor_msgs.msg import Image

        image_subscription = None
        self._images.clear_frame()
        self._frame_received.clear()
        # A robot without an active camera must keep text-only dialogue fast.
        want_image = (self._images.permitted() and not self._closed.is_set()
                      and self.node.count_publishers(self._rgb_topic) > 0)
        try:
            with self._lock:
                self._sampling_images = want_image
            if want_image:
                image_subscription = self.node.create_subscription(
                    Image, self._rgb_topic, self._image,
                    QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))
            deadline = time.monotonic() + SCENE_INPUT_TIMEOUT_S
            while not self._closed.is_set() and time.monotonic() < deadline:
                image_ready = (not want_image or self._frame_received.is_set()
                               or not self._images.permitted())
                if image_ready:
                    break
                self._closed.wait(.02)
            yield
        finally:
            # A callback already dispatched by the executor cannot retain raw
            # pixels after this turn, even while its subscription is destroyed.
            with self._lock:
                self._sampling_images = False
                self._images.clear_frame()
            if image_subscription is not None:
                self.node.destroy_subscription(image_subscription)

    def prepare_turn(self):
        return self.snapshot(defer_image=True)

    def prepare_text_turn(self):
        """Collect map/pose/mission context without subscribing to the RGB camera."""
        return self.snapshot(defer_image=False, include_image=False)

    def prepare_image(self):
        """A guest may request a current view, without the owner's map/missions."""
        return PendingTurnScene(self._image_snapshot)

    def _image_snapshot(self):
        def _encode_logged(raw):
            try:
                return self._encode(raw)
            except Exception as exc:
                get_logger = getattr(self.node, 'get_logger', None)
                if callable(get_logger):
                    get_logger().warning(
                        f'speech_scene_encode_failed: {type(exc).__name__}: {exc}'
                    )
                raise

        with self._sample_lock:
            if self._closed.is_set():
                return {'image': {'available': False, 'reason': 'scene_closed'}}, None
            with self._sensor_window():
                metadata, image = self._images.capture(_encode_logged)
        return {'image': metadata}, image

    def snapshot(self, *, defer_image=False, include_image=True):
        """Bound sensor startup to one second off the ROS thread, then unsubscribe."""
        scene = {'image': {'available': False, 'reason': 'scene_closed'},
                 'map': None, 'pose': None, 'missions': None}
        attachment = None
        with self._sample_lock:
            if not self._closed.is_set():
                if self.missions is not None:
                    scene['map'] = self.missions.map_context()
                if not include_image:
                    scene['image'] = {'available': False, 'reason': 'not_requested'}
                elif defer_image:
                    scene['image'] = {'available': False, 'reason': 'pending_capture'}
                    # Refresh pose/map with RGB if the robot moved during lookup.
                    attachment = PendingTurnScene(self.snapshot)
                else:
                    metadata, attachment = self._image_snapshot()
                    scene.update(metadata)
                if scene['map'] is not None:
                    scene['pose'] = self._pose()
        with self._lock:
            # Manager publishes transitions, not heartbeats. Keep its latched
            # observation with age, and never present it as proof of liveness.
            if self._system is not None and self.node.count_publishers('/malbut/state') > 0:
                scene['missions'] = {
                    **self._system[1], 'source': 'latched_transition',
                    'observed_age_s': round(max(0.0, time.monotonic() - self._system[0]), 3),
                }
        return scene, attachment

    def close(self):
        """Interrupt a pending sample and release inputs before node destruction."""
        self._closed.set()
        self._images.enabled = False
        with self._sample_lock:
            self._images.clear_frame()
            if self._listener is not None:
                self._listener.unregister()
                self._listener = None
            self._buffer.clear()
