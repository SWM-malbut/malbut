"""Check the robot-side demo output with real ROS messages and a delayed detector."""

import json
import time

import numpy as np
import rclpy
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image
from std_msgs.msg import String

from malbut_bringup.demo_overlay import make_overlay


def test_viewer_only_then_fall_enabled(monkeypatch):
    # Never discover a real robot or an existing demo session.
    import os
    monkeypatch.setenv('ROS_LOCALHOST_ONLY', '1')
    monkeypatch.setenv('ROS_DOMAIN_ID', str(120 + os.getpid() % 80))
    rclpy.init()
    overlay = make_overlay()
    peer = Node('demo_overlay_test_peer')
    executor = SingleThreadedExecutor()
    executor.add_node(peer)
    executor.add_node(overlay)
    images, statuses = {}, []

    def spin_until(condition, timeout=3):
        until = time.monotonic() + timeout
        while not condition() and time.monotonic() < until:
            executor.spin_once(timeout_sec=0.01)
        assert condition()

    def wait(delay):
        until = time.monotonic() + delay
        spin_until(lambda: time.monotonic() >= until)

    def receive(image):
        images[image.header.stamp.sec] = np.frombuffer(image.data, dtype=np.uint8).reshape(
            image.height, image.width, 3).copy()

    def pose(stamp):
        return String(data=json.dumps({
            'frameId': 'optical', 'captureStamp': {'sec': stamp, 'nanosec': 0}, 'status': 'ok',
            'persons': [{'observed': True, 'trackId': 'p', 'pose': {
                'box': {'left': .3, 'top': .3, 'right': .8, 'bottom': .9},
                'keypoints': [{'name': name, 'x': .5, 'y': y, 'confidence': .9}
                              for name, y in [('left_hip', .4), ('left_knee', .8)]]}}]}))

    def camera(stamp):
        image = Image(height=80, width=100, step=300, encoding='rgb8', data=bytes(80 * 300))
        image.header.frame_id = 'optical'
        image.header.stamp.sec = stamp
        rgb.publish(image)

    try:
        peer.create_subscription(Image, '/malbut/demo/image', receive, qos_profile_sensor_data)
        peer.create_subscription(String, '/malbut/demo/pose_status',
                                 lambda m: statuses.append(json.loads(m.data)), 1)
        lease = peer.create_publisher(String, '/malbut/demo/lease', 1)
        view = peer.create_publisher(String, '/malbut/demo/person_poses', qos_profile_sensor_data)
        active = peer.create_publisher(String, '/homecam/person_poses', qos_profile_sensor_data)
        fall = peer.create_publisher(String, '/homecam/fall_candidates', 1)
        rgb = peer.create_publisher(Image, '/camera/color/image_raw', qos_profile_sensor_data)
        spin_until(lambda: lease.get_subscription_count() == 1)
        lease.publish(String(data=json.dumps(['demo', time.monotonic() + 20])))
        spin_until(lambda: view.get_subscription_count() and active.get_subscription_count()
                   and fall.get_subscription_count())
        view.publish(pose(9))
        spin_until(lambda: rgb.get_subscription_count() == 1)
        camera(10)
        spin_until(lambda: len(overlay.frames) == 1)
        wait(.65)
        view.publish(pose(10))
        spin_until(lambda: 10 in images)
        # Pixel is on the hip-knee bone, far from the count and the bounding box.
        assert tuple(images[10][48, 50]) == (247, 249, 250)
        assert statuses == []

        camera(11)
        active.publish(pose(11))
        fall.publish(String(data=json.dumps({
            'status': 'ok', 'captureTimeSec': 11.0, 'frameId': 'optical',
            'tracks': [{'targetTrackId': 'p', 'status': 'verification_candidate'}]})))
        spin_until(lambda: 11 in images and [1, True] in statuses)
        assert tuple(images[11][48, 50]) == (248, 77, 68)
        camera(12)
        view.publish(pose(12))
        spin_until(lambda: 12 in images)
        assert tuple(images[12][48, 50]) == (247, 249, 250)
        assert [1, False] not in statuses

        # Stopped inference does not leave an old skeleton on a new exposure.
        camera(13)
        spin_until(lambda: 13 in images)
        assert not images[13].any()
        lease.publish(String(data='["",0]'))
        spin_until(lambda: rgb.get_subscription_count() == 0 and not overlay.inputs)
    finally:
        executor.shutdown()
        overlay.destroy_node()
        peer.destroy_node()
        rclpy.shutdown()
