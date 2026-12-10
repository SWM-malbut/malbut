"""Compose independent robot modules; no feature waits for another feature."""

import json
from pathlib import Path
from uuid import uuid4

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, LogInfo, OpaqueFunction, SetEnvironmentVariable
from malbut_resource_monitor.launch_support import record_first
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

from malbut_bringup.launch_support import defaults, declarations, include, package_file
from malbut_bringup.on_demand_modules import MODULE_ARGUMENTS, ON_DEMAND_MODULES
from malbut_bringup.speech_audio import shared_xfm_source, stt_input_pulse_source


def _setup(context):
    def value(name):
        return LaunchConfiguration(name).perform(context)

    context.extend_globals({'malbut_modular_bringup': True, 'malbut_modules': {}})
    options = {name: value(name) for name in defaults()}
    enabled = ['robot']
    for name, option in (('tracking', 'perception'), ('patrol', 'patrol'),
                         ('autoslam', 'autoslam'), ('manual', 'manual'),
                         ('relocalization', 'relocalization')):
        if value(option) == 'true':
            enabled.append(name)
    deferred = {}
    if value('on_demand_modules') == 'true':
        for name in ON_DEMAND_MODULES:
            # Tracking warms YOLO at startup and pauses RGB only.
            if name != 'tracking' and name in enabled:
                enabled.remove(name)
                deferred[name] = {
                    'launch_file': package_file('malbut_bringup', f'launch/{name}.launch.py'),
                    'arguments': {
                        key: options[key]
                        for key in MODULE_ARGUMENTS[name]
                        if key in options
                    },
                }
    media = value('homecam') == 'true' or (
        value('homecam') == 'auto' and bool(context.environment.get('HOMECAM_BACKEND_URL', '')))
    if media:
        enabled.append('homecam')
    if value('fall_monitor') != 'false' and (
            value('fall_monitor') == 'true' or Path(value('fall_config')).expanduser().is_file()):
        enabled.append('fall')
        for peer in ('manager', 'bridge', 'vlm'):
            key = 'fall_' + peer + '_runtime_id'
            options[key] = options[key] or str(uuid4())
    if value('speech') == 'true':
        enabled.append('speech')
    observed = list(enabled)
    # Shared microphone setup is local wiring, not a ROS readiness prerequisite.
    # A failure affects only the two microphone consumers, never navigation.
    actions = [SetEnvironmentVariable('need_compile', 'False')]
    if not context.environment.get('OPENBLAS_NUM_THREADS'):
        actions.append(SetEnvironmentVariable('OPENBLAS_NUM_THREADS', '1'))
    audio_env = {}
    stt_config = Path.home() / '.config/malbut/stt.yaml'
    stt_custom_pulse = bool(
        'speech' in enabled and stt_config.is_file() and stt_input_pulse_source(stt_config))
    if media and 'speech' in enabled and value('speech_input_device') == '0':
        try:
            source = shared_xfm_source(dict(context.environment))
            audio_env = {'MALBUT_SHARED_MICROPHONE': source, 'PULSE_SOURCE': source}
        except RuntimeError as error:
            affected = ('homecam',) if stt_custom_pulse else ('homecam', 'speech')
            for name in affected:
                enabled.remove(name)
                context.locals.malbut_modules[name] = str(error)
            actions.append(LogInfo(msg=str(error)))
    # The Agent holds the fall rules and the dialogue. Included after fall and
    # speech so it can see which of them started (agent.launch.py "auto").
    if 'fall' in enabled or 'speech' in enabled:
        enabled.append('agent')
    for name in enabled:
        settings = dict(options)
        if name == 'robot':
            settings['on_demand_specs'] = json.dumps(deferred) if deferred else ''
        if name == 'robot' and value('patrol') != 'true':
            settings['scheduled_patrol_enabled'] = 'false'
        if name == 'robot' and value('relocalization') != 'true':
            settings['restore_pose'] = 'false'
        if name == 'speech':
            settings = {
                'python_executable': value('speech_python_executable'),
                'stt_model_path': value('stt_model_path'),
                'stt_library_path': value('stt_library_path'),
                'input_device': value('speech_input_device'),
                'output_device': value('speech_output_device'),
                'cpp_threads': value('stt_cpp_threads'),
                'input_has_aec': value('speech_input_has_aec'),
                'agent_provider': value('speech_agent_provider'),
                'agent_user_id': value('speech_agent_user_id'),
                'agent_conversation_db': value('speech_agent_conversation_db'),
                'manager_commands': value('speech_manager_commands'),
                'prerecorded_audio': value('speech_prerecorded_audio'),
                'audio_directory': value('speech_audio_directory'),
                'preflight_timeout_s': value('speech_preflight_timeout_s'),
                'peer_timeout_s': value('speech_peer_timeout_s'),
                'preflight_only': 'false',
            }
        actions.append(include(
            package_file('malbut_bringup', f'launch/{name}.launch.py'), settings,
            environment=audio_env if (
                name == 'homecam' or (name == 'speech' and not stt_custom_pulse)
            ) else None))
    nodes = {
        'robot': ['system_manager', 'runtime_control', 'controller_server', 'planner_server',
                  'bt_navigator',
                  'behavior_server', 'teleop_behavior_server', 'velocity_smoother',
                  'collision_monitor', 'smoother_server', 'waypoint_follower'],
        'tracking': ['yolo/yolo_node', 'person_reidentifier', 'person_localizer',
                     'person_follower', 'lidar_foreground_preprocessor'],
        'patrol': ['patrol_manager'], 'autoslam': ['autoslam', 'autoslam_map_saver'],
        'manual': ['manual_control'], 'relocalization': ['relocalization'],
        'homecam': ['homecam_media_agent'],
        'fall': ['malbut_fall_rules', 'malbut_fall_pose', 'malbut_cloud_fall_monitor'],
        'speech': ['malbut_stt', 'malbut_agent_communication', 'malbut_tts'],
    }
    endpoints = {
        'robot': ['/malbut/mission/execute', '/navigate_to_pose', '/compute_path_to_pose',
                  '/follow_path', '/spin', '/wait', '/backup', '/assisted_teleop'],
        'tracking': ['/follow_person'], 'patrol': ['/patrol'], 'autoslam': ['/autoslam'],
        'relocalization': ['/relocalize'],
    }
    # Costmaps and perception outputs intentionally sleep until a mission.
    # Startup checks connections, not data that would require waking them.
    topic_options = ['scan_topic', 'odom_topic', 'static_map_topic']
    if 'tracking' in observed:
        topic_options += ['rgb_topic', 'depth_topic', 'camera_info_topic']
    elif 'homecam' in observed or 'fall' in observed:
        topic_options.append('rgb_topic')
    # A read-only sibling, not a gate or an owner of any module's process.
    actions.append(Node(
        package='malbut_bringup', executable='wait_for_robot', name='bringup_connections',
        output='screen', parameters=[{
            'use_sim_time': value('use_sim_time') == 'true',
            'observe_only': True, 'speech': 'speech' in observed,
            'runtime_state_topic': '/malbut/runtime/state',
            'startup_nodes': ','.join(node for name in observed for node in nodes[name]),
            'required_actions': ','.join(action for name in observed
                                         for action in endpoints.get(name, [])),
            'required_topics': ','.join(dict.fromkeys(value(name) for name in topic_options)),
        }]))
    if value('web_panel') == 'true':
        actions.append(Node(
            package='malbut_bringup', executable='robot_web_panel',
            name='robot_web_panel', output='screen', parameters=[{
                'use_sim_time': False, 'manage_bringup': False,
                'map_directory': value('map_directory'),
                'map_topic': value('patrol_costmap_topic'),
                'robot_frame': value('robot_frame'), 'rgb_topic': value('rgb_topic'),
            }]))
    startup = actions
    if value('resource_monitor') == 'true':
        return record_first(
            startup, value('resource_log_root'), value('resource_topic_mode'),
            interval=value('resource_interval_s'))
    return startup


def generate_launch_description():
    return LaunchDescription([
        *declarations(defaults()),
        DeclareLaunchArgument('resource_monitor', default_value='true', choices=['true', 'false']),
        DeclareLaunchArgument('resource_topic_mode', default_value='light',
                              choices=['light', 'full']),
        DeclareLaunchArgument('resource_interval_s', default_value='5.0'),
        DeclareLaunchArgument('resource_log_root',
                              default_value=str(Path.home() / '.ros/malbut/resource_logs')),
        OpaqueFunction(function=_setup),
    ])
