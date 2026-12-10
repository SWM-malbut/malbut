"""Manage detector demand and monotonic diagnostics around upstream inference."""

import gc
import math
import time
from types import SimpleNamespace

import cv2
from malbut_interfaces.msg import SensorProcessingTrace
import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.lifecycle import LifecycleNode, TransitionCallbackReturn
from sensor_msgs.msg import Image
from std_srvs.srv import SetBool
from yolo_msgs.msg import DetectionArray
from yolo_ros.yolo_node import YoloNode


class TimedYoloNode(YoloNode):
    """Use upstream inference and messages; add no second detector/tracker."""

    def __init__(self):
        """Create optional diagnostics without changing the image contract."""
        super().__init__()
        self.declare_parameter('start_enabled', True)
        self._activated = False
        self._processing_enabled = False
        self._sub = None
        self._enable_srv = None
        self._set_classes_srv = None
        self._classes = None
        self.create_service(SetBool, '~/set_processing', self._set_processing)
        self.declare_parameter('opencv_num_threads', 4)
        max_fps = float(self.declare_parameter('max_fps', 0.0).value)
        if not math.isfinite(max_fps) or max_fps < 0.0:
            raise ValueError('max_fps must be finite and nonnegative')
        self._min_interval_ns = int(1_000_000_000 / max_fps) if max_fps > 0.0 else 0
        self._last_infer_ns = None
        self.declare_parameter(
            'processing_trace_topic', '/perception/yolo_processing_trace'
        )
        cv2.setNumThreads(int(self.get_parameter('opencv_num_threads').value))
        self._timing_sequence = 0
        self._timing_pub = self.create_publisher(
            SensorProcessingTrace,
            str(self.get_parameter('processing_trace_topic').value), 100,
        )
        tracking_topic = self.declare_parameter('tracking_detections_topic', '').value
        self._tracking_threshold = self.declare_parameter(
            'tracking_detection_threshold', 0.15,
        ).value
        if not 0.0 < self._tracking_threshold <= 1.0:
            raise ValueError('tracking_detection_threshold must be in (0, 1]')
        self._tracking_publisher = (
            self.create_publisher(DetectionArray, tracking_topic, 10) if tracking_topic else None
        )

    def _publish_for_tracking(self, message, public_publisher, public_threshold):
        """Split a single detector result without exposing weak boxes publicly."""
        person = DetectionArray(header=message.header)
        person.detections = [
            detection for detection in message.detections
            if detection.class_id == 0 or detection.class_name == 'person'
        ]
        message.detections = [
            detection for detection in message.detections if detection.score >= public_threshold
        ]
        public_publisher.publish(message)
        self._tracking_publisher.publish(person)

    def on_activate(self, state):
        """Complete one inference before admitting any live RGB frames."""
        self._enable_srv = self.create_service(SetBool, 'enable', self.enable_cb)
        if self.model_type in ('World', 'YOLOE'):
            self._ensure_class_service()
        LifecycleNode.on_activate(self, state)
        try:
            started = time.monotonic()
            self._load_model()
            self._warm_model()
            self._change_processing(bool(self.get_parameter('start_enabled').value))
        except Exception as error:
            self.get_logger().error(f'Detector activation failed: {error}')
            self.on_deactivate(state)
            return TransitionCallbackReturn.ERROR
        self._activated = True
        self.get_logger().info(
            f'Detector warmed up on {self.device} in {time.monotonic() - started:.2f}s')
        return TransitionCallbackReturn.SUCCESS

    def _warm_model(self):
        # Use the real prediction path and configured input size. No camera
        # dependency, synthetic output, trace, or background worker is needed.
        step = self.imgsz_width * 3
        frame = Image(
            height=self.imgsz_height, width=self.imgsz_width, encoding='bgr8',
            step=step, data=bytes(self.imgsz_height * step))
        publisher, enabled = self._pub, self.enable
        try:
            self._pub = SimpleNamespace(publish=lambda _: None)
            self.enable = True
            super().image_cb(frame)
        finally:
            self.enable = enabled
            self._pub = publisher

    def _load_model(self):
        if hasattr(self, 'yolo'):
            return
        # Reuse the upstream model factory, prediction settings and result parser.
        model = self.type_to_model[self.model_type](self.model)
        model.to(self.device)
        if self.fuse_model and self.model_type != 'YOLOE':
            try:
                model.fuse()
            except TypeError as error:
                self.get_logger().warning(f'Error while fuse: {error}')
        if self._classes is not None:
            model.set_classes(self._classes)
        if hasattr(model, 'set_classes'):
            self._ensure_class_service()
        self.yolo = model

    def _ensure_class_service(self):
        if self._set_classes_srv is None:
            from yolo_msgs.srv import SetClasses

            self._set_classes_srv = self.create_service(
                SetClasses, 'set_classes', self.set_classes_cb)

    def _release_model(self):
        if hasattr(self, 'yolo'):
            del self.yolo
            gc.collect()
            if 'cuda' in self.device:
                import torch

                torch.cuda.empty_cache()

    def enable_cb(self, request, response):
        """Preserve upstream enable service without overriding Manager demand."""
        previous = self.enable
        self.enable = request.data
        try:
            self._change_processing(self._processing_enabled)
        except Exception as error:
            self.enable = previous
            response.success, response.message = False, str(error)
            return response
        response.success = True
        return response

    def set_classes_cb(self, request, response):
        """Apply an explicit class selection to the resident model."""
        try:
            self.yolo.set_classes(request.classes)
            self._classes = list(request.classes)
        except Exception as error:
            self.get_logger().error(f'Error setting classes: {error}')
        return response

    def on_deactivate(self, state):
        """Release weights and endpoints without assuming they were ever loaded."""
        self._activated = False
        self._change_processing(False)
        self._release_model()
        for name in ('_enable_srv', '_set_classes_srv'):
            service = getattr(self, name)
            if service is not None:
                self.destroy_service(service)
                setattr(self, name, None)
        return LifecycleNode.on_deactivate(self, state)

    def _change_processing(self, enabled):
        wanted = enabled and self.enable
        if wanted and self._sub is None:
            self._sub = self.create_subscription(
                Image, 'image_raw', self.image_cb, self.image_qos_profile)
        elif not wanted and self._sub is not None:
            self.destroy_subscription(self._sub)
            self._sub = None
        self._processing_enabled = enabled

    def _set_processing(self, request, response):
        if not self._activated:
            response.success, response.message = False, 'detector is not configured'
            return response
        try:
            self._change_processing(request.data)
        except Exception as error:
            response.success = False
            response.message = f'detector subscription change failed: {error}'
            return response
        response.success = True
        return response

    def image_cb(self, message):
        """Measure before inference, retaining the exact source RGB stamp."""
        if not self._processing_enabled or not self.enable:
            return
        received_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        min_interval_ns = getattr(self, '_min_interval_ns', 0)
        last_infer_ns = getattr(self, '_last_infer_ns', None)
        if (min_interval_ns > 0 and last_infer_ns is not None
                and received_ns - last_infer_ns < min_interval_ns):
            return
        self._last_infer_ns = received_ns
        if self._tracking_publisher is not None:
            # The upstream inference/parser publishes through _pub. The
            # standalone single-threaded executor owns this callback exclusively.
            public_publisher = self._pub
            public_threshold = self.threshold
            self.threshold = min(public_threshold, self._tracking_threshold)
            self._pub = SimpleNamespace(publish=lambda result: self._publish_for_tracking(
                result, public_publisher, public_threshold,
            ))
            try:
                super().image_cb(message)
            finally:
                self._pub = public_publisher
                self.threshold = public_threshold
        else:
            super().image_cb(message)
        self._timing_sequence += 1
        trace = SensorProcessingTrace()
        trace.source_stamp = message.header.stamp
        trace.receipt_steady_time_ns = received_ns
        trace.publish_steady_time_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        trace.sequence = self._timing_sequence
        trace.source = 'camera'
        self._timing_pub.publish(trace)


def main(args=None):
    """Start one detector for the lifetime of this Bringup process."""
    rclpy.init(args=args)
    node = None
    try:
        node = TimedYoloNode()
        if node.trigger_configure() != TransitionCallbackReturn.SUCCESS:
            raise RuntimeError('upstream YOLO configure failed')
        if node.trigger_activate() != TransitionCallbackReturn.SUCCESS:
            raise RuntimeError('upstream YOLO activation failed')
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
