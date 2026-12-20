#!/usr/bin/env python3
"""Synchronize Pi-hole dns.hosts from a verified, completed backup."""
import argparse
import datetime as dt
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib

FILES = ('config.tar.gz', 'manifest.json', 'pihole-data.tar.gz')
NAME = re.compile(r'^(\d{8}T\d{6}Z)-[A-Za-z0-9_-]+$')
HOST = re.compile(r'^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\.?$')

def run(*args, timeout=60):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()

def parse_records(records):
    if not isinstance(records, list) or not all(isinstance(x, str) for x in records):
        raise ValueError('dns.hosts must be a list of strings')
    result = {}
    for record in records:
        fields = record.split()
        if len(fields) < 2:
            raise ValueError('invalid hosts entry')
        address = str(ipaddress.ip_address(fields[0]))
        for name in fields[1:]:
            if not HOST.fullmatch(name):
                raise ValueError(f'invalid hostname: {name}')
            key = (name.rstrip('.').lower(), ipaddress.ip_address(address).version)
            if key in result and result[key] != address:
                raise ValueError(f'conflicting addresses for {key[0]}')
            result[key] = address
    return result

def read_records(raw):
    obj = tomllib.loads(raw.decode('utf-8'))
    records = obj['dns']['hosts']
    cnames = obj['dns'].get('cnameRecords', [])
    if not isinstance(cnames, list) or not all(isinstance(x, str) for x in cnames):
        raise ValueError('dns.cnameRecords must be a list of strings')
    aliases = {}
    for item in cnames:
        parts = item.split(',')
        if len(parts) not in (2, 3) or not all(HOST.fullmatch(n) for n in parts[:2]):
            raise ValueError('invalid CNAME record')
        if len(parts) == 3 and (not parts[2].isdigit() or int(parts[2]) > 2147483647):
            raise ValueError('invalid CNAME TTL')
        key, target = (x.rstrip('.').lower() for x in parts[:2])
        if key in aliases:
            raise ValueError('duplicate CNAME record')
        aliases[key] = target
    return (records, cnames), (parse_records(records), aliases)

def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

def select_backup(mount, source, hostname, max_age):
    run('stat', str(mount / '.'), timeout=35)
    entry = json.loads(run('findmnt', '-J', '-T', str(mount), '-o', 'SOURCE,FSTYPE,TARGET,OPTIONS'))['filesystems'][0]
    if entry['source'] != source or entry['target'] != str(mount) or entry['fstype'] not in ('nfs', 'nfs4') or 'ro' not in entry['options'].split(','):
        raise ValueError('expected read-only NFS mount not present')
    candidates = sorted((p for p in mount.iterdir() if NAME.fullmatch(p.name) and p.is_dir() and not p.is_symlink()), key=lambda p: p.name, reverse=True)
    if not candidates:
        raise ValueError('no completed backup found')
    path = candidates[0]
    stamp = dt.datetime.strptime(NAME.fullmatch(path.name).group(1), '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds()
    if age < -300 or age > max_age * 3600:
        raise ValueError('newest backup is stale or has a future timestamp')
    lines = (path / 'SHA256SUMS').read_text().splitlines()
    expected = {}
    for line in lines:
        m = re.fullmatch(r'([0-9a-f]{64})  ([a-zA-Z0-9.-]+)', line)
        if not m or m.group(2) in expected:
            raise ValueError('invalid checksum manifest')
        expected[m.group(2)] = m.group(1)
    if set(expected) != set(FILES):
        raise ValueError('unexpected backup file list')
    for name in FILES:
        file = path / name
        if file.is_symlink() or not file.is_file() or digest(file) != expected[name]:
            raise ValueError(f'checksum failed: {name}')
    manifest = json.loads((path / 'manifest.json').read_text())
    if manifest['hostname'].lower() != hostname.lower() or manifest['created_utc'] != stamp.strftime('%Y%m%dT%H%M%SZ'):
        raise ValueError('backup source hostname or timestamp mismatch')
    with tarfile.open(path / 'pihole-data.tar.gz', 'r:gz') as archive:
        matches = [m for m in archive if m.name in ('./pihole.toml', 'pihole.toml')]
        if len(matches) != 1 or not matches[0].isfile() or matches[0].size > 4 * 1024 * 1024:
            raise ValueError('missing, duplicate or invalid pihole.toml')
        lines, records = read_records(archive.extractfile(matches[0]).read())
    if not records[0] and not records[1]:
        raise ValueError('empty source records require manual investigation')
    return path.name, lines, records, manifest['image_reference']

def current(container):
    raw = subprocess.check_output(['docker', 'exec', container, 'cat', '/etc/pihole/pihole.toml'], timeout=30)
    return read_records(raw)

def set_records(container, lines):
    for key, values in zip(('dns.hosts', 'dns.cnameRecords'), lines):
        run('docker', 'exec', container, 'pihole-FTL', '--config', key, json.dumps(values), timeout=60)


def verify(address, records):
    hosts, aliases = records
    for (name, family), expected in hosts.items():
        qtype = 'A' if family == 4 else 'AAAA'
        for tcp in (False, True):
            args = ['dig', f'@{address}', name, qtype, '+short', '+time=2', '+tries=1']
            if tcp:
                args.append('+tcp')
            if expected not in run(*args, timeout=5).splitlines():
                raise ValueError(f'DNS verification failed: {name} {qtype} {expected} ({"TCP" if tcp else "UDP"})')
    for name, target in aliases.items():
        for tcp in (False, True):
            args = ['dig', f'@{address}', name, 'CNAME', '+short', '+time=2', '+tries=1']
            if tcp:
                args.append('+tcp')
            answers = [x.rstrip('.').lower() for x in run(*args, timeout=5).splitlines()]
            if target not in answers:
                raise ValueError(f'CNAME verification failed: {name} -> {target}')

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mount', type=Path, default=Path('/mnt/pihole-backups'))
    p.add_argument('--source', default='192.168.1.55:/pihole.home.arpa')
    p.add_argument('--hostname', default='wayne')
    p.add_argument('--container', default='pihole-new')
    p.add_argument('--address', default='192.168.1.63')
    p.add_argument('--max-age-hours', type=int, default=48)
    p.add_argument('--state-dir', type=Path, default=Path('/var/lib/pihole-local-dns-sync'))
    p.add_argument('--backup', help='Require the newest backup to match this previewed set name')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--allow-removals', action='store_true', help='Allow reviewed removals, changed addresses or more than 10 additions in this run')
    a = p.parse_args()
    if os.geteuid() != 0:
        p.error('run as root')
    os.umask(0o077)
    a.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (a.state_dir / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        name, desired_lines, desired, image = select_backup(a.mount, a.source, a.hostname, a.max_age_hours)
        if a.backup and name != a.backup:
            raise ValueError('newest backup changed since preview; preview again')
        actual_image = run('docker', 'inspect', a.container, '--format', '{{.Config.Image}}')
        if actual_image != image:
            raise ValueError('primary and secondary image references differ; review compatibility')
        old_lines, old = current(a.container)
        removed = {k: v for k, v in old[0].items() if desired[0].get(k) != v}
        added = {k: v for k, v in desired[0].items() if old[0].get(k) != v}
        removed_aliases = set(old_lines[1]) - set(desired_lines[1])
        added_aliases = set(desired_lines[1]) - set(old_lines[1])
        print(f'Backup: {name}; existing: {len(old[0])} hosts, {len(old[1])} CNAMEs; desired: {len(desired[0])} hosts, {len(desired[1])} CNAMEs', flush=True)
        for label, changes in [('REMOVE/CHANGE', removed), ('ADD/CHANGE', added)]:
            for (host, family), address in sorted(changes.items()):
                print(f'{label}: {host} {"A" if family == 4 else "AAAA"} {address}', flush=True)
        for label, changes in [('REMOVE/CHANGE CNAME', removed_aliases), ('ADD/CHANGE CNAME', added_aliases)]:
            for record in sorted(changes):
                print(f'{label}: {record}', flush=True)

        if not a.apply:
            print('Preview only; no changes made.')
            return
        if (removed or removed_aliases or len(added) + len(added_aliases) > 10) and not a.allow_removals:
            raise ValueError('removals, address changes or more than 10 additions require a reviewed manual run with --allow-removals')
        if desired_lines == old_lines:
            verify(a.address, desired)
            print('Already synchronized; DNS verification passed.')
            return
        # Persist the exact previous hosts entries before touching the container.
        previous = a.state_dir / 'previous.json'
        with tempfile.NamedTemporaryFile('w', dir=a.state_dir, delete=False) as f:
            json.dump(old_lines, f)
            f.flush()
            os.fsync(f.fileno())
            temp = f.name
        os.replace(temp, previous)
        try:
            set_records(a.container, desired_lines)
            for _ in range(15):
                try:
                    if current(a.container)[0] != desired_lines:
                        raise ValueError('configuration not yet updated')
                    verify(a.address, desired)
                    break
                except (ValueError, subprocess.SubprocessError):
                    time.sleep(2)
            else:
                raise ValueError('configuration or DNS verification failed')
        except Exception:
            print('Apply failed; attempting rollback', file=sys.stderr, flush=True)
            set_records(a.container, old_lines)
            for _ in range(15):
                try:
                    if current(a.container)[0] == old_lines:
                        verify(a.address, old)
                        print('Rollback verified', file=sys.stderr)
                        break
                except (ValueError, subprocess.SubprocessError):
                    pass
                time.sleep(2)
            else:
                print('ROLLBACK NOT VERIFIED: inspect secondary immediately', file=sys.stderr)
            raise
        print(f'Applied and verified {name}; previous entries saved in {previous}', flush=True)

if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f'Local DNS sync failed: {exc}', file=sys.stderr)
        sys.exit(1)
