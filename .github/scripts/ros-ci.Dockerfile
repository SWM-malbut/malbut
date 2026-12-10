FROM ros:humble-ros-base-jammy

# Only the selected package.xml files are build inputs, never application code.
COPY manifests/ /tmp/ros-manifests/
ARG DEPENDENCY_WEEK
ARG ROS_FULL=false
RUN set -eu; echo "Dependency refresh: ${DEPENDENCY_WEEK}"; \
    printf '%s\n' 'Acquire::Retries "3";' 'Acquire::http::Timeout "30";' \
        'Acquire::https::Timeout "30";' > /etc/apt/apt.conf.d/99-malbut-ci; \
    apt-get update; \
    if [ "$ROS_FULL" = true ]; then apt-get install -y ros-humble-xacro; fi; \
    rosdep update --rosdistro humble; \
    rosdep install --from-paths /tmp/ros-manifests --ignore-src --rosdistro humble \
        --skip-keys "ament_python python3-torchvision-pip python3-ultralytics-pip" \
        --dependency-types build --dependency-types buildtool \
        --dependency-types build_export --dependency-types exec \
        --dependency-types test -r -y; \
    python3 -c 'import colcon_ros.task.ament_python.build'; \
    apt-get clean; rm -rf /var/lib/apt/lists/*

# Several tests and Python libraries look up the effective UID via getpwuid.
ARG RUNNER_UID
RUN getent passwd "$RUNNER_UID" >/dev/null || useradd -M -u "$RUNNER_UID" -d /home/ci ci
