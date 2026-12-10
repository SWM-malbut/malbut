"""Only equivalent inputs and a verified successful web job may skip a rerun."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location('proof', Path(__file__).with_name('web-ci-proof.py'))
PROOF = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROOF)


class WebProofTests(unittest.TestCase):
    def test_key_tracks_deployed_code_contracts_ci_base_and_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            previous = Path.cwd()
            os.chdir(folder)
            try:
                subprocess.run(['git', 'init', '-q'], check=True)
                key = PROOF.input_key('base', 'runner')
                for path, changes in [
                    ('malbut_bringup/test/test_web_speech_readiness_ros.py', False),
                    ('malbut_web/package-lock.json', True), ('malbut_test/malbut_web/foo', True),
                    ('homecam_agent/homecam_media_agent/src/media_agent_node.cpp', True),
                    ('malbut_agent_server/foo', True), ('malbut_interfaces/contracts/foo', True),
                    ('.github/workflows/ci.yml', True), ('new-package/foo', True),
                ]:
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    Path(path).touch()
                    subprocess.run(['git', 'add', path], check=True)
                    new = PROOF.input_key('base', 'runner')
                    self.assertEqual(new != key, changes, path)
                    key = new
                self.assertNotEqual(key, PROOF.input_key('new-base', 'runner'))
                self.assertNotEqual(key, PROOF.input_key('base', 'new-runner'))
                Path(path).unlink()
                subprocess.run(['git', 'add', '-u'], check=True)
                self.assertNotEqual(key, PROOF.input_key('base', 'runner'))
            finally:
                os.chdir(previous)

    def test_requires_same_pr_successful_job_and_exact_completed_marker(self):
        run = {'id': 10, 'pull_requests': [{'number': 4}]}
        step = {'name': 'Verified web inputs abc', 'conclusion': 'success'}
        job = {'name': 'Malbut web lint and test', 'conclusion': 'success', 'steps': [step]}

        def read(path, **params):
            if path.endswith('/jobs'):
                return {'jobs': [job]}
            self.assertEqual(params['head_sha'], 'previous')
            return {'workflow_runs': [run]}

        def lookup(pr=4, key='abc'):
            return PROOF.previous_success('owner/repo', pr, 'previous', key, read)

        self.assertTrue(lookup())
        self.assertFalse(lookup(5))
        self.assertFalse(lookup(key='new'))
        for conclusion in ('failure', 'cancelled', 'skipped', None):
            job['conclusion'] = conclusion
            self.assertFalse(lookup())
        job['conclusion'] = 'success'
        step['conclusion'] = 'skipped'
        self.assertFalse(lookup())


if __name__ == '__main__':
    unittest.main()
