# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 2 or later as
# published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#

import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helper import prepare_module
from vyos.defaults import directories

INSTALLER = os.path.join(os.path.dirname(__file__), '../op_mode/image_installer.py')


class TestImageInstallerConfigCopy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # the running image name is looked up on import
        with tempfile.TemporaryDirectory() as data_dir:
            Path(data_dir, 'version.json').write_text('{"version": "test"}')
            with mock.patch.dict(directories, {'data': f'{data_dir}/'}):
                cls.installer = prepare_module(INSTALLER, 'image_installer')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src = self.tmp / 'src'
        self.dst = self.tmp / 'dst'
        self.src.mkdir()

        # changing owners needs root: record the calls instead
        self.owners = {}
        self.modes = {}
        self.warnings = []
        for name, func in (
            ('lchown', lambda path, *ids: self.owners.update({self.rel(path): ids})),
            ('chmod', lambda path, mode: self.modes.update({self.rel(path): mode})),
            ('Warning', self.warnings.append),
        ):
            patcher = mock.patch.object(self.installer, name, func)
            patcher.start()
            self.addCleanup(patcher.stop)

    def rel(self, path):
        return os.path.relpath(path, self.dst)

    def id_map(self, old, new):
        files = []
        for name, ids in (('old', old), ('new', new)):
            files.append(self.tmp / name)
            files[-1].write_text(''.join(f'{n}:x:{i}:\n' for n, i in ids.items()))
        return self.installer.IdMap('uid', *files)

    def copy(self, uids=None):
        uids = uids or self.id_map({}, {})
        gids = self.id_map({'vyattacfg': 102}, {'vyattacfg': 103})
        self.installer.copy_config_tree(self.src, self.dst, uids, gids)

    def test_read_ids_skips_malformed_lines(self):
        path = self.tmp / 'passwd'
        path.write_text('\nshort:x\nnoid:x::\nodd:x:\u00b2:\nfrr:x:108:\n')
        self.assertEqual(self.installer.read_ids(path), {'frr': 108})

    def test_system_account_follows_its_name(self):
        uids = self.id_map({'_kea': 101, 'frr': 109}, {'_kea': 100, 'frr': 108})
        self.assertEqual([uids(101), uids(109)], [100, 108])
        self.assertEqual(self.warnings, [])

    def test_root_and_regular_ids_are_kept(self):
        uids = self.id_map({'root': 0, 'user': 1000}, {'root': 0, 'user': 1001})
        self.assertEqual([uids(0), uids(1000), uids(4000)], [0, 1000, 4000])
        self.assertEqual(self.warnings, [])

    def test_removed_account_does_not_give_files_to_another(self):
        uids = self.id_map({'strongswan': 100, 'salt': 997}, {'_kea': 100})
        self.assertEqual([uids(100), uids(100), uids(997)], [0, 0, 997])
        self.assertEqual(len(self.warnings), 1)

    def test_unnamed_id_is_kept_with_a_warning(self):
        uids = self.id_map({}, {'stunnel4': 995})
        self.assertEqual(uids(995), 995)
        self.assertEqual(len(self.warnings), 1)

    def test_regular_id_of_another_account_is_kept_with_a_warning(self):
        uids = self.id_map({'user': 1000}, {'other': 1000})
        self.assertEqual([uids(1000), uids(1000)], [1000, 1000])
        self.assertEqual(len(self.warnings), 1)

    def test_entries_keep_owner_and_mode(self):
        (self.src / 'dir').mkdir()
        (self.src / 'dir/file').touch()
        (self.src / 'dir/file').chmod(0o2750)
        (self.src / 'link').symlink_to('dir')
        (self.src / 'dangling').symlink_to('/nowhere')

        def lstat(path):
            return SimpleNamespace(
                st_mode=os.lstat(path).st_mode, st_uid=109, st_gid=4000
            )

        with mock.patch.object(self.installer, 'lstat', lstat):
            self.copy(self.id_map({'frr': 109}, {'frr': 108}))
        del self.owners['.']
        entries = ('dir', 'dir/file', 'link', 'dangling')
        self.assertEqual(self.owners, dict.fromkeys(entries, (108, 4000)))
        self.assertEqual(self.modes['dir/file'], 0o2750)
        self.assertEqual(os.readlink(self.dst / 'link'), 'dir')
        self.assertNotIn('link', self.modes)

    def test_root_directory_is_the_one_of_the_new_image(self):
        self.src.chmod(0o755)
        self.copy()
        self.assertEqual(self.owners['.'], (0, 103))
        self.assertEqual(self.modes['.'], 0o2775)

    def test_missing_vyattacfg_group_is_reported(self):
        ids = self.id_map({}, {})
        with self.assertRaisesRegex(RuntimeError, 'vyattacfg'):
            self.installer.copy_config_tree(self.src, self.dst, ids, ids)

    def test_files_keep_their_mtime(self):
        (self.src / 'file').touch()
        os.utime(self.src / 'file', (1_000_000_000, 1_000_000_000))
        self.copy()
        self.assertEqual(os.stat(self.dst / 'file').st_mtime, 1_000_000_000)

    def test_sockets_and_fifos_are_skipped(self):
        os.mkfifo(self.src / 'fifo')
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.src / 'sock'))
        (self.src / 'file').touch()
        self.copy()
        self.assertEqual(os.listdir(self.dst), ['file'])
        self.assertEqual(len(self.warnings), 2)

    def test_symlink_in_target_is_not_followed(self):
        (self.src / 'dir').mkdir()
        (self.src / 'dir/file').touch()
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'file').touch()
        self.dst.mkdir()
        (self.dst / 'dir').symlink_to(outside)
        ids = self.id_map({}, {})
        self.installer.copy_ownership(self.src, self.dst, ids, ids)
        self.assertEqual(self.owners, {})


if __name__ == '__main__':
    unittest.main()
