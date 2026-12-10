"""Rate-limited YOLO26 pose inference and normalized observations."""

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Dict, Optional, Tuple

import cv2
import numpy as np

from .onnx_session import create_session
from .trt_session import TensorRTSession, engine_path_for


COCO_KEYPOINT_NAMES = (
    "nose",
    "left_eye",
    "right_eye",
    "left_ear",
    "right_ear",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
)


@dataclass(frozen=True)
class PoseKeypoint:
    """One COCO keypoint in normalized source-image coordinates."""

    name: str
    x: float
    y: float
    confidence: float


@dataclass(frozen=True)
class PersonPose:
    """One person's pose in normalized source-image coordinates."""

    box_confidence: float
    box: Tuple[float, float, float, float]
    keypoints: Tuple[PoseKeypoint, ...]
    visible_keypoints: int

    def as_dict(self) -> Dict[str, object]:
        """Return a stable JSON-compatible local ROS contract."""
        return {
            "present": True,
            "boxConfidence": self.box_confidence,
            "box": {
                "left": self.box[0],
                "top": self.box[1],
                "right": self.box[2],
                "bottom": self.box[3],
            },
            "visibleKeypoints": self.visible_keypoints,
            "keypoints": [
                {
                    "name": point.name,
                    "x": point.x,
                    "y": point.y,
                    "confidence": point.confidence,
                }
                for point in self.keypoints
            ],
        }


class PersonPoseEstimator:
    """Run a YOLO26 pose model independently of general object detection."""

    def __init__(
        self,
        model_path: str,
        confidence_threshold: float = 0.45,
        keypoint_threshold: float = 0.5,
        input_size: int = 640,
        keep_aspect: bool = False,
        *,
        execution_provider: str = 'cpu',
        intra_op_num_threads: int = 0,
        allow_spinning: bool = True,
        min_box_size: float = 0.0,
        max_detections: int = 0,
    ) -> None:
        """Load one fixed-shape end-to-end YOLO26 pose graph."""
        path = Path(model_path).expanduser()
        if not model_path or not path.is_file():
            raise FileNotFoundError(
                f"YOLO pose ONNX model not found: {model_path!r}"
            )
        # A prebuilt TensorRT engine beside the model replaces ONNX Runtime:
        # same GPU, about a third less memory. 'auto' uses it only when the
        # engine was built for a model no newer than it; 'tensorrt' requires it.
        self._session = None
        self.tensorrt_fallback_reason = ''
        engine = engine_path_for(path)
        if execution_provider == 'tensorrt' or (
                execution_provider == 'auto' and engine.is_file()):
            try:
                if engine.is_file() and engine.stat().st_mtime < path.stat().st_mtime:
                    raise RuntimeError(f'TensorRT engine is older than the model: {engine}')
                session = TensorRTSession(engine)
                if (session.input_shape != [1, 3, input_size, input_size]
                        or len(session.output_shape) != 3 or session.output_shape[0] != 1
                        or 57 not in session.output_shape[1:]):
                    session.close()
                    raise ValueError('expected fixed-size YOLO26 end-to-end pose engine')
                self._session, self.execution_provider = session, 'tensorrt'
                self._input_name = session.input_name
            except Exception as error:
                if execution_provider == 'tensorrt':
                    raise RuntimeError(
                        f'cannot load TensorRT pose engine: {error}') from error
                self.tensorrt_fallback_reason = f'{type(error).__name__}: {error}'
        if self._session is None:
            self._load_onnx(path, input_size, execution_provider,
                            intra_op_num_threads, allow_spinning)
        if (isinstance(min_box_size, bool) or not math.isfinite(min_box_size)
                or not 0.0 <= min_box_size < 1.0):
            raise ValueError("min_box_size must be in [0, 1)")
        if type(max_detections) is not int or not 0 <= max_detections <= 300:
            raise ValueError("max_detections must be an integer in [0, 300]")
        self._confidence = confidence_threshold
        self._keypoint_threshold = keypoint_threshold
        self._input_size = input_size
        self._keep_aspect = keep_aspect
        self._min_box_size = float(min_box_size)
        self._max_detections = max_detections

    def _load_onnx(self, path, input_size, execution_provider,
                   intra_op_num_threads, allow_spinning) -> None:
        try:
            import onnxruntime as ort
        except ImportError as error:
            raise RuntimeError(
                "ONNX Runtime is required for the YOLO26 pose model"
            ) from error
        try:
            self._session, self.execution_provider = create_session(
                ort, path, execution_provider=execution_provider,
                intra_op_num_threads=intra_op_num_threads, allow_spinning=allow_spinning)
            inputs = self._session.get_inputs()
            outputs = self._session.get_outputs()
            if (len(inputs) != 1 or inputs[0].shape != [1, 3, input_size, input_size]
                    or len(outputs) != 1 or len(outputs[0].shape) != 3
                    or outputs[0].shape[0] != 1
                    or 57 not in outputs[0].shape[1:]):
                raise ValueError("expected fixed-size YOLO26 end-to-end pose ONNX")
            self._input_name = inputs[0].name
        except Exception as error:
            raise RuntimeError(
                f"cannot load YOLO pose ONNX model: {error}"
            ) from error

    def estimate(self, bgr_frame: np.ndarray) -> Optional[PersonPose]:
        """Compatibility API: return the strongest qualifying pose."""
        poses = self.estimate_all(bgr_frame)
        return poses[0] if poses else None

    def estimate_all(
        self, bgr_frame: np.ndarray, *, confidence_threshold: Optional[float] = None
    ) -> Tuple[PersonPose, ...]:
        """Infer once and retain distinct person poses above the given floor.

        A lower floor is for tracking candidates, not confirmed detections.
        The default preserves the existing confidence threshold.
        """
        threshold = self._confidence if confidence_threshold is None else confidence_threshold
        if not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise ValueError("pose confidence threshold must be in [0, 1]")
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError("YOLO pose input must be a non-empty BGR image")
        source_height, source_width = bgr_frame.shape[:2]
        pad_x = pad_y = 0
        resized_width = resized_height = self._input_size
        try:
            input_frame = bgr_frame
            if getattr(self, "_keep_aspect", False):
                ratio = min(self._input_size / source_width,
                            self._input_size / source_height)
                resized_width = max(1, round(source_width * ratio))
                resized_height = max(1, round(source_height * ratio))
                pad_x = (self._input_size - resized_width) // 2
                pad_y = (self._input_size - resized_height) // 2
                input_frame = np.full(
                    (self._input_size, self._input_size, 3), 114, dtype=np.uint8)
                input_frame[pad_y:pad_y + resized_height,
                            pad_x:pad_x + resized_width] = cv2.resize(
                                bgr_frame, (resized_width, resized_height))
            blob = cv2.dnn.blobFromImage(
                input_frame,
                scalefactor=1.0 / 255.0,
                size=(self._input_size, self._input_size),
                swapRB=True,
                crop=False,
            )
            output = self._session.run(
                None, {self._input_name: blob}
            )[0]
        except cv2.error as error:
            raise RuntimeError(
                f"YOLO pose ONNX inference failed: {error}"
            ) from error
        except Exception as error:
            raise RuntimeError(
                f"YOLO pose ONNX inference failed: {error}"
            ) from error

        predictions = np.squeeze(output)
        if predictions.ndim == 1 and predictions.shape[0] == 57:
            predictions = predictions.reshape(1, -1)
        if predictions.ndim != 2:
            raise ValueError("YOLO26 pose output must be a detection matrix")
        if predictions.shape[0] == 57 and predictions.shape[1] != 57:
            predictions = predictions.T
        if predictions.shape[1] != 57:
            raise ValueError(
                "YOLO26 pose output must contain 57 values per detection"
            )

        # The graph always emits 300 rows and a frame rarely has more than a few
        # people, so reject rows in one pass instead of testing each in Python.
        # float64 keeps the comparisons identical to the former per-row floats.
        scores = predictions[:, 4].astype(np.float64)
        classes = predictions[:, 5].astype(np.float64)
        with np.errstate(invalid='ignore'):
            keep = (np.isfinite(predictions).all(axis=1)
                    & (np.abs(classes - np.rint(classes)) <= 1e-6) & (np.rint(classes) == 0)
                    & (scores >= threshold) & (scores <= 1.0))
        min_box_size = getattr(self, "_min_box_size", 0.0)
        max_detections = getattr(self, "_max_detections", 0)
        poses = []
        for row in predictions[keep]:
            # Undo padding before normalizing against the original RGB image.
            # The legacy stretch path remains unchanged (zero pad, square size).
            adjusted = row.copy()
            adjusted[[0, 2]] = (adjusted[[0, 2]] - pad_x) / resized_width * self._input_size
            adjusted[[1, 3]] = (adjusted[[1, 3]] - pad_y) / resized_height * self._input_size
            adjusted[6::3] = (adjusted[6::3] - pad_x) / resized_width * self._input_size
            adjusted[7::3] = (adjusted[7::3] - pad_y) / resized_height * self._input_size
            outside = ((adjusted[6::3] < 0) | (adjusted[6::3] > self._input_size)
                       | (adjusted[7::3] < 0) | (adjusted[7::3] > self._input_size))
            if getattr(self, "_keep_aspect", False):
                adjusted[8::3][outside] = 0
            pose = self._parse_pose(adjusted)
            width = pose.box[2] - pose.box[0]
            height = pose.box[3] - pose.box[1]
            if width > 0.0 and height > 0.0 and max(width, height) >= min_box_size:
                poses.append(pose)
        poses.sort(key=lambda pose: (-pose.box_confidence, pose.box))
        # Low-score end-to-end outputs can contain near-identical duplicates.
        # Keep overlapping people unless their boxes are almost identical.
        distinct = []
        for pose in poses:
            if not any(box_iou(pose.box, kept.box) >= 0.85 for kept in distinct):
                distinct.append(pose)
        if max_detections > 0 and len(distinct) > max_detections:
            # In crowds, retain prominent foreground subjects (including wide lying bodies)
            # instead of letting distant high-confidence passersby exhaust the cap.
            distinct.sort(key=lambda p: (
                -pose_prominence(p), -p.box_confidence, p.box,
            ))
            distinct = distinct[:max_detections]
            distinct.sort(key=lambda p: (-p.box_confidence, p.box))
        return tuple(distinct)

    def _parse_pose(self, row: np.ndarray) -> PersonPose:
        scale = float(self._input_size)
        box = tuple(
            min(1.0, max(0.0, float(value) / scale))
            for value in row[:4]
        )
        raw_keypoints = row[6:].reshape(len(COCO_KEYPOINT_NAMES), 3)
        keypoints = tuple(
            PoseKeypoint(
                name=name,
                x=min(1.0, max(0.0, float(values[0]) / scale)),
                y=min(1.0, max(0.0, float(values[1]) / scale)),
                confidence=min(1.0, max(0.0, float(values[2]))),
            )
            for name, values in zip(COCO_KEYPOINT_NAMES, raw_keypoints)
        )
        return PersonPose(
            box_confidence=float(row[4]),
            box=box,
            keypoints=keypoints,
            visible_keypoints=sum(
                point.confidence >= self._keypoint_threshold
                for point in keypoints
            ),
        )


def pose_prominence(pose: PersonPose) -> float:
    """Rank foreground subjects above tiny distant crowd boxes."""
    area = (pose.box[2] - pose.box[0]) * (pose.box[3] - pose.box[1])
    return area * (0.5 + 0.5 * pose.box_confidence)


def box_iou(left: Tuple[float, ...], right: Tuple[float, ...]) -> float:
    """Intersection over union of two normalized XYXY boxes."""
    intersection = max(0.0, min(left[2], right[2]) - max(left[0], right[0])) * max(
        0.0, min(left[3], right[3]) - max(left[1], right[1])
    )
    union = ((left[2] - left[0]) * (left[3] - left[1])
             + (right[2] - right[0]) * (right[3] - right[1]) - intersection)
    return intersection / union if union > 0 else 0.0


class PersonPoseGate:
    """Limit pose inference rate without requiring a person detection."""

    def __init__(self, inference_fps: float) -> None:
        """Create a monotonic-time gate for the requested maximum rate."""
        self._interval_sec = 1.0 / inference_fps
        self._last_inference_at: Optional[float] = None

    def should_infer(self, now: float) -> bool:
        """Reserve this frame for pose inference when it is due."""
        if not self.is_due(now):
            return False
        self._last_inference_at = now
        return True

    def is_due(self, now: float) -> bool:
        """Check before conversion without reserving or moving the deadline."""
        if (
            self._last_inference_at is not None
            and now - self._last_inference_at + 1e-9 < self._interval_sec
        ):
            return False
        return True

    def reset(self) -> None:
        """Forget the previous sample time after privacy-state changes."""
        self._last_inference_at = None
