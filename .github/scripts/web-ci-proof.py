"""Look up an actual successful web job on the preceding head of the same PR."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


# Exclude only reviewed independent ROS packages. Everything else, including new
# top-level paths, CI, web deployment copies and cross-language fixtures, counts.
INDEPENDENT = ('malbut_bringup', 'malbut_tracking', 'malbut_yolo', 'malbut_reid',
               'malbut_system_manager')


def input_key(base, runner):
    excludes = [f':(exclude,top){prefix}{pkg}/**'
                for pkg in INDEPENDENT for prefix in ('', 'malbut_test/')]
    index = subprocess.check_output(['git', 'ls-files', '--stage', '-z', '--', '.', *excludes])
    return hashlib.sha256(base.encode() + b'\0' + runner.encode() + b'\0' + index).hexdigest()


def api(path, **params):
    args = ['gh', 'api', '--method', 'GET', path]
    for name, value in params.items():
        args.extend(['-f', f'{name}={value}'])
    return json.loads(subprocess.check_output(args, timeout=15))


def previous_success(repo, number, before, key, read=api):
    if not before:
        return False
    runs = read(f'repos/{repo}/actions/workflows/ci.yml/runs',
                event='pull_request', head_sha=before, per_page='5')
    for run in runs['workflow_runs']:
        if not any(pr['number'] == number for pr in run['pull_requests']):
            continue
        jobs = read(f'repos/{repo}/actions/runs/{run["id"]}/jobs')['jobs']
        return any(job['name'] == 'Malbut web lint and test' and job['conclusion'] == 'success'
                   and any(s['name'] == f'Verified web inputs {key}' and s['conclusion'] == 'success'
                           for s in job['steps']) for job in jobs)
    return False


def main():
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    pr = event['pull_request']
    repo = os.environ['GITHUB_REPOSITORY']
    runner = os.environ.get('ImageVersion', '')
    key = input_key(pr['base']['sha'], runner)
    hit = False
    if (runner and event['action'] == 'synchronize' and os.environ['GITHUB_RUN_ATTEMPT'] == '1'
            and pr['head']['repo']['full_name'] == repo):
        try:
            hit = previous_success(repo, pr['number'], event.get('before'), key)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            print('No verifiable previous result; running web checks.', file=sys.stderr)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'key={key}\nreused={str(hit).lower()}', file=output)


if __name__ == '__main__':
    main()
