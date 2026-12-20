import importlib.util
from pathlib import Path
import unittest
import datetime
import hashlib
import io
import json
import tarfile
import tempfile
from unittest import mock

spec = importlib.util.spec_from_file_location('sync', Path(__file__).with_name('sync-local-dns.py'))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

class RecordsTest(unittest.TestCase):
    def test_parses_aliases_ipv4_and_ipv6(self):
        result = sync.parse_records(['192.0.2.1 alpha.example beta.example', '2001:db8::1 alpha.example'])
        self.assertEqual(result[('beta.example', 4)], '192.0.2.1')
        self.assertEqual(result[('alpha.example', 6)], '2001:db8::1')

    def test_rejects_conflicting_address(self):
        with self.assertRaises(ValueError):
            sync.parse_records(['192.0.2.1 alpha.example', '192.0.2.2 alpha.example'])

    def test_rejects_invalid_hostname_or_address(self):
        for value in ['bad alpha.example', '192.0.2.1 invalid/name', '192.0.2.1']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                sync.parse_records([value])

    def test_preserves_hosts_line_order(self):
        lines, parsed = sync.read_records(b'[dns]\nhosts = ["192.0.2.1 beta alpha", "192.0.2.2 gamma"]')
        self.assertEqual(lines[0][0], '192.0.2.1 beta alpha')
        self.assertEqual(len(parsed[0]), 3)

    def test_validates_cnames(self):
        lines, parsed = sync.read_records(b'[dns]\nhosts = []\ncnameRecords = ["alias.example,target.example,60"]')
        self.assertEqual(parsed[1]['alias.example'], 'target.example')
        with self.assertRaises(ValueError):
            sync.read_records(b'[dns]\nhosts = []\ncnameRecords = ["bad,record,not-a-ttl"]')

class BackupTest(unittest.TestCase):
    def create_backup(self, root):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        path = root / (stamp + '-test')
        path.mkdir()
        (path / 'config.tar.gz').write_bytes(b'configuration')
        (path / 'manifest.json').write_text(json.dumps({'hostname': 'wayne', 'created_utc': stamp, 'image_reference': 'pihole:test'}))
        with tarfile.open(path / 'pihole-data.tar.gz', 'w:gz') as archive:
            content = b'[dns]\nhosts = ["192.0.2.1 a.example"]\ncnameRecords = ["b.example,a.example"]\n'
            info = tarfile.TarInfo('./pihole.toml')
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        (path / 'SHA256SUMS').write_text(''.join(f'{sync.digest(path / name)}  {name}\n' for name in sync.FILES))
        return path

    def select(self, root):
        mount = json.dumps({'filesystems': [{'source': 'nas:/dns', 'target': str(root), 'fstype': 'nfs4', 'options': 'ro,nosuid'}]})
        with mock.patch.object(sync, 'run', side_effect=['', mount]):
            return sync.select_backup(root, 'nas:/dns', 'wayne', 48)

    def test_accepts_verified_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.create_backup(root)
            _, lines, records, image = self.select(root)
            self.assertEqual(lines[1], ['b.example,a.example'])
            self.assertEqual(records[1]['b.example'], 'a.example')
            self.assertEqual(image, 'pihole:test')

    def test_rejects_corrupt_newest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = self.create_backup(root)
            (backup / 'config.tar.gz').write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'checksum failed'):
                self.select(root)

    def test_rejects_wrong_host(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.create_backup(root)
            mount = json.dumps({'filesystems': [{'source': 'nas:/dns', 'target': str(root), 'fstype': 'nfs4', 'options': 'ro'}]})
            with mock.patch.object(sync, 'run', side_effect=['', mount]):
                with self.assertRaisesRegex(ValueError, 'hostname'):
                    sync.select_backup(root, 'nas:/dns', 'other', 48)

if __name__ == '__main__':
    unittest.main()
