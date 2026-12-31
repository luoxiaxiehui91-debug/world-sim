"""Owned local Git/blank bare remote tests. No Internet, real tokens or production refs."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import push_guard as guard

HERE = Path(__file__).resolve().parent
OUTPUT_ROOT = None
LEGACY_HOOK = None
PRIVATE_HOST = '.'.join(('192', '168', '42', '7'))
SECRET = 'sk-' + 'Q' * 28  # Synthetic and generated, never a real credential.


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='guard-', dir=OUTPUT_ROOT)
        self.root = Path(self.temp.name)
        self.client, self.server = self.root/'client', self.root/'server.git'
        empty = self.root/'empty-global'
        empty.write_text('')
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=str(empty), GIT_CONFIG_NOSYSTEM='1',
                        GIT_TERMINAL_PROMPT='0', WORLDSIM_LOCAL_FEATURE_SCAN='1', WORLDSIM_EMAIL_ALLOWLIST='')
        self.g('init', '--bare', '-q', str(self.server), cwd=self.root)
        self.g('init', '-q', '-b', 'main', str(self.client), cwd=self.root)
        self.g('config', 'user.name', 'guard fixture')
        self.g('config', 'user.email', 'noreply@github.com')  # Existing receiving history, not a new identity.
        self.write('legacy.txt', 'already held deployment ' + PRIVATE_HOST)
        self.base = self.commit('fixture baseline')
        self.g('remote', 'add', 'origin', str(self.server))
        self.g('push', '-q', 'origin', 'main')
        self.g('switch', '-q', '-c', 'feature')
        self.g('config', 'user.email', 'fixture@local')

    def tearDown(self):
        self.temp.cleanup()  # Only this test's newly owned directory.

    def g(self, *args, cwd=None, data=None):
        result = subprocess.run(['git', *args], cwd=cwd or self.client, env=self.env,
                                input=data, capture_output=True, timeout=20)
        if result.returncode:
            raise RuntimeError('owned_git_fixture_failed_' + args[0])
        return result.stdout.decode().strip()

    def write(self, name, value):
        path = self.client/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def commit(self, message):
        self.g('add', '--all')  # Only an isolated synthetic fixture, never source worktrees.
        self.g('commit', '-q', '-m', message)
        return self.g('rev-parse', 'HEAD')

    def clean_commit(self):
        self.write('new.txt', 'public value')
        return self.commit('fixture public')

    def spec(self, local=None, old=None, branch='feature'):
        return 'refs/heads/'+branch+' '+(local or self.g('rev-parse', 'HEAD'))+' refs/heads/'+branch+' '+(old or guard.ZERO)+'\n'

    def evaluate(self, raw=None):
        previous = Path.cwd()
        os.chdir(self.client)
        try:
            with patch.dict(os.environ, self.env, clear=True):
                return guard.evaluate('origin', raw or self.spec())
        finally:
            os.chdir(previous)

    def wrapper(self, raw=None):
        return subprocess.run(['sh', str(HERE/'pre-push'), 'origin', 'fixture-url-not-logged'],
                              cwd=self.client, env=self.env, input=(raw if raw is not None else self.spec()).encode(),
                              capture_output=True, timeout=30)

    def categories(self, report):
        return {item['category'] for item in report.get('findings', [])}

    def test_G01_held_private_markers_and_old_identity_not_repeated(self):
        self.clean_commit()
        report = self.evaluate()
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(report['scans'][0]['verified_receiving_baseline'], self.base)
        self.assertEqual(report['scans'][0]['unpublished_commits'], 1)
        if LEGACY_HOOK:
            legacy = subprocess.run(['sh', str(LEGACY_HOOK), 'origin', 'fixture'], cwd=self.client,
                                    env=self.env, input=self.spec().encode(), capture_output=True, timeout=30)
            self.assertEqual(legacy.returncode, 1)  # Same clean branch used to be blocked by already-held data.

    def test_G02_final_held_secret_is_still_blocked(self):
        self.write('held-secret.txt', SECRET)
        self.commit('fixture held secret')
        self.g('push', '-q', 'origin', 'HEAD:main')
        self.clean_commit()
        report = self.evaluate()
        self.assertEqual(report['status'], 'BLOCKED')
        self.assertIn('snapshot_credential', self.categories(report))

    def test_G03_new_private_marker_blocked(self):
        self.write('new.txt', PRIVATE_HOST)
        self.commit('fixture new private')
        report = self.evaluate()
        self.assertIn('history_private_feature', self.categories(report))

    def test_G04_deleted_private_marker_still_blocked(self):
        self.write('removed.txt', PRIVATE_HOST)
        self.commit('fixture private introduced')
        (self.client/'removed.txt').unlink()
        self.commit('fixture private removed')
        self.assertIn('history_private_feature', self.categories(self.evaluate()))

    def test_G05_deleted_secret_still_blocked(self):
        self.write('removed.txt', SECRET)
        self.commit('fixture secret introduced')
        (self.client/'removed.txt').unlink()
        self.commit('fixture secret removed')
        report = self.evaluate()
        self.assertIn('history_credential', self.categories(report))
        self.assertNotIn('snapshot_credential', self.categories(report))

    def test_G06_deleted_sensitive_filename_still_blocked(self):
        self.write('.env', 'synthetic harmless content')
        self.commit('fixture sensitive file introduced')
        (self.client/'.env').unlink()
        self.commit('fixture sensitive file removed')
        report = self.evaluate()
        self.assertIn('history_sensitive_file', self.categories(report))
        self.assertNotIn('snapshot_sensitive_file', self.categories(report))

    def test_G07_new_bad_identity_blocked(self):
        self.g('config', 'user.email', 'blocked@example.invalid')
        self.clean_commit()
        self.g('config', 'user.email', 'fixture@local')
        report = self.evaluate()
        self.assertIn('history_identity_not_allowed', self.categories(report))
        self.assertNotIn('local_identity_not_allowed', self.categories(report))

    def test_G08_missing_local_identity_blocked(self):
        self.clean_commit()
        self.g('config', '--unset', 'user.email')
        self.assertIn('local_identity_not_allowed', self.categories(self.evaluate()))

    def test_G09_missing_remote_fails_despite_cached_ref(self):
        self.clean_commit()
        self.g('remote', 'set-url', 'origin', str(self.root/'missing.git'))
        result = self.wrapper()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(json.loads(result.stdout)['fail_closed'])

    def test_G10_stale_cached_main_cannot_hide_deleted_secret(self):
        self.write('removed.txt', SECRET)
        self.commit('fixture secret')
        (self.client/'removed.txt').unlink()
        tip = self.commit('fixture removed secret')
        self.g('update-ref', 'refs/remotes/origin/main', tip)
        report = self.evaluate()
        self.assertEqual(report['scans'][0]['verified_receiving_baseline'], self.base)
        self.assertIn('history_credential', self.categories(report))

    def test_G11_unknown_remote_object_fails_closed(self):
        self.clean_commit()
        tree = self.g('rev-parse', self.base+'^{tree}')
        unseen = self.g('-c', 'user.name=fixture', '-c', 'user.email=fixture@local', 'commit-tree', tree,
                        cwd=self.server, data=b'unseen remote root\n')
        self.g('update-ref', 'refs/heads/main', unseen, cwd=self.server)
        result = self.wrapper()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(json.loads(result.stdout)['fail_closed'])

    def test_G12_verified_empty_remote_scans_all_history(self):
        self.clean_commit()
        empty = self.root/'empty.git'
        self.g('init', '--bare', '-q', str(empty), cwd=self.root)
        self.g('remote', 'set-url', 'origin', str(empty))
        report = self.evaluate()
        self.assertIsNone(report['scans'][0]['verified_receiving_baseline'])
        self.assertIn('history_private_feature', self.categories(report))
        self.assertIn('history_identity_not_allowed', self.categories(report))

    def test_G13_existing_ref_uses_negotiated_object(self):
        self.clean_commit()
        self.g('remote', 'set-url', 'origin', str(self.root/'missing.git'))
        report = self.evaluate(self.spec(old=self.base))
        self.assertEqual(report['status'], 'PASS')

    def test_G14_multiple_refs_do_not_scan_only_head(self):
        clean = self.clean_commit()
        self.g('switch', '-q', '-c', 'bad', self.base)
        self.write('bad.txt', PRIVATE_HOST)
        bad = self.commit('fixture bad branch')
        raw = self.spec(local=clean, branch='feature') + self.spec(local=bad, branch='bad')
        report = self.evaluate(raw)
        self.assertEqual(len(report['scans']), 2)
        self.assertIn('history_private_feature', self.categories(report))

    def test_G15_deletion_ref_skips_content_only(self):
        self.g('remote', 'set-url', 'origin', str(self.root/'missing.git'))
        report = self.evaluate(self.spec(local=guard.ZERO, old=self.base))
        self.assertEqual(report['status'], 'PASS')
        self.assertTrue(report['scans'][0]['deletion'])

    def test_G16_merge_keeps_removed_secret_history_visible(self):
        self.clean_commit()
        self.g('switch', '-q', '-c', 'side', self.base)
        self.write('side.txt', SECRET)
        self.commit('fixture side secret')
        (self.client/'side.txt').unlink()
        self.commit('fixture side secret removed')
        self.g('switch', '-q', 'feature')
        self.g('merge', '--no-ff', '-m', 'fixture merge', 'side')
        self.assertIn('history_credential', self.categories(self.evaluate()))

    def test_G17_unreachable_branch_secret_not_part_of_push(self):
        clean = self.clean_commit()
        self.g('switch', '-q', '-c', 'not-pushed', self.base)
        self.write('other.txt', SECRET)
        self.commit('fixture not pushed secret')
        self.g('switch', '-q', 'feature')
        self.assertEqual(self.evaluate(self.spec(local=clean))['status'], 'PASS')

    def test_G18_comment_secret_blocked_and_value_not_printed(self):
        self.write('comment.py', '# ' + SECRET)
        self.commit('fixture comment secret')
        result = self.wrapper()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(SECRET.encode(), result.stdout + result.stderr)
        self.assertIn('snapshot_credential', self.categories(json.loads(result.stdout)))

    def test_G19_held_sensitive_filename_not_exempted(self):
        self.write('key.txt', 'synthetic non-secret')
        self.commit('fixture held filename')
        self.g('push', '-q', 'origin', 'HEAD:main')
        self.clean_commit()
        self.assertIn('snapshot_sensitive_file', self.categories(self.evaluate()))

    def test_G20_legacy_private_mode_does_not_disable_secret_checks(self):
        self.write('new.txt', PRIVATE_HOST+' '+SECRET)
        self.commit('fixture private mode secret')
        self.env['WORLDSIM_LOCAL_FEATURE_SCAN'] = '0'  # Fixture-only compatibility test, never real publishing mode.
        report = self.evaluate()
        self.assertIn('snapshot_credential', self.categories(report))
        self.assertIn('history_credential', self.categories(report))
        self.assertNotIn('history_private_feature', self.categories(report))

    def test_G21_patterns_match_unchanged_pre_commit(self):
        source = (HERE/'pre-commit').read_text()
        credential = re.search(r"^PATTERN='([^']+)'", source, re.M)[1]
        private = re.search(r"^LOCAL_PATTERN='([^']+)'", source, re.M)[1]
        self.assertEqual(credential, guard.CREDENTIAL_PATTERN)
        self.assertEqual(private, guard.LOCAL_PATTERN)

    def test_G22_invalid_or_empty_contract_fails_closed(self):
        for raw in ('', 'invalid row\n', 'refs/heads/a bad refs/heads/a '+guard.ZERO+'\n'):
            result = self.wrapper(raw)
            self.assertEqual(result.returncode, 1)
            self.assertTrue(json.loads(result.stdout)['fail_closed'])

    def test_G23_root_commit_with_no_receiving_baseline(self):
        clean = self.root/'root-client'
        empty = self.root/'root-server.git'
        self.g('init', '--bare', '-q', str(empty), cwd=self.root)
        self.g('init', '-q', '-b', 'feature', str(clean), cwd=self.root)
        self.client = clean
        self.g('config', 'user.name', 'fixture')
        self.g('config', 'user.email', 'fixture@local')
        self.g('remote', 'add', 'origin', str(empty))
        self.clean_commit()
        report = self.evaluate()
        self.assertEqual(report['status'], 'PASS')
        self.assertIsNone(report['scans'][0]['verified_receiving_baseline'])

    def test_G24_real_git_push_invokes_wrapper(self):
        self.clean_commit()
        self.g('config', 'core.hooksPath', str(HERE))  # Only the owned fixture, production config stays unchanged.
        result = subprocess.run(['git', 'push', 'origin', 'feature'], cwd=self.client,
                                env=self.env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b'values_and_identity_addresses_redacted', result.stdout + result.stderr)
        remote = self.g('ls-remote', 'origin', 'refs/heads/feature')
        self.assertIn(self.g('rev-parse', 'HEAD'), remote)

    def test_G25_missing_python_wrapper_fails_closed(self):
        empty_path = self.root/'no-interpreters'
        empty_path.mkdir()
        env = dict(self.env, PATH=str(empty_path))
        result = subprocess.run(['/bin/sh', str(HERE/'pre-push'), 'origin', 'fixture'],
                                cwd=self.client, env=env, input=self.spec().encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'Python is required', result.stderr)

    def test_G26_secrets_in_hook_directory_not_exempted(self):
        self.write('.githooks/custom.py', SECRET)
        self.commit('fixture secret in hooks')
        report = self.evaluate()
        self.assertIn('snapshot_credential', self.categories(report))
        self.assertIn('history_credential', self.categories(report))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-root', required=True)
    parser.add_argument('--legacy-hook')
    args = parser.parse_args()
    OUTPUT_ROOT = Path(args.output_root)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    LEGACY_HOOK = Path(args.legacy_hook) if args.legacy_hook else None
    output = OUTPUT_ROOT/'guard-results.json'
    if output.exists():
        raise FileExistsError('refusing overwrite')
    class Result(unittest.TestResult):
        def __init__(self):
            super().__init__()
            self.passed = []
        def addSuccess(self, test):
            super().addSuccess(test)
            self.passed.append(test.id())
    result = Result()
    unittest.defaultTestLoader.loadTestsFromTestCase(Tests).run(result)
    report = {'checked_at': datetime.now(timezone.utc).isoformat(),
        'status': 'PASS_OWNED_GIT_GUARD_TESTS' if result.wasSuccessful() and result.testsRun == 26 else 'FAIL',
        'tests_run': result.testsRun, 'passed': len(result.passed), 'ids': result.passed, 'skipped': result.skipped,
        'failures': [{'test': test.id(), 'trace': trace} for test, trace in result.failures],
        'errors': [{'test': test.id(), 'trace': trace} for test, trace in result.errors],
        'source_hashes': {name: hashlib.sha256((HERE/name).read_bytes()).hexdigest() for name in
            ('pre-commit', 'pre-push', 'push_guard.py', 'test_push_guard.py')},
        'scope': 'synthetic local Git/bare remotes only; no Internet/production refs/real credentials/guard disabling'}
    output.write_text(json.dumps(report, ensure_ascii=True, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=True, indent=2))
    raise SystemExit(0 if report['status'].startswith('PASS') else 1)
