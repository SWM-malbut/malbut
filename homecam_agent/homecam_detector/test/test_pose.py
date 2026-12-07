"""Tests for YOLO26 pose post-processing and inference rate limiting."""

import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from homecam_detector.pose import PersonPoseEstimator, PersonPoseGate


@pytest.mark.parametrize('shape,accepted', [([1, 300, 57], True), ([1, 56, 8400], False)])
def test_model_contract_is_checked_before_camera_frames(tmp_path, monkeypatch, shape, accepted):
    path = tmp_path / 'pose.onnx'
    path.write_bytes(b'fake graph; runtime is replaced')
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=shape)],
    )
    monkeypatch.setitem(sys.modules, 'onnxruntime',
                        SimpleNamespace(InferenceSession=lambda *a, **kw: session))
    if accepted:
        assert PersonPoseEstimator(str(path))._input_name == 'images'
    else:
        with pytest.raises(RuntimeError, match='end-to-end pose ONNX'):
            PersonPoseEstimator(str(path))


class _FakeOrtSession:
    def __init__(self, output: np.ndarray) -> None:
        self._output = output
        self.inputs = []

    def run(self, outputs, inputs):
        self.inputs.append((outputs, inputs))
        return [self._output]


def _estimator_with_output(output: np.ndarray) -> PersonPoseEstimator:
    estimator = PersonPoseEstimator.__new__(PersonPoseEstimator)
    estimator._session = _FakeOrtSession(output)
    estimator._input_name = "images"
    estimator._confidence = 0.45
    estimator._keypoint_threshold = 0.5
    estimator._input_size = 640
    return estimator


def _pose_row(confidence: float = 0.9) -> np.ndarray:
    row = np.zeros(57, dtype=np.float32)
    row[:6] = [64.0, 128.0, 576.0, 640.0, confidence, 0.0]
    for index in range(17):
        offset = 6 + index * 3
        row[offset] = 64.0 + index
        row[offset + 1] = 128.0 + index
        row[offset + 2] = 0.8 if index < 12 else 0.2
    return row


def test_pose_estimator_returns_normalized_highest_person() -> None:
    output = np.array(
        [[_pose_row(0.8), _pose_row(0.95)]], dtype=np.float32
    )
    estimator = _estimator_with_output(output)

    pose = estimator.estimate(np.zeros((400, 640, 3), dtype=np.uint8))

    assert pose is not None
    assert pose.box_confidence == pytest.approx(0.95)
    assert pose.box == pytest.approx((0.1, 0.2, 0.9, 1.0))
    assert pose.visible_keypoints == 12
    assert len(pose.keypoints) == 17
    assert pose.keypoints[0].name == "nose"
    assert pose.keypoints[0].x == pytest.approx(0.1)
    assert pose.as_dict()["present"] is True
    assert estimator._session.inputs[0][1]["images"].shape == (
        1,
        3,
        640,
        640,
    )


def test_letterbox_maps_boxes_and_joints_back_to_original_rgb():
    row = _pose_row()
    # 640x400 RGB has 120px padding above and below in a 640x640 tensor.
    row[:4] = (64, 160, 576, 480)
    row[6:9] = (320, 320, .9)
    row[9:12] = (320, 10, .9)  # Padding, not a visible body joint.
    estimator = _estimator_with_output(np.array([[row]], dtype=np.float32))
    estimator._keep_aspect = True
    pose = estimator.estimate(np.zeros((400, 640, 3), dtype=np.uint8))
    assert pose.box == pytest.approx((.1, .1, .9, .9))
    assert (pose.keypoints[0].x, pose.keypoints[0].y) == pytest.approx((.5, .5))
    assert pose.keypoints[1].confidence == 0
    tensor = estimator._session.inputs[0][1]['images']
    assert tensor[0, 0, 0, 0] == pytest.approx(114 / 255)
    assert tensor[0, 0, 120, 0] == 0


def test_pose_estimator_rejects_wrong_shape_and_skips_bad_rows() -> None:
    frame = np.zeros((16, 16, 3), dtype=np.uint8)
    wrong = _estimator_with_output(np.zeros((1, 300, 56), dtype=np.float32))
    with pytest.raises(ValueError, match="57 values"):
        wrong.estimate(frame)

    row = _pose_row(0.2)
    row[0] = np.nan
    estimator = _estimator_with_output(np.array([[row]], dtype=np.float32))
    assert estimator.estimate(frame) is None


def test_pose_gate_only_limits_rate() -> None:
    gate = PersonPoseGate(inference_fps=5.0)
    assert gate.should_infer(1.0)
    assert not gate.should_infer(1.19)
    assert gate.should_infer(1.20)
    gate.reset()
    assert gate.should_infer(1.21)


def test_pose_gate_does_not_repeat_same_frame_time() -> None:
    gate = PersonPoseGate(inference_fps=5.0)
    assert gate.should_infer(0.0)
    assert not gate.should_infer(0.0)
    assert not gate.should_infer(0.1)
    assert gate.should_infer(0.2)


def test_early_gate_check_does_not_reserve_or_shift_deadline():
    gate = PersonPoseGate(5)
    assert gate.is_due(1)
    assert gate.is_due(1)
    assert gate.should_infer(1)
    assert not gate.is_due(1.1)
    assert not gate.should_infer(1.1)
    assert gate.is_due(1.2)
    assert gate.should_infer(1.2)
    gate.reset()
    assert gate.is_due(1.21)


def test_cuda_missing_or_failed_must_not_silently_use_cpu(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    path.touch()
    fake = SimpleNamespace(get_available_providers=lambda: ['CPUExecutionProvider'])
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake)
    with pytest.raises(RuntimeError, match='not installed'):
        PersonPoseEstimator(str(path), execution_provider='cuda')
    fake.get_available_providers = lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider']
    fake.InferenceSession = lambda *a, **kw: SimpleNamespace(
        get_providers=lambda: ['CPUExecutionProvider'])
    with pytest.raises(RuntimeError, match='refusing CPU-only fallback'):
        PersonPoseEstimator(str(path), execution_provider='cuda')


@pytest.mark.parametrize('provider', ['cuda', 'auto'])
def test_cuda_is_explicit_fp32_and_disables_runtime_fallback(tmp_path, monkeypatch, provider):
    path = tmp_path / 'model.onnx'
    path.touch()
    calls, passed = [], {}
    session = SimpleNamespace(
        get_providers=lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'],
        disable_fallback=lambda: calls.append('disable_fallback'),
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])

    def create(*args, **kwargs):
        calls.append('create')
        passed.update(kwargs)
        return session

    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(
        get_available_providers=lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'],
        preload_dlls=lambda: calls.append('preload'), InferenceSession=create))
    estimator = PersonPoseEstimator(str(path), execution_provider=provider)
    assert estimator.execution_provider == 'cuda'
    assert passed['providers'] == [
        ('CUDAExecutionProvider', {'use_tf32': 0}), 'CPUExecutionProvider']
    assert calls == ['preload', 'create', 'disable_fallback']


def test_auto_selects_cpu_only_when_cuda_is_absent(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    path.touch()
    selected = []
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])
    def create(*args, **kwargs):
        selected.append(kwargs['providers'])
        return session
    fake = SimpleNamespace(get_available_providers=lambda: ['CPUExecutionProvider'],
                           InferenceSession=create)
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake)
    assert PersonPoseEstimator(str(path), execution_provider='auto').execution_provider == 'cpu'
    assert selected == [['CPUExecutionProvider']]
    # Installed but broken CUDA must not become an unreported CPU-only run.
    fake.get_available_providers = lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider']
    session.get_providers = lambda: ['CPUExecutionProvider']
    with pytest.raises(RuntimeError, match='refusing CPU-only fallback'):
        PersonPoseEstimator(str(path), execution_provider='auto')


def test_explicit_cpu_does_not_initialize_available_cuda(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    path.touch()
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])
    def create(*args, **kwargs):
        assert kwargs['providers'] == ['CPUExecutionProvider']
        return session
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(InferenceSession=create))
    assert PersonPoseEstimator(str(path), execution_provider='cpu').execution_provider == 'cpu'


def test_thread_and_spinning_options_are_explicit(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    path.touch()
    entries, passed = {}, {}
    options = SimpleNamespace(add_session_config_entry=entries.__setitem__)
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])

    def create(*args, **kwargs):
        passed.update(kwargs)
        return session
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(
        SessionOptions=lambda: options, InferenceSession=create))
    PersonPoseEstimator(str(path), intra_op_num_threads=2, allow_spinning=False)
    assert options.intra_op_num_threads == 2
    assert passed['providers'] == ['CPUExecutionProvider']
    assert entries == {
        'session.intra_op.allow_spinning': '0', 'session.inter_op.allow_spinning': '0'}


def test_estimate_all_keeps_distinct_people_and_weak_candidates():
    left = _pose_row(0.8)
    left[:4] = [10, 10, 210, 310]
    right = _pose_row(0.3)
    right[:4] = [310, 50, 600, 200]
    estimator = _estimator_with_output(np.array([[right, left]]))
    frame = np.zeros((400, 640, 3), dtype=np.uint8)
    assert len(estimator.estimate_all(frame)) == 1
    poses = estimator.estimate_all(frame, confidence_threshold=0.1)
    assert len(poses) == 2
    assert [p.box_confidence for p in poses] == pytest.approx([0.8, 0.3])
    # One session.run per API call; not one inference per person.
    assert len(estimator._session.inputs) == 2


def test_estimate_all_filters_duplicate_and_degenerate_boxes():
    high = _pose_row(0.9)
    duplicate = _pose_row(0.4)
    invalid = _pose_row(0.8)
    invalid[:4] = [50, 10, 20, 40]
    estimator = _estimator_with_output(np.array([[high, duplicate, invalid]]))
    poses = estimator.estimate_all(np.zeros((16, 16, 3), np.uint8), confidence_threshold=0.1)
    assert len(poses) == 1
    assert poses[0].box_confidence == pytest.approx(0.9)


@pytest.mark.parametrize("threshold", [-1, 1.1, float("nan"), float("inf")])
def test_estimate_all_rejects_bad_candidate_floor(threshold):
    estimator = _estimator_with_output(np.array([[_pose_row()]]))
    with pytest.raises(ValueError, match="threshold"):
        estimator.estimate_all(np.zeros((16, 16, 3), np.uint8), confidence_threshold=threshold)
    assert estimator._session.inputs == []


def test_estimate_all_handles_empty_output_without_marking_failure():
    estimator = _estimator_with_output(np.zeros((1, 0, 57), np.float32))
    assert estimator.estimate_all(np.zeros((16, 16, 3), np.uint8)) == ()


def test_crowd_size_filter_and_detection_cap_keep_foreground_lying_person():
    # Horizontal lying person (wide, short) must survive min_box_size=0.14 and max_detections=2.
    lying = _pose_row(0.25)
    lying[:4] = [100.0, 260.0, 320.0, 340.0]  # w=0.344, h=0.125 -> max=0.344
    close_standing = _pose_row(0.85)
    close_standing[:4] = [360.0, 60.0, 540.0, 520.0]  # w=0.281, h=0.719
    distant_a = _pose_row(0.95)
    distant_a[:4] = [10.0, 100.0, 60.0, 200.0]  # w=0.078, h=0.156
    tiny_far = _pose_row(0.99)
    tiny_far[:4] = [560.0, 100.0, 600.0, 170.0]  # w=0.063, h=0.109 (< 0.14)
    estimator = _estimator_with_output(
        np.array([[tiny_far, distant_a, lying, close_standing]], dtype=np.float32)
    )
    estimator._min_box_size = 0.14
    estimator._max_detections = 2
    poses = estimator.estimate_all(
        np.zeros((400, 640, 3), dtype=np.uint8), confidence_threshold=0.20,
    )
    assert len(poses) == 2
    assert [p.box_confidence for p in poses] == pytest.approx([0.85, 0.25])


class _FakeEngine:
    num_io_tensors = 2

    def __init__(self, output_shape, context=object()):
        self._shapes = {'images': (1, 3, 640, 640), 'output0': output_shape}
        self._context = context

    def get_tensor_name(self, index):
        return ('images', 'output0')[index]

    def get_tensor_mode(self, name):
        return 'input' if name == 'images' else 'output'

    def get_tensor_shape(self, name):
        return self._shapes[name]

    def get_tensor_dtype(self, name):
        return np.float32

    def create_execution_context(self):
        return self._context


def _fake_tensorrt(engine):
    def logger(level=0):
        return None
    logger.ERROR = 0
    return SimpleNamespace(
        Logger=logger,
        Runtime=lambda logger: SimpleNamespace(deserialize_cuda_engine=lambda data: engine),
        TensorIOMode=SimpleNamespace(INPUT='input'), nptype=lambda dtype: dtype)


class _FakeCuda:
    def __init__(self):
        self.freed, self._next = [], 4096

    def cudaMalloc(self, reference, size):
        reference._obj.value = self._next
        self._next += 4096
        return 0

    def cudaMemcpy(self, destination, source, size, kind):
        return 0

    def cudaFree(self, pointer):
        self.freed.append(pointer)
        return 0


def _with_engine(tmp_path, monkeypatch, engine, *, engine_is_stale=False):
    from homecam_detector import trt_session
    model = tmp_path / 'pose.onnx'
    model.touch()
    built = trt_session.engine_path_for(model)
    built.touch()
    stamp = model.stat().st_mtime
    os.utime(built, (stamp, stamp - 10 if engine_is_stale else stamp + 10))
    monkeypatch.setitem(sys.modules, 'tensorrt', _fake_tensorrt(engine))
    cuda = _FakeCuda()
    monkeypatch.setattr(trt_session, '_load_cuda_runtime', lambda: cuda)
    return model, cuda


@pytest.mark.parametrize('provider', ['auto', 'tensorrt'])
def test_engine_beside_model_runs_without_onnx_runtime(tmp_path, monkeypatch, provider):
    model, _ = _with_engine(tmp_path, monkeypatch, _FakeEngine((1, 300, 57)))
    monkeypatch.setitem(sys.modules, 'onnxruntime', None)  # importing it would fail
    estimator = PersonPoseEstimator(str(model), execution_provider=provider)
    assert estimator.execution_provider == 'tensorrt'
    assert estimator._input_name == 'images' and not estimator.tensorrt_fallback_reason


def test_auto_without_engine_keeps_onnx_runtime_and_says_nothing(tmp_path, monkeypatch):
    model = tmp_path / 'pose.onnx'
    model.touch()
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(
        get_available_providers=lambda: ['CPUExecutionProvider'],
        InferenceSession=lambda *a, **kw: session))
    estimator = PersonPoseEstimator(str(model), execution_provider='auto')
    assert estimator.execution_provider == 'cpu' and estimator.tensorrt_fallback_reason == ''
    with pytest.raises(RuntimeError, match='TensorRT pose engine not found'):
        PersonPoseEstimator(str(model), execution_provider='tensorrt')


@pytest.mark.parametrize('engine,stale,reason', [
    (None, False, 'rebuild it on this robot'),
    (_FakeEngine((1, 300, 57)), True, 'older than the model'),
    (_FakeEngine((1, 56, 8400)), False, 'end-to-end pose engine'),
])
def test_unusable_engine_falls_back_under_auto_but_fails_when_required(
        tmp_path, monkeypatch, engine, stale, reason):
    model, cuda = _with_engine(tmp_path, monkeypatch, engine, engine_is_stale=stale)
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name='images', shape=[1, 3, 640, 640])],
        get_outputs=lambda: [SimpleNamespace(shape=[1, 300, 57])])
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(
        get_available_providers=lambda: ['CPUExecutionProvider'],
        InferenceSession=lambda *a, **kw: session))
    estimator = PersonPoseEstimator(str(model), execution_provider='auto')
    assert estimator.execution_provider == 'cpu'
    assert reason in estimator.tensorrt_fallback_reason
    with pytest.raises(RuntimeError, match=reason):
        PersonPoseEstimator(str(model), execution_provider='tensorrt')
    if engine is not None and not stale:
        assert len(cuda.freed) == 4  # both buffers of both rejected sessions


def test_tensorrt_session_checks_shape_and_reports_failed_inference(tmp_path, monkeypatch):
    from homecam_detector.trt_session import TensorRTSession
    results = [True, False]
    context = SimpleNamespace(execute_v2=lambda bindings: results.pop(0))
    model, cuda = _with_engine(tmp_path, monkeypatch, _FakeEngine((1, 300, 57), context))
    session = PersonPoseEstimator(str(model), execution_provider='tensorrt')._session
    assert isinstance(session, TensorRTSession)
    blob = np.zeros((1, 3, 640, 640), dtype=np.float32)
    assert session.run(None, {'images': blob})[0].shape == (1, 300, 57)
    with pytest.raises(ValueError, match='does not match engine'):
        session.run(None, {'images': blob[:, :, :320]})
    with pytest.raises(RuntimeError, match='TensorRT inference failed'):
        session.run(None, {'images': blob})
    session.close()
    session.close()
    assert len(cuda.freed) == 2
