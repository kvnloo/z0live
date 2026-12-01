#!/usr/bin/env python3
"""Stage a core broker release and an offline LaunchAgent candidate. No launchctl."""

import argparse
import fcntl
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile

LABEL = 'com.zer0.z0live.core'
ARGS = ['../bin/z0live', 'serve']
PATHS = ('deploy/macos/run.sh', 'bin', 'desktop', 'voice-adapter', 'collab', 'docs/API.md')
MARKER = '.z0live-core-commit'


def check_release(path, sha):
    if path.is_symlink() or (path / MARKER).read_text().strip() != sha:
        raise ValueError(f'Not a staged core release: {path}')
    if not (path / 'bin/z0live').is_file() or not (path / 'desktop/z0live_desktop').is_dir() or not os.access(
        path / 'deploy/macos/run.sh', os.X_OK
    ) or not (path / 'voice-adapter/openai_login.py').is_file():
        raise ValueError(f'Incomplete core release: {path}')


def stage(args):
    if args.profile == 'default' or not re.fullmatch(r'[a-zA-Z0-9_-]+', args.profile):
        raise ValueError('Expected a named primary Hermes profile')
    if not args.python.is_absolute() or not args.python.is_file() or not os.access(args.python, os.X_OK):
        raise ValueError('--python must be an absolute executable Python path')
    if args.output_plist.exists() or args.output_plist.is_symlink():
        raise ValueError('--output-plist must be a new file outside LaunchAgents')
    if args.output_plist.resolve().parent == (Path.home() / 'Library/LaunchAgents').resolve():
        raise ValueError('Stage the candidate outside LaunchAgents')
    with args.from_plist.open('rb') as stream:
        plist = plistlib.load(stream)
    argv = plist.get('ProgramArguments')
    if (plist.get('Label') != LABEL or not isinstance(argv, list) or argv[1:] != ARGS
            or 'Program' in plist or 'BundleProgram' in plist):
        raise ValueError('Expected the core broker run.sh LaunchAgent plist')
    env = plist.get('EnvironmentVariables', {})
    if not isinstance(env, dict):
        raise ValueError('Expected EnvironmentVariables to be a dictionary')
    sha = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options',
                                   f'{args.commit}^{{commit}}'], text=True).strip()
    root = args.releases.resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    release = root / sha
    with (root / '.stage.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if release.exists() or release.is_symlink():
            check_release(release, sha)
        else:
            with tempfile.TemporaryDirectory(prefix='.stage-', dir=root) as temp:
                temp = Path(temp)
                tree = temp / 'tree'
                tree.mkdir(mode=0o700)
                # Select only tracked runtime paths that exist (collab is optional on older revisions).
                paths = [name for name in PATHS if subprocess.check_output(['git', 'ls-tree', sha, '--', name])]
                if not paths:
                    raise ValueError('Commit has no core runtime paths')
                archive = temp / 'repo.tar'
                subprocess.run(['git', 'archive', '--format=tar', '-o', str(archive), sha, '--', *paths], check=True)
                subprocess.run(['tar', '-xf', str(archive), '-C', str(tree)], check=True)
                (tree / MARKER).write_text(sha + '\n')
                check_release(tree, sha)
                tree.rename(release)
    plist['ProgramArguments'] = [str(release / 'deploy/macos/run.sh'), *ARGS]
    plist['WorkingDirectory'] = str(release / 'voice-adapter')
    plist['EnvironmentVariables'] = dict(env, Z0LIVE_PY=str(args.python), PYTHONDONTWRITEBYTECODE='1',
                                         Z0LIVE_PRIMARY_HOST_PROFILE=args.profile)
    payload = plistlib.dumps(plist)
    with args.output_plist.open('xb') as stream:
        stream.write(payload)
    return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('commit', help='reviewed Git commit or ref, resolved in the current checkout')
    parser.add_argument('--from-plist', type=Path, required=True)
    parser.add_argument('--output-plist', type=Path, required=True)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--releases', type=Path, default=Path.home() / '.local/share/z0live/core-releases')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(stage(args))
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'core-release: {exc}\n')


if __name__ == '__main__':
    main()
