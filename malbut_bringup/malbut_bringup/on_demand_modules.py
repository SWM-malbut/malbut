"""
On-demand ROS 2 module subprocess supervision for RuntimeControl.

Optional heavy modules (tracking, patrol, autoslam) can be deferred at startup
and spawned only when a mission actually requests their capability, then
cleanly stopped after an idle grace window to reclaim RAM and CPU on edge
hardware such as Jetson Orin NX 8 GB.
"""

import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time


ON_DEMAND_MODULES = ('tracking', 'patrol', 'autoslam')
MODULE_FOR_CAPABILITY = {
    'follow_person': 'tracking',
    'patrol': 'patrol',
    'autoslam': 'autoslam',
}
MODULE_ACTION = {
    'tracking': '/follow_person',
    'patrol': '/patrol',
    'autoslam': '/autoslam',
}
MODULE_PROCESSING_GROUP = {
    'tracking': 'person_perception',
    'patrol': 'patrol_inputs',
    'autoslam': None,
}
PROCESSING_GROUP_MODULE = {
    group: module
    for module, group in MODULE_PROCESSING_GROUP.items()
    if group is not None
}
MODULE_ARGUMENTS = {
    'tracking': (
        'rgb_topic', 'depth_topic', 'camera_info_topic', 'model_path',
        'python_executable', 'reid_python_executable', 'device',
        'reid_model_path', 'inference_backend', 'dnn_target',
        'publish_debug_image', 'scan_topic', 'global_frame', 'robot_frame',
        'static_map_topic', 'global_costmap_topic', 'following_config',
        'lidar_config', 'use_sim_time',
    ),
    'patrol': (
        'static_map_topic', 'patrol_costmap_topic', 'robot_frame', 'rgb_topic',
        'camera_info_topic', 'depth_topic', 'patrol_depth_aligned_to_rgb',
        'patrol_camera_image_rectified', 'patrol_depth_registered_frame',
        'patrol_depth_scale_m', 'room_map_file', 'use_sim_time', 'scan_topic',
        'patrol_inspection_calibration_file',
        'patrol_inspection_analysis_timeout_s',
    ),
    'autoslam': (
        'map_directory', 'static_map_topic', 'robot_frame', 'slam_params_file',
        'scan_topic', 'use_sim_time',
    ),
}

DEFAULT_IDLE_TIMEOUT_S = 90.0
DEFAULT_START_TIMEOUT_S = 45.0
STOP_SIGNALS = ((signal.SIGINT, 5.0), (signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0))
_ARG_KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def parse_specs(raw):
    """Validate a JSON object mapping allowed on-demand module names to launch specs."""
    if raw is None or raw == '':
        return {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as error:
            raise ValueError(f'on_demand_specs must be valid JSON: {error}') from error
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError('on_demand_specs must be a JSON object')
    if not isinstance(data, dict):
        raise ValueError('on_demand_specs must be a JSON object')
    validated = {}
    for name, spec in data.items():
        if name not in ON_DEMAND_MODULES:
            raise ValueError(f'unsupported on-demand module: {name}')
        if not isinstance(spec, dict):
            raise ValueError(f'on-demand spec for {name} must be an object')
        launch_file = spec.get('launch_file')
        if (not isinstance(launch_file, str) or not launch_file.strip()
                or not launch_file.endswith('.launch.py')):
            raise ValueError(f'on-demand spec for {name} needs a .launch.py path')
        arguments = spec.get('arguments', {})
        if not isinstance(arguments, dict):
            raise ValueError(f'on-demand arguments for {name} must be an object')
        clean_args = {}
        for key, value in arguments.items():
            if not isinstance(key, str) or not _ARG_KEY_RE.fullmatch(key):
                raise ValueError(f'invalid launch argument key for {name}: {key!r}')
            if not isinstance(value, str):
                raise ValueError(f'launch argument {key!r} for {name} must be a string')
            clean_args[key] = value
        validated[name] = {'launch_file': launch_file, 'arguments': clean_args}
    return validated


def build_launch_argv(spec):
    """Build a fixed, shell-free ros2 launch command for one module spec."""
    return [
        'ros2', 'launch', spec['launch_file'],
        *(
            f'{key}:={value}'
            for key, value in spec['arguments'].items()
            if value != ''
        ),
    ]


class OnDemandModuleManager:
    """Spawn configured optional modules on first demand and reap them when idle."""

    def __init__(
        self,
        specs,
        *,
        idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S,
        start_timeout_s=DEFAULT_START_TIMEOUT_S,
        log_directory=None,
        popen=subprocess.Popen,
        killpg=os.killpg,
        clock=time.monotonic,
        sleep=time.sleep,
        stop_signals=STOP_SIGNALS,
    ):
        idle = float(idle_timeout_s)
        start = float(start_timeout_s)
        if not math.isfinite(idle) or idle < 0:
            raise ValueError('on_demand_idle_timeout_s must be finite and nonnegative')
        if not math.isfinite(start) or start <= 0:
            raise ValueError('on_demand_start_timeout_s must be finite and positive')
        self._specs = parse_specs(specs)
        self.idle_timeout_s = idle
        self.start_timeout_s = start
        self.log_directory = Path(
            log_directory or (Path.home() / '.ros/malbut/on_demand_logs')
        ).expanduser()
        self._popen = popen
        self._killpg = killpg
        self._clock = clock
        self._sleep = sleep
        self._stop_signals = tuple(stop_signals)
        self._lock = threading.RLock()
        self._running = {}
        self._idle_since = {}

    def configured_modules(self):
        return frozenset(self._specs)

    def _prune_dead_locked(self):
        dead = []
        for name, entry in list(self._running.items()):
            if entry['process'].poll() is not None:
                self._close_entry(entry)
                self._running.pop(name, None)
                self._idle_since.pop(name, None)
                dead.append(name)
        return dead

    @staticmethod
    def _close_entry(entry):
        log_handle = entry.get('log_handle')
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
            entry['log_handle'] = None

    def is_running(self, name):
        with self._lock:
            self._prune_dead_locked()
            return name in self._running

    def active_modules(self):
        with self._lock:
            self._prune_dead_locked()
            return sorted(self._running)

    def ensure_started(self, name, *, is_ready, closing=lambda: False):
        """Start module ``name`` if needed and wait until ``is_ready()`` returns True."""
        with self._lock:
            if name not in self._specs:
                return
            self._prune_dead_locked()
            self._idle_since.pop(name, None)
            if name not in self._running:
                argv = build_launch_argv(self._specs[name])
                log_handle = None
                try:
                    self.log_directory.mkdir(parents=True, exist_ok=True)
                    log_path = self.log_directory / f'{name}.log'
                    log_handle = log_path.open('a', encoding='utf-8')
                    process = self._popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except Exception:
                    if log_handle is not None:
                        try:
                            log_handle.close()
                        except OSError:
                            pass
                    raise
                self._running[name] = {
                    'process': process,
                    'log_handle': log_handle,
                    'log_path': str(log_path),
                }
            process = self._running[name]['process']

        deadline = self._clock() + self.start_timeout_s
        while True:
            if closing():
                raise RuntimeError('runtime is shutting down')
            code = process.poll()
            if code is not None:
                self.stop_module(name)
                raise RuntimeError(f'{name}: on-demand launch exited early ({code})')
            if is_ready():
                return
            if self._clock() >= deadline:
                self.stop_module(name)
                raise RuntimeError(f'{name}: on-demand module readiness timed out')
            self._sleep(0.05)

    def mark_needed(self, needed_names):
        """Track when running modules become idle so they can be reaped later."""
        needed = frozenset(needed_names)
        now = self._clock()
        with self._lock:
            self._prune_dead_locked()
            for name in list(self._running):
                if name in needed:
                    self._idle_since.pop(name, None)
                else:
                    self._idle_since.setdefault(name, now)

    def has_expired_idle(self, *, protected=frozenset()):
        now = self._clock()
        with self._lock:
            for name, entry in self._running.items():
                if entry['process'].poll() is not None:
                    return True
                if name in protected:
                    continue
                since = self._idle_since.get(name)
                if since is not None and (now - since) >= self.idle_timeout_s:
                    return True
        return False

    def reap_idle(self, *, protected=frozenset()):
        """Stop any running module whose idle grace window has elapsed."""
        protected = frozenset(protected)
        now = self._clock()
        with self._lock:
            stopped = list(self._prune_dead_locked())
            candidates = [
                name for name, since in list(self._idle_since.items())
                if name in self._running and name not in protected
                and (now - since) >= self.idle_timeout_s
            ]
        for name in candidates:
            if self.stop_module(name):
                stopped.append(name)
        return stopped

    def _group_alive(self, pid):
        try:
            self._killpg(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def stop_module(self, name):
        """Terminate one module's entire process group cleanly."""
        with self._lock:
            entry = self._running.pop(name, None)
            self._idle_since.pop(name, None)
        if entry is None:
            return False
        process = entry['process']
        pid = process.pid
        try:
            for sig, wait_s in self._stop_signals:
                if process.poll() is not None and not self._group_alive(pid):
                    break
                try:
                    self._killpg(pid, sig)
                except ProcessLookupError:
                    break
                except PermissionError:
                    pass
                deadline = self._clock() + wait_s
                while self._clock() < deadline:
                    if process.poll() is not None and not self._group_alive(pid):
                        break
                    self._sleep(0.05)
                if process.poll() is not None and not self._group_alive(pid):
                    break
            try:
                if process.poll() is None:
                    process.wait(timeout=0.5)
            except Exception:
                pass
        finally:
            self._close_entry(entry)
        return True

    def stop_all(self):
        """Stop every running on-demand module during runtime shutdown."""
        with self._lock:
            names = list(self._running)
        for name in names:
            self.stop_module(name)
