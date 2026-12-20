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
# Coverage for T3871: the boot-time half of persistent interface naming -
# settling, renaming and boot ordering.
#
# The naming decision and hardware discovery both live in
# vyos.ifconfig.ifname_store and are covered by test_ifname_store.py.

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helper import prepare_module

_here = os.path.dirname(__file__)

resolver = prepare_module(
    os.path.join(_here, '../system/vyos-net-name-resolve.py'),
    'vyos_net_name_resolve')

_container_patcher = None
_lock_patcher = None
_lock_dir = None


def setUpModule():
    # main() deliberately short-circuits inside a container, and these tests
    # are routinely run from one (the VyOS build container). Pin the detection
    # off for the whole module so the naming pass under test actually runs -
    # TestMainInContainer patches it back on locally where that is the point.
    global _container_patcher
    _container_patcher = mock.patch.object(
        resolver, 'is_running_as_container', return_value=False)
    _container_patcher.start()
    # the pass takes the store lock, which lives under /run on a router
    global _lock_patcher, _lock_dir
    _lock_dir = tempfile.mkdtemp()
    _lock_patcher = mock.patch('vyos.ifconfig.ifname_store.lock_path',
                               Path(_lock_dir) / 'lock')
    _lock_patcher.start()


def tearDownModule():
    _container_patcher.stop()
    _lock_patcher.stop()
    shutil.rmtree(_lock_dir, ignore_errors=True)


def device(name, mac, path='', wireless=False):
    return {'name': name, 'mac': mac, 'path': path, 'wireless': wireless,
            'properties': {}}


class TestWaitForSettle(unittest.TestCase):
    """There is no specific MAC to wait for when naming hardware the store
    has never seen, so settling is detected as N consecutive identical
    discover_physical_interfaces() snapshots instead.
    """

    def test_returns_after_n_consecutive_stable_polls(self):
        one = [device('eth0', 'm0')]
        two = [device('eth0', 'm0'), device('eth1', 'm1')]
        snapshots = [one, two, two, two]
        with mock.patch.object(resolver, 'discover_devices',
                               side_effect=snapshots):
            result = resolver.wait_for_settle([], timeout=5, poll=0,
                                              stable_polls=3)
        self.assertEqual(resolver._snapshot(result),
                         {('eth0', 'm0'), ('eth1', 'm1')})

    def test_bounded_by_timeout_when_never_stable(self):
        counter = iter(range(1000))

        def ever_changing(*_a, **_kw):
            return [device('eth0', f'm{next(counter)}')]

        clock = iter([0, 0.1, 20, 20])
        with mock.patch.object(resolver, 'discover_devices',
                               side_effect=ever_changing), \
             mock.patch('time.monotonic', side_effect=lambda: next(clock)):
            result = resolver.wait_for_settle([], timeout=10, poll=0,
                                              stable_polls=3)
        # must return SOMETHING (the last snapshot seen), not hang or crash
        self.assertEqual(len(result), 1)

    def test_stable_polls_of_one_returns_on_initial_snapshot(self):
        initial = [device('eth0', 'm0')]
        with mock.patch.object(resolver, 'discover_devices') as m:
            result = resolver.wait_for_settle(initial, timeout=5, poll=0,
                                              stable_polls=1)
        m.assert_not_called()
        self.assertEqual(result, initial)


class TestSafeBulkRename(unittest.TestCase):
    """Only hardware the store has never seen should reach this on a settled
    system, but when it does the two-phase rename must report accurately: a
    phase-2 (scratch -> final target) failure must not be reported as a
    successful rename, and must not leave the interface down indefinitely
    under a name nothing else knows about.
    """

    def setUp(self):
        patcher = mock.patch.object(resolver, 'get_ifindex',
                                    side_effect=lambda name: name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_all_renames_succeed(self):
        with mock.patch.object(resolver, 'run', return_value=0):
            applied = resolver.safe_bulk_rename({'eth5': 'eth0'})
        self.assertEqual(applied, {'eth5': 'eth0'})

    def test_phase_two_failure_is_not_reported_as_applied(self):
        def fake_run(command, *_a, **_kw):
            return 1 if command == 'ip link set dev vyetheth5 name eth0' else 0

        with mock.patch.object(resolver, 'run', side_effect=fake_run):
            applied = resolver.safe_bulk_rename({'eth5': 'eth0'})

        self.assertNotIn('eth5', applied)

    def test_phase_two_failure_brings_scratch_name_back_up(self):
        calls = []

        def fake_run(command, *_a, **_kw):
            calls.append(command)
            return 1 if command == 'ip link set dev vyetheth5 name eth0' else 0

        with mock.patch.object(resolver, 'run', side_effect=fake_run):
            resolver.safe_bulk_rename({'eth5': 'eth0'})

        self.assertIn('ip link set dev vyetheth5 up', calls)
        self.assertNotIn('ip link set dev eth0 up', calls)

    def test_one_failure_does_not_affect_other_renames_in_the_batch(self):
        def fake_run(command, *_a, **_kw):
            return 1 if command == 'ip link set dev vyetheth5 name eth0' else 0

        with mock.patch.object(resolver, 'run', side_effect=fake_run):
            applied = resolver.safe_bulk_rename({'eth5': 'eth0',
                                                 'eth9': 'eth1'})

        self.assertNotIn('eth5', applied)
        self.assertEqual(applied.get('eth9'), 'eth1')


class TestRefuseRenamesInUse(unittest.TestCase):
    """A name the running system answers to must not move. The map is only
    free to change a name while nothing is using it, which at boot is every
    interface and afterwards is only a card which has just arrived.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _make(self, name, up=False, enslaved=False):
        path = os.path.join(self.tmp, name)
        os.mkdir(path)
        # IFF_UP is bit 0; 0x1002 is a down interface with IFF_BROADCAST
        with open(os.path.join(path, 'flags'), 'w') as f:
            f.write('0x1003\n' if up else '0x1002\n')
        if enslaved:
            master = os.path.join(self.tmp, f'{name}_master')
            os.mkdir(master)
            os.symlink(master, os.path.join(path, 'master'))

    def _split(self, plan):
        return resolver.refuse_renames_in_use(plan, self.tmp)

    def test_a_card_which_just_arrived_is_renamed(self):
        self._make('eth8')
        allowed, refused = self._split({'eth8': 'eth2'})
        self.assertEqual(allowed, {'eth8': 'eth2'})
        self.assertEqual(refused, {})

    def test_an_interface_carrying_traffic_is_left_alone(self):
        # what an edited map plus an unrelated hot-plug used to do: rename a
        # running port out from under the configuration still naming it
        self._make('eth1', up=True)
        allowed, refused = self._split({'eth1': 'eth23'})
        self.assertEqual(allowed, {})
        self.assertEqual(refused, {'eth1': 'eth23'})

    def test_a_bridge_member_is_left_alone(self):
        self._make('eth1', enslaved=True)
        allowed, refused = self._split({'eth1': 'eth23'})
        self.assertEqual(refused, {'eth1': 'eth23'})

    def test_one_refusal_does_not_hold_up_the_rest(self):
        self._make('eth1', up=True)
        self._make('eth8')
        allowed, refused = self._split({'eth1': 'eth23', 'eth8': 'eth2'})
        self.assertEqual(allowed, {'eth8': 'eth2'})
        self.assertEqual(refused, {'eth1': 'eth23'})


class TestStatusAdopted(unittest.TestCase):
    """A Hyper-V NIC re-created with a new MAC takes the vacant name. That is
    neither a card found in its recorded slot nor anything the slot says, so
    it is reported under its own key - vyos-router warns about it from there.
    """

    def test_an_adoption_is_reported_apart_from_slot_matches(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        status = os.path.join(tmp, 'status.json')
        store = {
            'version': 1,
            'hardware': {},
            'interfaces': {'eth3': 'ID_NET_NAME_MAC=enx000d3a47aa01'},
        }
        report = {'adopted': {'eth3': '00:0d:3a:47:aa:01'}}
        devices = [device('eth3', '00:0d:3a:47:aa:01')]
        devices[0]['properties'] = {'ID_NET_NAME_MAC': 'enx000d3a47aa01'}
        with mock.patch.object(resolver, 'status_file', Path(status)):
            resolver.write_status(store, devices, {}, report, True)
        with open(status) as f:
            data = json.load(f)
        self.assertEqual(data['adopted'], {'eth3': '00:0d:3a:47:aa:01'})
        self.assertEqual(data['matched_by_path'], {})
        self.assertIn('eth3', data['matched'])


class TestMainInContainer(unittest.TestCase):
    """A container owns no NIC: its interfaces are runtime-created veth pairs
    with no backing bus device in sysfs and a host-assigned MAC that changes
    on every start. There is nothing to name and nothing worth persisting.
    """

    def setUp(self):
        status_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, status_dir, ignore_errors=True)
        self._orig_status_file = resolver.status_file
        resolver.status_file = resolver.Path(status_dir) / 'status.json'
        self.addCleanup(setattr, resolver, 'status_file',
                        self._orig_status_file)

    def test_naming_pass_is_skipped_entirely(self):
        with mock.patch.object(resolver, 'is_running_as_container',
                               return_value=True), \
             mock.patch.object(resolver, 'load_store') as load, \
             mock.patch.object(resolver, 'discover_devices') as discover, \
             mock.patch.object(resolver, 'save_store') as save, \
             mock.patch.object(resolver, 'run') as run:
            resolver.main()

        load.assert_not_called()
        discover.assert_not_called()
        save.assert_not_called()
        run.assert_not_called()
        self.assertFalse(resolver.status_file.exists())


class TestHotplugPass(unittest.TestCase):
    """A pass for hardware added to a running system hands no vacant name
    over: the configuration under it would not be applied until the next boot.
    """

    def _unit(self, name):
        with open(os.path.join(_here, '../systemd', name)) as f:
            return f.read()

    def test_only_the_hotplug_unit_says_so(self):
        self.assertIn('vyos-net-name-resolve.py --hotplug\n',
                      self._unit('vyos-net-name-resolve-hotplug.service'))
        exec_start = [line for line in
                      self._unit('vyos-net-name-resolve.service').splitlines()
                      if line.startswith('ExecStart=')]
        self.assertEqual(len(exec_start), 1)
        self.assertNotIn('--hotplug', exec_start[0])

    def _main(self, hotplug):
        status_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, status_dir, ignore_errors=True)
        store = {'interfaces': {}, 'hardware': {}}
        with mock.patch.object(resolver, 'is_running_as_container',
                               return_value=False), \
             mock.patch.object(resolver, 'status_file',
                               resolver.Path(status_dir) / 'status.json'), \
             mock.patch.object(resolver, 'load_store', return_value=store), \
             mock.patch.object(resolver, 'wait_for_hardware',
                               return_value=([], set())), \
             mock.patch.object(resolver, 'wait_for_settle', return_value=[]), \
             mock.patch.object(resolver, 'resolve',
                               return_value=({}, store, {})) as resolve, \
             mock.patch.object(resolver, 'save_store', return_value=False):
            resolver.main(hotplug=hotplug)
        return resolve.call_args

    def test_the_flag_is_read_from_the_command_line(self):
        self.assertTrue(resolver.hotplug_requested(['--hotplug']))
        self.assertFalse(resolver.hotplug_requested([]))

    def test_a_hotplug_pass_keeps_the_boot_adoption_on_record(self):
        # the boot pass gave eth2 to a new NIC; a later VF re-add starts a
        # hotplug pass, which must neither forget nor repeat that
        status_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, status_dir, ignore_errors=True)
        status = resolver.Path(status_dir) / 'status.json'
        status.write_text(json.dumps({'adopted': {'eth2': '60:45:bd:00:00:01',
                                                  'eth3': '60:45:bd:00:00:02'}}))
        store = {'interfaces': {'eth2': 'ID_NET_NAME_MAC=enx6045bd000001',
                                'eth3': 'ID_NET_NAME_MAC=enx6045bd000002'},
                 'hardware': {'eth2': '60:45:bd:00:00:01',
                              'eth3': '60:45:bd:00:00:09'}}
        with mock.patch.object(resolver, 'is_running_as_container',
                               return_value=False), \
             mock.patch.object(resolver, 'status_file', status), \
             mock.patch.object(resolver, 'load_store', return_value=store), \
             mock.patch.object(resolver, 'wait_for_hardware',
                               return_value=([], set())), \
             mock.patch.object(resolver, 'wait_for_settle', return_value=[]), \
             mock.patch.object(resolver, 'resolve',
                               return_value=({}, store, {})), \
             mock.patch.object(resolver, 'save_store', return_value=False), \
             mock.patch.object(resolver.logger, 'warning') as warning:
            resolver.main(hotplug=True)
        # eth3's NIC changed since: that record no longer holds
        self.assertEqual(json.loads(status.read_text())['adopted'],
                         {'eth2': '60:45:bd:00:00:01'})
        self.assertFalse(any('had no NIC this boot' in str(c)
                             for c in warning.call_args_list))

    def test_the_boot_pass_reports_only_its_own_adoptions(self):
        # a status left from an earlier pass is not carried by a boot pass
        status_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, status_dir, ignore_errors=True)
        status = resolver.Path(status_dir) / 'status.json'
        status.write_text(json.dumps({'adopted': {'eth2': '60:45:bd:00:00:01'}}))
        store = {'interfaces': {'eth2': 'ID_NET_NAME_MAC=enx6045bd000001'},
                 'hardware': {'eth2': '60:45:bd:00:00:01'}, 'hyperv': ['eth2']}
        with mock.patch.object(resolver, 'is_running_as_container',
                               return_value=False), \
             mock.patch.object(resolver, 'status_file', status), \
             mock.patch.object(resolver, 'load_store', return_value=store), \
             mock.patch.object(resolver, 'wait_for_hardware',
                               return_value=([], set())), \
             mock.patch.object(resolver, 'wait_for_settle', return_value=[]), \
             mock.patch.object(resolver, 'resolve',
                               return_value=({}, store, {})), \
             mock.patch.object(resolver, 'save_store', return_value=False):
            resolver.main(hotplug=False)
        self.assertEqual(json.loads(status.read_text())['adopted'], {})

    def _unrecorded_map_logs(self, present):
        store = {'interfaces': {'eth0': 'ID_NET_NAME_MAC=enx000d3a000001'},
                 'hardware': {'eth0': '00:0d:3a:00:00:01'}}
        devices = [{'properties': {'ID_NET_NAME_MAC': 'enx000d3a000001'},
                    'mac': '00:0d:3a:00:00:01', 'name': 'eth0'}] if present else []
        status_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, status_dir, ignore_errors=True)
        with mock.patch.object(resolver, 'is_running_as_container',
                               return_value=False), \
             mock.patch.object(resolver, 'status_file',
                               resolver.Path(status_dir) / 'status.json'), \
             mock.patch.object(resolver, 'load_store', return_value=store), \
             mock.patch.object(resolver, 'wait_for_hardware',
                               return_value=(devices, set())), \
             mock.patch.object(resolver, 'wait_for_settle',
                               return_value=devices), \
             mock.patch.object(resolver, 'resolve',
                               return_value=({}, store, {})), \
             mock.patch.object(resolver, 'save_store', return_value=False), \
             mock.patch.object(resolver.logger, 'info') as info:
            resolver.main(hotplug=False)
        return any('does not say which interfaces' in str(c)
                   for c in info.call_args_list)

    def test_an_unrecorded_map_is_mentioned_only_when_a_name_is_vacant(self):
        # a fresh Azure deployment: cloud-init wrote the map, every NIC is
        # there - nothing is held back, so nothing is said (5479.0.9 G1)
        self.assertFalse(self._unrecorded_map_logs(present=True))
        self.assertTrue(self._unrecorded_map_logs(present=False))

    def test_the_boot_pass_may_adopt(self):
        self.assertTrue(self._main(False).kwargs['adopt'])

    def test_the_hotplug_pass_does_not(self):
        self.assertFalse(self._main(True).kwargs['adopt'])


class TestPendingRename(unittest.TestCase):
    """T9630: an operator's rename is carried out at the next boot, where the
    configuration is renamed with it. A pass on the running system must not
    rename the interface from under the configuration still using it - that
    the pass leaves it alone is covered by a smoketest.
    """

    store = {'interfaces': {'eth23': 'ID_PATH=pci-0000:00:13.0'},
             'hardware': {}, 'pending': {'eth1': 'eth23'}}

    def test_the_rename_is_held(self):
        allowed, held = resolver.hold_pending_renames(
            {'eth1': 'eth23', 'eth5': 'eth6'}, self.store)
        self.assertEqual(allowed, {'eth5': 'eth6'})
        self.assertEqual(held, {'eth1': 'eth23'})

    def test_both_halves_of_a_swap_are_held(self):
        store = {**self.store, 'pending': {'eth1': 'eth2', 'eth2': 'eth1'}}
        allowed, held = resolver.hold_pending_renames(
            {'eth1': 'eth2', 'eth2': 'eth1'}, store)
        self.assertEqual(allowed, {})
        self.assertEqual(held, {'eth1': 'eth2', 'eth2': 'eth1'})

    def test_a_rename_a_boot_carried_out_is_not_held(self):
        # the interface carries its new name already
        store = {**self.store, 'renamed': {'eth1': 'eth23'}}
        allowed, held = resolver.hold_pending_renames(
            {'eth8': 'eth23'}, store)
        self.assertEqual(allowed, {'eth8': 'eth23'})
        self.assertEqual(held, {})

    def test_a_rename_back_is_held_until_the_boot(self):
        store = {**self.store, 'pending': {},
                 'interfaces': {'eth1': 'ID_PATH=pci-0000:00:13.0'},
                 'returning': {'eth23': 'eth1'}}
        allowed, held = resolver.hold_pending_renames({'eth23': 'eth1'}, store)
        self.assertEqual((allowed, held), ({}, {'eth23': 'eth1'}))

    def _bulk(self, plan, store, fail):
        """Renames the plan with the final renames in fail failing, then
        whatever the boot rolls back. Returns (applied, interface names)."""
        names = {old: old for old in plan}
        commands = []

        def fake_run(command, *_a, **_kw):
            commands.append(command)
            parts = command.split()
            if parts[-2] != 'name':
                return 0
            old, new = parts[4], parts[-1]
            if (old, new) in fail:
                fail.discard((old, new))
                return 1
            for hw, name in names.items():
                if name == old:
                    names[hw] = new
            return 0

        def ifindex(name):
            # stays with the port whatever it is called
            return next(hw for hw, n in names.items() if n == name)

        with mock.patch.object(resolver, 'run', side_effect=fake_run), \
             mock.patch.object(resolver, 'get_ifindex', side_effect=ifindex):
            stranded = {}
            applied = resolver.safe_bulk_rename(plan, stranded)
            resolver.undo_partial_renames(plan, store, applied, stranded)
        return applied, names

    def test_a_swap_half_done_is_rolled_back(self):
        store = {'interfaces': {}, 'hardware': {},
                 'pending': {'eth1': 'eth2', 'eth2': 'eth1'}}
        plan = {'eth1': 'eth2', 'eth2': 'eth1', 'eth5': 'eth6'}
        applied, names = self._bulk(plan, store, {('vyetheth1', 'eth2')})
        # each port is back under its own name, the unrelated one is done
        self.assertEqual(names, {'eth1': 'eth1', 'eth2': 'eth2',
                                 'eth5': 'eth6'})
        self.assertEqual(applied, {'eth5': 'eth6'})

    def test_a_whole_swap_is_kept(self):
        store = {'interfaces': {}, 'hardware': {},
                 'pending': {'eth1': 'eth2', 'eth2': 'eth1'}}
        applied, names = self._bulk({'eth1': 'eth2', 'eth2': 'eth1'}, store,
                                    set())
        self.assertEqual(names, {'eth1': 'eth2', 'eth2': 'eth1'})
        self.assertEqual(applied, {'eth1': 'eth2', 'eth2': 'eth1'})

    def _marked(self, pending, report, plan, applied, renamed=None):
        store = {'interfaces': {}, 'hardware': {}, 'pending': pending}
        if renamed:
            store['renamed'] = renamed
        resolver.mark_renamed(store, report, set(plan.values()), applied)
        return store.get('renamed', {})

    def test_the_boot_records_what_it_renamed(self):
        # eth23: renamed here; eth24: udev had named it already; eth25: its
        # hardware is absent; eth26: refused or failed, so not renamed
        renamed = self._marked(
            {'eth1': 'eth23', 'eth2': 'eth24', 'eth3': 'eth25',
             'eth4': 'eth26'},
            {'matched': {'eth23': 'm1', 'eth24': 'm2', 'eth26': 'm4'}},
            {'eth1': 'eth23', 'eth4': 'eth26'}, {'eth1': 'eth23'})
        self.assertEqual(renamed, {'eth1': 'eth23', 'eth2': 'eth24',
                                   'eth3': 'eth25'})

    def test_half_a_swap_which_failed_is_not_recorded(self):
        renamed = self._marked(
            {'eth1': 'eth2', 'eth2': 'eth1'},
            {'matched': {'eth1': 'm2', 'eth2': 'm1'}},
            {'eth1': 'eth2', 'eth2': 'eth1'}, {'eth2': 'eth1'})
        self.assertEqual(renamed, {'eth2': 'eth1'})

    def test_an_earlier_record_is_kept(self):
        renamed = self._marked({'eth1': 'eth23'}, {'matched': {'eth23': 'm'}},
                               {}, {}, renamed={'eth1': 'eth23'})
        self.assertEqual(renamed, {'eth1': 'eth23'})

    def test_nothing_is_held_without_a_rename(self):
        allowed, held = resolver.hold_pending_renames(
            {'eth5': 'eth6'}, {'interfaces': {}, 'hardware': {}})
        self.assertEqual(allowed, {'eth5': 'eth6'})
        self.assertEqual(held, {})


class TestBootOrdering(unittest.TestCase):
    """The store lives in the config directory, which does not exist until
    vyos-router mounts (and, for an encrypted config volume, decrypts) it. So
    the pass must be started explicitly from inside vyos-router after that
    point, and must not be reintroduced as an independently-scheduled unit
    ordered before it.
    """

    def setUp(self):
        path = os.path.join(_here, '../init/vyos-router')
        with open(path) as f:
            self.lines = f.readlines()

    def _first_index(self, needle):
        for i, line in enumerate(self.lines):
            if needle in line:
                return i
        self.fail(f"'{needle}' not found in src/init/vyos-router")

    def test_resolver_runs_after_migrate_and_before_config_apply(self):
        # search for call SITES, not the function definitions further up
        migrate = self._first_index('migrate_bootfile || overall_status=1')
        resolve = self._first_index(
            'systemctl start vyos-net-name-resolve.service')
        update_iface = self._first_index(
            'update_interface_config || overall_status=1')
        load_boot = self._first_index('disabled configure || load_bootfile')

        self.assertLess(migrate, resolve,
                        'resolver must run after config.boot is current')
        self.assertLess(resolve, update_iface,
                        'resolver must write the store before the rescan reads it')
        self.assertLess(resolve, load_boot,
                        'resolver must run before the CLI config is applied')

    def test_service_unit_not_independently_ordered_before_vyos_router(self):
        path = os.path.join(_here, '../systemd/vyos-net-name-resolve.service')
        with open(path) as f:
            unit = f.read()
        self.assertNotIn('Before=vyos-router.service', unit)
        self.assertNotIn('Before=network-pre.target', unit)
        self.assertNotIn('WantedBy=', unit)


if __name__ == '__main__':
    unittest.main()
