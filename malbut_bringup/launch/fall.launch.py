"""fall: start only this module, without waiting for external ROS peers."""

import os
from pathlib import Path
import shlex
from uuid import uuid4

from launch.actions import ExecuteProcess, LogInfo
from malbut_bringup.fall_setup import prepare_fall_monitor, prepare_fall_upload

from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import ExecutableInPackage, FindPackageShare

from malbut_bringup.launch_support import (
    description, file_path as _file,
)

# Floor to the optical centre in the robot model (camera_z 0.0919 above base_link
# + base_link 0.028 above base_footprint); the monitor corrects places from it.
MODEL_CAMERA_HEIGHT_M = 0.119864

ARGUMENTS = [
    'fall_monitor', 'fall_config', 'fall_pose_model_path', 'fall_pose_python_executable',
    'fall_pose_execution_provider', 'fall_pose_intra_op_num_threads',
    'fall_pose_opencv_num_threads', 'fall_pose_allow_spinning',
    'fall_pose_candidate_confidence_threshold', 'fall_pose_max_detections',
    'fall_pose_min_box_size', 'fall_pose_track_max_people', 'fall_reid_enabled',
    'rgb_topic', 'odom_topic',
    'depth_topic', 'global_frame', 'fall_depth_aligned_to_rgb', 'fall_depth_camera_info_topic',
    'fall_camera_height_m', 'fall_camera_pitch_rad', 'fall_camera_roll_rad', 'fall_approach',
    'fall_full_view', 'fall_flow', 'robot_frame',
    'fall_manager_runtime_id', 'fall_bridge_runtime_id', 'fall_vlm_runtime_id',
]


def _setup(context):
    def value(name):
        return LaunchConfiguration(name).perform(context)

    fall_inputs = prepare_fall_monitor(value('fall_monitor'), value('fall_config'))
    fall_monitor = None
    fall_pose = None
    # The legacy "manager" wire slot belongs to the fall rules, which the agent
    # module starts in the Agent with these same IDs from Bringup.
    fall_ids = {key: value('fall_' + key + '_runtime_id') or str(uuid4())
                for key in ('manager', 'bridge', 'vlm')}
    if fall_inputs is not None:
        fall_config, fall_image_topic = fall_inputs
        pose_model = _file(value('fall_pose_model_path'), 'Fall pose ONNX model')
        pose_python = str(Path(value('fall_pose_python_executable')).expanduser())
        _file(pose_python, 'Fall pose Python')
        if not os.access(pose_python, os.X_OK):
            raise RuntimeError('Fall pose Python is not executable')
        pose_provider = value('fall_pose_execution_provider')
        pose_threads = int(value('fall_pose_intra_op_num_threads'))
        cv_threads = int(value('fall_pose_opencv_num_threads'))
        pose_spinning = value('fall_pose_allow_spinning')
        if (pose_provider not in ('auto', 'cpu', 'cuda', 'tensorrt')
                or not 0 <= pose_threads <= 256 or not 0 <= cv_threads <= 256
                or pose_spinning not in ('true', 'false')):
            raise RuntimeError('Invalid fall pose execution options')
        try:
            pose_candidate_threshold = float(value('fall_pose_candidate_confidence_threshold'))
            pose_max_detections = int(value('fall_pose_max_detections'))
            pose_min_box_size = float(value('fall_pose_min_box_size'))
            pose_track_max_people = int(value('fall_pose_track_max_people'))
        except ValueError:
            raise RuntimeError('Invalid fall pose crowd options') from None
        if (not 0.0 < pose_candidate_threshold <= 0.45
                or not 0 <= pose_max_detections <= 300
                or not 0.0 <= pose_min_box_size < 1.0
                or not 1 <= pose_track_max_people <= 128):
            raise RuntimeError('Invalid fall pose crowd options')
        depth_on = value('fall_depth_aligned_to_rgb') == 'true'
        try:
            camera_height = float(value('fall_camera_height_m'))
            camera_pitch = float(value('fall_camera_pitch_rad'))
            camera_roll = float(value('fall_camera_roll_rad'))
        except ValueError:
            raise RuntimeError('Invalid fall camera height, pitch or roll') from None
        if (not 0.0 < camera_height < 1.0 or not -0.5 < camera_pitch < 0.5
                or not -0.5 < camera_roll < 0.5):
            raise RuntimeError('Invalid fall camera height, pitch or roll')
        depth_info = value('fall_depth_camera_info_topic')
        approach_on = value('fall_approach') == 'true'
        # All or nothing: the detector refuses depth topics that are not aligned.
        pose_depth = {
            'depth_image_topic': value('depth_topic'), 'depth_camera_info_topic': depth_info,
            'depth_aligned_to_rgb': True, 'depth_scale_m': 0.0,
            'depth_max_stamp_delta_sec': 0.15,
            'camera_height_m': camera_height, 'camera_pitch_rad': camera_pitch,
            'camera_roll_rad': camera_roll,
        } if depth_on else {}
        fall_pose = Node(
            package='homecam_detector', executable='homecam_detector_node',
            name='malbut_fall_pose', output='screen', prefix=[shlex.quote(pose_python)],
            parameters=[{
                'use_sim_time': False,
                'fall_runtime_id': fall_ids['vlm'],
                'image_topic': value('rgb_topic'), 'odom_topic': value('odom_topic'),
                'pose_model_path': pose_model, 'pose_keep_aspect': True,
                'pose_execution_provider': pose_provider,
                'pose_intra_op_num_threads': pose_threads,
                'pose_allow_spinning': pose_spinning == 'true',
                'pose_opencv_num_threads': cv_threads,
                'pose_inference_fps': 5.0,
                'pose_candidate_confidence_threshold': pose_candidate_threshold,
                'pose_max_detections': pose_max_detections,
                'pose_min_box_size': pose_min_box_size,
                'pose_track_max_people': pose_track_max_people,
                **pose_depth,
            }],
        )
        fall_monitor = Node(
            package='malbut_agent_server', executable='malbut-fall-monitor',
            output='screen', arguments=['--config', fall_config, '--execute'],
            parameters=[{'use_sim_time': False, 'manager_runtime_id': fall_ids['manager'],
                         'runtime_id': fall_ids['vlm'],
                         # Map places (AMCL + depth) only with aligned depth; else the
                         # scene cases compare image positions.
                         'depth_topic': value('depth_topic') if depth_on else '',
                         'camera_info_topic': depth_info if depth_on else '',
                         'global_frame': value('global_frame'),
                         # The TF model keeps the camera level at MODEL_CAMERA_HEIGHT_M.
                         'mount_pitch_correction_rad': camera_pitch,
                         'mount_roll_correction_rad': camera_roll,
                         'mount_height_correction_m': camera_height - MODEL_CAMERA_HEIGHT_M,
                         'approach_enabled': approach_on,
                         # Look at the whole body before asking; needs the approach.
                         'full_view_enabled': approach_on and value('fall_full_view') == 'true',
                         # The one fall check: the same switch goes to the fall rules.
                         'flow_enabled': value('fall_flow') == 'true',
                         'reid_enabled': value('fall_reid_enabled') == 'true'}],
            remappings=[(fall_image_topic, value('rgb_topic'))],
        )

    if fall_inputs is None:
        return [LogInfo(msg='Fall module disabled: no configured fall runtime.')]
    actions = [fall_monitor, fall_pose, Node(
        package='malbut_bringup', executable='demo_overlay', output='screen',
        additional_env={
            'RMW_IMPLEMENTATION': 'rmw_fastrtps_cpp',
            'FASTRTPS_DEFAULT_PROFILES_FILE': PathJoinSubstitution([
                FindPackageShare('malbut_bringup'), 'config', 'fastdds_camera.xml']),
        },
        parameters=[{'image_topic': value('rgb_topic')}])]
    if not getattr(context.locals, 'malbut_modular_bringup', False):
        # Run alone, this module brings the fall rules as the coordinator did;
        # under Bringup the agent module runs them beside the dialogue.
        actions.append(Node(
            package='malbut_agent_server', executable='agent_communication',
            output='screen', arguments=[
                '--no-speech', '--fall-rules', '--fall-runtime-id', fall_ids['manager'],
                '--fall-bridge-runtime-id', fall_ids['bridge'],
                '--fall-vlm-runtime-id', fall_ids['vlm'],
                *(['--fall-flow'] if value('fall_flow') == 'true' else []),
                *(['--no-fall-approach']
                  if value('fall_flow') == 'true' and not approach_on else [])]))
    if approach_on:
        actions.append(Node(
            package='malbut_fall_approach', executable='fall_approach', name='fall_approach',
            output='screen', parameters=[{
                'use_sim_time': False, 'global_frame': value('global_frame'),
                'robot_frame': value('robot_frame')}]))
    try:
        upload_args = prepare_fall_upload(fall_config, context.environment)
    except RuntimeError as error:
        actions.append(LogInfo(msg=str(error)))
    else:
        if upload_args is None:
            actions.append(LogInfo(msg=(
                'Fall upload NOT started: configure HOMECAM_BACKEND_URL and '
                'HOMECAM_DEVICE_TOKEN_FILE (or fall key_sync). '
                'Incidents stay in the local journal until upload is configured.')))
        else:
            # This CLI is not a ROS node: do not append --ros-args/parameters.
            # Launch owns its shutdown; a worker failure never stops detection.
            actions.append(ExecuteProcess(
                cmd=[ExecutableInPackage(package='malbut_agent_server',
                                         executable='malbut-fall-upload'), *upload_args],
                name='malbut-fall-upload', output='screen',
                respawn=True, respawn_delay=5.0,
            ))
    return actions


def generate_launch_description():
    return description('fall', _setup, ARGUMENTS)
