#!/usr/bin/env bash
# Actions custom shell: run the original build/test steps unprivileged in the
# same environment. Only the checkout and a disposable home survive each step.
set -euo pipefail
ci_home="$RUNNER_TEMP/malbut-ros-home"
mkdir -p "$ci_home"
exec docker run --rm -i --init --shm-size=512m \
  --user "$(id -u):$(id -g)" -e HOME=/home/ci \
  -v "$ci_home:/home/ci" -v "$GITHUB_WORKSPACE:$GITHUB_WORKSPACE" -w "$GITHUB_WORKSPACE" \
  -e GITHUB_WORKSPACE -e ROS_PACKAGES -e ROS_PATHS -e ROS_TEST_PACKAGES -e ROS_ASSETS \
  malbut-ros-ci:local bash -eo pipefail -s < "$1"
