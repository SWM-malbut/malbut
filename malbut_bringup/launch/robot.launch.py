"""robot: start only this module, without waiting for external ROS peers."""

from malbut_bringup.nav2_stack import nav2_actions
from malbut_bringup.map_selection import remembered_map
from malbut_bringup.runtime_control import (
    CHECK_ADMISSION_SERVICE, PREPARE_PREFIX, PROFILES, SAVED_MAP_CAPABILITIES,
)

from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue

from malbut_bringup.launch_support import (
    description, file_path as _file, include as _include, package_file as _package_file,
)

ARGUMENTS = [
    'start_hardware', 'hardware_launch_file', 'nav2_params_file', 'slam_params_file', 'map',
    'scan_topic', 'odom_topic', 'restore_pose', 'use_sim_time', 'map_selection_file',
    'scheduled_patrol_enabled',
    'on_demand_specs', 'on_demand_idle_timeout_s', 'on_demand_start_timeout_s',
]


def _setup(context):
    def value(name):
        return LaunchConfiguration(name).perform(context)

    hardware_path = None
    if value('start_hardware') == 'true':
        hardware_path = (_file(value('hardware_launch_file'), 'hardware launch')
                         if value('hardware_launch_file') else _package_file(
                             'malbut_bringup', 'launch/hardware.launch.py'))
    params = (_file(value('nav2_params_file'), 'Nav2 parameters')
              if value('nav2_params_file') else _package_file(
                  'malbut_bringup', 'config/nav2_params.yaml'))
    # Use the same map_server/AMCL path even before a saved map is selected.
    # The default map contains only unknown cells; explicit maps still win.
    default_map = _package_file('malbut_bringup', 'config/default_map.yaml')
    initial_map = (_file(value('map'), 'saved map YAML') if value('map') else
                   remembered_map(value('map_selection_file')) or default_map)

    hardware_actions = []
    if hardware_path:
        hardware_actions.append(_include(hardware_path, {
            # This vendor version uses '/' (not '') for unprefixed TF/topics.
            'sim': 'false', 'robot_name': '/', 'master_name': '/',
            # Aurora's upstream launch accepts this inherited argument. Person
            # tracking uses the RGB/depth images; nothing needs a point cloud.
            'point_cloud_enable': 'false',
            # The joystick feeds manual_drive instead of the driver, so its
            # commands can no longer mix with autonomous /cmd_vel output.
            'use_joy': 'false',
        }, environment={
            'need_compile': 'False',
            # Scope DDS changes to the vendor group that launches Aurora.
            # Receivers and other Bringup stages retain their own settings.
            'RMW_IMPLEMENTATION': 'rmw_fastrtps_cpp',
            'FASTRTPS_DEFAULT_PROFILES_FILE': _package_file(
                'malbut_bringup', 'config/fastdds_camera.xml'),
        }))

    actions = [*hardware_actions, *nav2_actions(
        params, scan_topic=value('scan_topic'), odom_topic=value('odom_topic'),
        use_sim_time=value('use_sim_time') == 'true')]
    actions.append(Node(
        package='malbut_system_manager', executable='system_manager',
        name='system_manager', output='screen', parameters=[{
            'use_sim_time': value('use_sim_time') == 'true',
            'scheduled_patrol_enabled': (value('scheduled_patrol_enabled') == 'true'
                                         and value('use_sim_time') != 'true'),
            # Manager owns admission/safety; optional modules do not gate it.
            'ready_topic': '',
            'admission_check_service': CHECK_ADMISSION_SERVICE,
            'admission_guarded_capabilities': sorted(SAVED_MAP_CAPABILITIES),
            'disabled_capabilities': (['recovery']
                                      if getattr(context.locals, 'malbut_modular_bringup', False)
                                      else ['']),
            'prepare_service_prefix': PREPARE_PREFIX,
            'prepared_capabilities': list(PROFILES),
        }],
    ))
    actions.append(Node(
        package='malbut_bringup', executable='runtime_control', output='screen',
        parameters=[{'use_sim_time': value('use_sim_time') == 'true',
                     'initial_map': initial_map, 'default_map': default_map,
                     'map_selection_file': value('map_selection_file'),
                     'relocalize_action': ('/relocalize'
                                           if value('restore_pose') == 'true' else ''),
                     'on_demand_specs': ParameterValue(value('on_demand_specs'), value_type=str),
                     'on_demand_idle_timeout_s': float(value('on_demand_idle_timeout_s')),
                     'on_demand_start_timeout_s': float(value('on_demand_start_timeout_s'))}],
    ))
    return actions


def generate_launch_description():
    return description('robot', _setup, ARGUMENTS)
