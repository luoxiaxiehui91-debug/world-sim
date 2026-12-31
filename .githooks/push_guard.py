#!/usr/bin/env python3
"""Fail-closed pre-push: complete final-tree secrets, every unpublished commit.

Only private deployment markers and author/committer history already held by
the same verified receiving remote are excluded. Cached tracking refs are not
evidence. No secret values, identity addresses or remote URLs are printed.
"""
from dataclasses import dataclass
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys

ZERO = '0' * 40
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
CREDENTIAL_PATTERN = (r'sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{36}|gho_[A-Za-z0-9]{36}|'
                      r'github_pat_[A-Za-z0-9_]{40,}|AKIA[0-9A-Z]{16}|'
                      r'BEGIN (RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY')
LOCAL_PATTERN = (r'(^|[^0-9])192\.168\.[0-9]{1,3}\.[0-9]{1,3}([^0-9]|$)|/vol2/'
                 + r'1000/|TSX@[0-9]')
SENSITIVE_PATTERN = (r'(^|/)\.env$|(^|/)key\.txt$|\.pem$|\.p12$|(^|/)[^/]*\.key$|'
                     r'credentials\.json$|service-account.*\.json$')
CREDENTIAL = re.compile(CREDENTIAL_PATTERN)
LOCAL = re.compile(LOCAL_PATTERN)
SENSITIVE = re.compile(SENSITIVE_PATTERN)


class GuardError(Exception):
    """Only a fixed error code, never arbitrary command stderr."""


@dataclass(frozen=True)
class PushRef:
    local_ref: str
    local_oid: str
    remote_ref: str
    remote_oid: str


def git(*args, allowed=(0,), timeout=60):
    try:
        result = subprocess.run(['git', *args], capture_output=True,
                                env=dict(os.environ, GIT_TERMINAL_PROMPT='0'), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise GuardError('git_unavailable_or_timeout') from None
    if result.returncode not in allowed:
        raise GuardError('git_read_failed')
    return result


def safe_text(value):
    value = CREDENTIAL.sub('[REDACTED_CREDENTIAL]', value)
    value = re.sub(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+', '[IDENTITY]', value)
    return LOCAL.sub('[PRIVATE_DEPLOYMENT_MARKER]', value)


def parse_refs(raw):
    refs = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 4 or not OID.fullmatch(parts[1]) or not OID.fullmatch(parts[3]):
            raise GuardError('invalid_push_objects')
        if not parts[0].startswith('refs/') or not parts[2].startswith('refs/'):
            raise GuardError('invalid_push_refs')
        refs.append(PushRef(*parts))
    if not refs:
        raise GuardError('missing_push_objects')
    return refs


def is_zero(oid):
    return bool(oid) and set(oid) == {'0'}


def commit_oid(oid):
    result = git('rev-parse', '--verify', oid + '^{commit}')
    value = result.stdout.decode().strip()
    if not OID.fullmatch(value):
        raise GuardError('unverifiable_commit')
    return value


def receiving_main(remote):
    if not remote or remote.startswith('-'):
        raise GuardError('invalid_receiving_remote')
    result = git('ls-remote', '--heads', remote, 'refs/heads/main', timeout=30)
    lines = result.stdout.decode().splitlines()
    if not lines:
        return None  # Verified empty baseline: scan all local history conservatively.
    if len(lines) != 1:
        raise GuardError('ambiguous_remote_baseline')
    parts = lines[0].split()
    if len(parts) != 2 or parts[1] != 'refs/heads/main' or not OID.fullmatch(parts[0]):
        raise GuardError('invalid_remote_baseline')
    return commit_oid(parts[0])  # Missing local object is an error, never an exemption.


def email_allowed(value):
    rules = ['*@users.noreply.github.com', '*@local']
    rules += os.environ.get('WORLDSIM_EMAIL_ALLOWLIST', '').split()
    return bool(value) and any(fnmatch.fnmatchcase(value, rule) for rule in rules)


def finding(problems, category, path=None, line=None, oid=None):
    item = {'category': category}
    if path is not None:
        item['path'] = safe_text(path)
    if line is not None:
        item['line'] = line
    if oid is not None:
        item['commit'] = oid
    if item not in problems:
        problems.append(item)


def snapshot_scan(oid, problems):
    paths = git('ls-tree', '-r', '--name-only', '-z', oid).stdout.decode(errors='replace').split('\0')
    for path in filter(None, paths):
        if SENSITIVE.search(path):
            finding(problems, 'snapshot_sensitive_file', path, oid=oid)
    # Includes hooks and comments. Binary handling matches the old text-diff fallback.
    matches = git('grep', '-I', '-n', '--full-name', '-E', CREDENTIAL_PATTERN, oid, '--', allowed=(0, 1))
    for line in matches.stdout.decode(errors='replace').splitlines():
        match = re.match(r'^[0-9a-f]{40,64}:(.+?):([0-9]+):', line)
        if match:
            finding(problems, 'snapshot_credential', match[1], int(match[2]), oid)
        else:
            finding(problems, 'snapshot_credential', '(matched file)', oid=oid)


def history_scan(oid, local_scan, problems):
    paths = git('diff-tree', '--root', '-m', '-r', '--no-commit-id', '--name-only', '-z', oid).stdout.decode(errors='replace').split('\0')
    for path in filter(None, paths):
        if SENSITIVE.search(path):
            finding(problems, 'history_sensitive_file', path, oid=oid)
    patch = git('-c', 'core.quotepath=false', 'diff-tree', '--root', '-m', '-p', '-r',
                '--no-commit-id', '--no-ext-diff', '--no-textconv', '--unified=0', oid).stdout.decode(errors='replace')
    path, line_number = '(matched file)', 0
    for line in patch.splitlines():
        if line.startswith('+++ b/'):
            path = line[6:]
            continue
        hunk = re.match(r'@@ .* \+([0-9]+)', line)
        if hunk:
            line_number = int(hunk[1])
            continue
        if line.startswith('+') and not line.startswith('+++'):
            if CREDENTIAL.search(line[1:]):
                finding(problems, 'history_credential', path, line_number, oid)
            if local_scan and LOCAL.search(line[1:]):
                finding(problems, 'history_private_feature', path, line_number, oid)
            line_number += 1
        elif line.startswith(' '):
            line_number += 1
    identities = git('show', '-s', '--format=%ae%x00%ce', oid).stdout.decode().strip().split('\0')
    if len(identities) != 2 or not all(email_allowed(value) for value in identities):
        finding(problems, 'history_identity_not_allowed', oid=oid)


def evaluate(remote, raw):
    local_mode = os.environ.get('WORLDSIM_LOCAL_FEATURE_SCAN', '1')
    if local_mode not in ('0', '1'):
        raise GuardError('invalid_scan_policy')
    refs = parse_refs(raw)
    problems, scans = [], []
    email = git('config', '--get', 'user.email', allowed=(0, 1)).stdout.decode().strip()
    if not email_allowed(email):
        finding(problems, 'local_identity_not_allowed')
    main_checked, main_baseline = False, None
    scanned_snapshots, scanned_commits = set(), set()
    for ref in refs:
        if is_zero(ref.local_oid):
            scans.append({'ref': safe_text(ref.local_ref), 'deletion': True})
            continue
        local_oid = commit_oid(ref.local_oid)
        if local_oid not in scanned_snapshots:
            snapshot_scan(local_oid, problems)
            scanned_snapshots.add(local_oid)
        if is_zero(ref.remote_oid):
            if not main_checked:
                main_baseline = receiving_main(remote)
                main_checked = True
            baseline = main_baseline
        else:
            baseline = commit_oid(ref.remote_oid)
        arguments = ['rev-list', local_oid]
        if baseline:
            arguments.append('^' + baseline)
        commits = git(*arguments).stdout.decode().splitlines()
        for oid in commits:
            if not OID.fullmatch(oid):
                raise GuardError('invalid_history_oid')
            if oid not in scanned_commits:
                history_scan(oid, local_mode == '1', problems)
                scanned_commits.add(oid)
        if shutil.which('gitleaks'):
            # Retain the original full reachable-history gitleaks path when installed.
            result = subprocess.run(['gitleaks', 'detect', '--source', '.', '--log-opts='+local_oid,
                                     '--redact', '--verbose'], capture_output=True, timeout=120)
            if result.returncode:
                finding(problems, 'gitleaks_failed_or_detected', oid=local_oid)
        scans.append({'ref': safe_text(ref.local_ref), 'local_commit': local_oid, 'verified_receiving_baseline': baseline,
                      'unpublished_commits': len(commits), 'snapshot_credential_and_files_full': True})
    return {'status': 'PASS' if not problems else 'BLOCKED', 'local_feature_scan': local_mode,
            'scans': scans, 'findings': problems, 'values_and_identity_addresses_redacted': True}


def main():
    try:
        if len(sys.argv) != 3 or sys.stdin.isatty():
            raise GuardError('git_pre_push_contract_required')
        report = evaluate(sys.argv[1], sys.stdin.read())
    except (GuardError, OSError, ValueError, subprocess.TimeoutExpired):
        report = {'status': 'BLOCKED', 'findings': [{'category': 'unverifiable_input_or_baseline'}],
                  'fail_closed': True, 'values_and_identity_addresses_redacted': True}
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
