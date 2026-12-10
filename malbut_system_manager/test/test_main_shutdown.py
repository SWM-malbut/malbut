"""Manager shutdown ordering at the process entry point."""

from unittest.mock import Mock

import pytest

from malbut_system_manager import system_manager_node


@pytest.mark.parametrize('callbacks_stopped', [True, False])
def test_repeated_signals_still_join_workers_before_destroy(monkeypatch, callbacks_stopped):
    """Do not let launch interrupt cancellation or tear down live workers."""
    events = []
    handlers = {}
    node = Mock(downstream_execution_count=0, unresolved_context_count=0,
                public_context_count=0, shutdown_timeout_s=3.0)
    executor = Mock()

    def register(signum, handler):
        handlers[signum] = handler

    def request_stop(**_):
        handlers[system_manager_node.signal.SIGINT](None, None)

    def begin_shutdown():
        handlers[system_manager_node.signal.SIGTERM](None, None)
        events.append('cancel downstream')

    node.begin_shutdown.side_effect = begin_shutdown
    node.destroy_node.side_effect = lambda: events.append('destroy ROS node')
    executor.spin_once.side_effect = request_stop
    executor._executor.shutdown.side_effect = lambda **_: events.append('join workers')
    executor.shutdown.return_value = callbacks_stopped
    monkeypatch.setattr(system_manager_node, 'SystemManagerNode', lambda: node)
    monkeypatch.setattr(system_manager_node, 'MultiThreadedExecutor', lambda **_: executor)
    monkeypatch.setattr(system_manager_node.signal, 'signal', register)
    monkeypatch.setattr(system_manager_node.rclpy, 'init', Mock())
    monkeypatch.setattr(system_manager_node.rclpy, 'ok', lambda: True)
    monkeypatch.setattr(system_manager_node.rclpy, 'shutdown', Mock())

    system_manager_node.main()

    assert events == ['cancel downstream', 'join workers', 'destroy ROS node']
    executor.shutdown.assert_called_once_with(timeout_sec=3.0)
    executor._executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
