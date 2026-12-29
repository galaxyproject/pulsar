import os
import shlex
import subprocess

SSH_OPTIONS = ['-o', 'StrictHostKeyChecking=no', '-o', 'PreferredAuthentications=publickey', '-o', 'PubkeyAuthentication=yes']


def rsync_get_file(uri_from, uri_to, user, host, port, key):
    cmd = [
        'rsync',
        '-s',
        '-e',
        'ssh -i {} -p {} {}'.format(key, port, ' '.join(SSH_OPTIONS)),
        f'{user}@{host}:{uri_from}',
        uri_to,
    ]
    _call(cmd)


def rsync_post_file(uri_from, uri_to, user, host, port, key):
    _ensure_dir(uri_to, key, port, user, host)
    cmd = [
        'rsync',
        '-s',
        '-e',
        'ssh -i {} -p {} {}'.format(key, port, ' '.join(SSH_OPTIONS)),
        uri_from,
        f'{user}@{host}:{uri_to}',
    ]
    _call(cmd)


def scp_get_file(uri_from, uri_to, user, host, port, key):
    cmd = ['scp', '-P', str(port), '-i', key, *SSH_OPTIONS, f'{user}@{host}:{uri_from}', uri_to]
    _call(cmd)


def scp_post_file(uri_from, uri_to, user, host, port, key):
    _ensure_dir(uri_to, key, port, user, host)
    cmd = ['scp', '-P', str(port), '-i', key, *SSH_OPTIONS, uri_from, f'{user}@{host}:{uri_to}']
    _call(cmd)


def _ensure_dir(uri_to, key, port, user, host):
    directory = os.path.dirname(uri_to)
    cmd = ['ssh', '-i', key, '-p', str(port), *SSH_OPTIONS, f'{user}@{host}', 'mkdir', '-p', shlex.quote(directory)]
    _call(cmd)


def _call(cmd):
    exit_code = subprocess.check_call(cmd)
    if exit_code != 0:
        raise Exception(f"{cmd[0]} exited with code {exit_code}")


___all__ = [
    'rsync_post_file',
    'rsync_get_file',
    'scp_post_file',
    'scp_get_file'
]
