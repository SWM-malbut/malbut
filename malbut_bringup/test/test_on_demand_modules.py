"""Verify on-demand module supervision and cv2-free runtime paths without ROS."""

import json
import signal
import subprocess
import sys
from unittest.mock import Mock

import pytest

from malbut_bringup.on_demand_modules import (
    build_launch_argv,
    MODULE_ARGUMENTS,
    ON_DEMAND_MODULES,
    OnDemandModuleManager,
    parse_specs,
)


def _spec(name='tracking', **arguments):
    return {
        name: {
            'launch_file': f'/opt/malbut/launch/{name}.launch.py',
            'arguments': {'use_sim_time': 'false', **arguments},
        }
    }


def _fake_runtime(tmp_path, specs, *, idle_timeout_s=90.0, start_timeout_s=5.0):
    now = [100.0]
    processes = []
    signals_sent = []

    def popen(argv, **kwargs):
        pid = 50000 + len(processes)
        proc = Mock(pid=pid)
        proc.argv = list(argv)
        proc.kwargs = dict(kwargs)
        proc._alive = True
        proc._ignore_sigint = False
        proc.poll.side_effect = lambda: None if proc._alive else 0
        proc.wait.side_effect = lambda timeout=None: 0
        processes.append(proc)
        return proc

    def killpg(pid, sig):
        signals_sent.append((pid, sig))
        proc = next((p for p in processes if p.pid == pid), None)
        if proc is None or not proc._alive:
            raise ProcessLookupError()
        if sig == 0:
            return
        if sig == signal.SIGINT and proc._ignore_sigint:
            return
        proc._alive = False

    def sleep(dt):
        now[0] += dt

    manager = OnDemandModuleManager(
        specs,
        idle_timeout_s=idle_timeout_s,
        start_timeout_s=start_timeout_s,
        log_directory=tmp_path / 'logs',
        popen=popen,
        killpg=killpg,
        clock=lambda: now[0],
        sleep=sleep,
        stop_signals=((signal.SIGINT, 0.2), (signal.SIGTERM, 0.2), (signal.SIGKILL, 0.1)),
    )
    return manager, now, processes, signals_sent


def test_parse_specs_validates_modules_paths_and_arguments():
    assert parse_specs('') == {}
    assert parse_specs(None) == {}
    raw = json.dumps(_spec('patrol', scan_topic='/scan_raw', following_config=''))
    parsed = parse_specs(raw)
    assert set(parsed) == {'patrol'}
    assert build_launch_argv(parsed['patrol']) == [
        'ros2', 'launch', '/opt/malbut/launch/patrol.launch.py',
        'use_sim_time:=false', 'scan_topic:=/scan_raw',
    ]
    for bad in (
        '{not json',
        json.dumps(['tracking']),
        json.dumps({'unknown': {'launch_file': '/a.launch.py'}}),
        json.dumps({'tracking': {'launch_file': '/a.py'}}),
        json.dumps({'tracking': {'launch_file': '/a.launch.py', 'arguments': {'bad-key': '1'}}}),
        json.dumps({'tracking': {'launch_file': '/a.launch.py', 'arguments': {'k': 123}}}),
    ):
        with pytest.raises(ValueError):
            parse_specs(bad)
    assert set(MODULE_ARGUMENTS) == set(ON_DEMAND_MODULES)


def test_ensure_started_spawns_once_waits_for_readiness_and_reuses_warm_process(tmp_path):
    manager, now, processes, _ = _fake_runtime(tmp_path, _spec('tracking'))
    polls = [0]

    def ready():
        polls[0] += 1
        return polls[0] >= 3

    manager.ensure_started('tracking', is_ready=ready)
    assert len(processes) == 1
    assert processes[0].kwargs['start_new_session'] is True
    assert manager.is_running('tracking') is True
    assert manager.active_modules() == ['tracking']

    # Second demand while warm does not spawn a duplicate process.
    manager.ensure_started('tracking', is_ready=lambda: True)
    assert len(processes) == 1


def test_early_exit_and_readiness_timeout_clean_up_process_group(tmp_path):
    manager, now, processes, signals_sent = _fake_runtime(
        tmp_path, _spec('autoslam'), start_timeout_s=0.3,
    )
    with pytest.raises(RuntimeError, match='timed out'):
        manager.ensure_started('autoslam', is_ready=lambda: False)
    assert manager.is_running('autoslam') is False
    assert any(sig == signal.SIGINT for _, sig in signals_sent)

    # Early exit before readiness raises immediately.
    def ready_after_crash():
        processes[-1]._alive = False
        processes[-1].poll.side_effect = lambda: 2
        return False

    with pytest.raises(RuntimeError, match='exited early'):
        manager.ensure_started('autoslam', is_ready=ready_after_crash)
    assert manager.is_running('autoslam') is False


def test_idle_reaping_respects_grace_window_protection_and_re_demand(tmp_path):
    manager, now, processes, signals_sent = _fake_runtime(
        tmp_path, {**_spec('tracking'), **_spec('patrol')}, idle_timeout_s=30.0,
    )
    manager.ensure_started('tracking', is_ready=lambda: True)
    manager.ensure_started('patrol', is_ready=lambda: True)
    manager.mark_needed({'patrol'})  # tracking becomes idle at t=100

    now[0] += 20.0
    assert manager.reap_idle() == []
    assert manager.active_modules() == ['patrol', 'tracking']

    # Re-demanding tracking cancels its idle countdown.
    manager.mark_needed({'patrol', 'tracking'})
    now[0] += 20.0
    assert manager.reap_idle() == []

    # Mark both idle; protect patrol so only tracking gets reaped after 30s.
    manager.mark_needed(set())
    now[0] += 35.0
    assert manager.reap_idle(protected={'patrol'}) == ['tracking']
    assert manager.active_modules() == ['patrol']

    # Unprotect patrol; simulate SIGINT ignored so SIGTERM escalates.
    processes[1]._ignore_sigint = True
    assert manager.reap_idle() == ['patrol']
    assert manager.active_modules() == []
    patrol_sigs = [sig for pid, sig in signals_sent if pid == processes[1].pid and sig]
    assert patrol_sigs == [signal.SIGINT, signal.SIGTERM]


def test_stop_all_terminates_every_active_module(tmp_path):
    manager, _, processes, _ = _fake_runtime(
        tmp_path, {**_spec('tracking'), **_spec('autoslam')},
    )
    manager.ensure_started('tracking', is_ready=lambda: True)
    manager.ensure_started('autoslam', is_ready=lambda: True)
    manager.stop_all()
    assert manager.active_modules() == []
    assert all(not p._alive for p in processes)


def test_runtime_map_zone_and_web_paths_do_not_import_cv2(tmp_path):
    """Always-on map, zone, and web preview helpers must stay free of CUDA OpenCV."""
    script = f"""
import sys
from array import array
from pathlib import Path
from types import SimpleNamespace

from malbut_bringup.zones import build_mask, write_mask, empty_mask, zone_feature
from malbut_bringup.web_runtime import SavedMapCatalog
from malbut_bringup.web_map import MapCache, aligned_preview
from malbut_bringup.user_map import load_slam_map
from malbut_autoslam.map_view import read_map_view

d = Path({str(tmp_path)!r})
(d / 'home.pgm').write_bytes(b'P5\\n40 40\\n255\\n' + bytes([254] * 1600))
yaml_path = d / 'home.yaml'
yaml_path.write_text(
    'image: home.pgm\\nresolution: 0.05\\norigin: [-1.0, -1.0, 0.0]\\n'
    'negate: 0\\noccupied_thresh: 0.65\\nfree_thresh: 0.196\\n'
)
assert SavedMapCatalog(d).list_maps()
load_slam_map(yaml_path)
read_map_view(yaml_path)
z = zone_feature('restricted', [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]])
mask, geom = build_mask(yaml_path, [z])
write_mask(d / 'mask.yaml', mask, geom)
empty_mask(d / 'empty.yaml')
msg = SimpleNamespace(
    header=SimpleNamespace(frame_id='map'),
    info=SimpleNamespace(
        width=4, height=2, resolution=0.5,
        origin=SimpleNamespace(
            position=SimpleNamespace(x=0.0, y=0.0, z=0.0),
            orientation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
        ),
    ),
    data=array('b', [-1, 0, 19, 20, 64, 65, 99, 100]),
)
cache = MapCache(palette='map')
cache.update(msg)
meta, png = cache.png()
aligned_preview(meta, png, {{
    'rotation_rad': 0.2,
    'source': {{'width': 4, 'height': 2, 'resolution': 0.5, 'origin': [0.0, 0.0, 0.0]}},
}})
assert 'cv2' not in sys.modules, 'cv2 unexpectedly imported!'
"""
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
