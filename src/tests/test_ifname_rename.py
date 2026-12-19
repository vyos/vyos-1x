# Copyright (C) VyOS Inc.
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
# Coverage for T9630: carrying an interface rename into the configuration -
# the interface's own node and every reference to it - and the boot step
# which does so before the configuration is loaded.

import contextlib
import copy
import io
import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helper import prepare_module

from vyos.configtree import ConfigTree
from vyos.configtree import ConfigTreeError
from vyos.ifconfig.ifname_rename import blocked_renames
from vyos.ifconfig.ifname_rename import rename_in_config

_here = os.path.dirname(__file__)

# what a node takes is read from its CLI template, as on a router - these are
# the ones the build generates ahead of the tests
TEMPLATES = os.path.abspath(os.path.join(_here, '../../templates-cfg'))

CONFIG = """container {
    name eth1 {
        image "busybox"
    }
}
firewall {
    ipv4 {
        forward {
            filter {
                rule 10 {
                    action "accept"
                    inbound-interface {
                        name "!eth1"
                    }
                }
                rule 20 {
                    action "accept"
                    inbound-interface {
                        name "eth1*"
                    }
                }
            }
        }
    }
}
interfaces {
    bonding bond0 {
        member {
            interface "eth1"
            interface "eth3"
        }
    }
    ethernet eth1 {
        address "192.0.2.1/24"
        description "eth1"
        vif 10 {
            address "198.51.100.1/24"
        }
    }
    ethernet eth2 {
        address "192.0.2.2/24"
    }
    ethernet eth3 {
    }
    pseudo-ethernet peth0 {
        source-interface "eth1"
    }
}
policy {
    route-map eth1 {
        rule 10 {
            action "permit"
        }
    }
}
protocols {
    ospf {
        interface eth1 {
            passive
        }
        interface eth1.10 {
        }
        interface eth2 {
        }
        interface eth11 {
        }
    }
}
system {
    login {
        user eth1 {
            full-name "eth1"
        }
    }
    sysctl {
        parameter net.ipv4.conf.all.forwarding {
            value "1"
        }
        parameter net.ipv4.conf.eth1.tag {
            value "1"
        }
        parameter net.ipv4.conf.eth11.tag {
            value "11"
        }
        parameter net.ipv4.conf.eth2.tag {
            value "2"
        }
        parameter net.ipv6.conf.eth1/10.forwarding {
            value "0"
        }
    }
}
"""


def setUpModule():
    if not os.path.isdir(TEMPLATES):
        raise RuntimeError(f'{TEMPLATES} is missing - run '
                           '"make interface_definitions" first')


def rename(config, renames):
    return rename_in_config(config, renames, TEMPLATES)


class TestRenameInConfig(unittest.TestCase):
    def setUp(self):
        self.config = ConfigTree(CONFIG)

    def _value(self, *path):
        return self.config.return_value(list(path))

    def test_the_node_and_everything_under_it_moves(self):
        rename(self.config, {'eth1': 'eth23'})
        self.assertFalse(self.config.exists(['interfaces', 'ethernet', 'eth1']))
        self.assertEqual(
            self._value('interfaces', 'ethernet', 'eth23', 'address'),
            '192.0.2.1/24')
        self.assertEqual(
            self._value('interfaces', 'ethernet', 'eth23', 'vif', '10',
                        'address'), '198.51.100.1/24')

    def test_references_follow(self):
        changes, conflicts = rename(self.config, {'eth1': 'eth23'})
        self.assertEqual(conflicts, [])
        self.assertEqual(
            self._value('interfaces', 'pseudo-ethernet', 'peth0',
                        'source-interface'), 'eth23')
        self.assertEqual(
            self.config.return_values(
                ['interfaces', 'bonding', 'bond0', 'member', 'interface']),
            ['eth23', 'eth3'])
        self.assertEqual(
            sorted(self.config.list_nodes(['protocols', 'ospf', 'interface'])),
            ['eth11', 'eth2', 'eth23', 'eth23.10'])
        self.assertEqual(
            self._value('firewall', 'ipv4', 'forward', 'filter', 'rule', '10',
                        'inbound-interface', 'name'), '!eth23')
        self.assertIn('interfaces pseudo-ethernet peth0 source-interface '
                      'eth1 -> eth23', changes)

    def test_what_only_resembles_a_reference_is_left(self):
        rename(self.config, {'eth1': 'eth23'})
        # free text, a wildcard, and a longer name sharing the prefix
        self.assertEqual(
            self._value('interfaces', 'ethernet', 'eth23', 'description'),
            'eth1')
        self.assertEqual(
            self._value('firewall', 'ipv4', 'forward', 'filter', 'rule', '20',
                        'inbound-interface', 'name'), 'eth1*')
        self.assertTrue(
            self.config.exists(['protocols', 'ospf', 'interface', 'eth11']))

    def test_names_of_other_things_are_left(self):
        # a container, a route-map or a user called eth1 is not the interface
        rename(self.config, {'eth1': 'eth23'})
        for path in (['container', 'name', 'eth1'],
                     ['policy', 'route-map', 'eth1'],
                     ['system', 'login', 'user', 'eth1']):
            with self.subTest(path=path):
                self.assertTrue(self.config.exists(path))
        self.assertEqual(self._value('system', 'login', 'user', 'eth1',
                                     'full-name'), 'eth1')

    def test_comments_are_kept(self):
        config = ConfigTree('interfaces {\n'
                            '    bonding bond0 {\n'
                            '        member {\n'
                            '            /* uplinks */\n'
                            '            interface "eth1"\n'
                            '            interface "eth2"\n'
                            '        }\n'
                            '    }\n'
                            '    /* the uplink */\n'
                            '    ethernet eth1 {\n'
                            '    }\n'
                            '    ethernet eth2 {\n'
                            '    }\n'
                            '    pseudo-ethernet peth0 {\n'
                            '        /* parent */\n'
                            '        source-interface "eth1"\n'
                            '    }\n'
                            '}\n')
        rename(config, {'eth1': 'eth2', 'eth2': 'eth1'})
        self.assertEqual(config.return_values(
            ['interfaces', 'bonding', 'bond0', 'member', 'interface']),
            ['eth2', 'eth1'])
        text = config.to_string()
        for comment in ('uplinks', 'the uplink', 'parent'):
            with self.subTest(comment=comment):
                self.assertIn(f'/* {comment} */', text)
        self.assertNotIn('vyos-rename-', text)
        self.assertIn('/* parent */\n        source-interface "eth2"', text)

    def test_a_value_taken_in_the_same_list_is_reported(self):
        config = ConfigTree('interfaces {\n    bonding bond0 {\n'
                            '        member {\n'
                            '            interface "eth1"\n'
                            '            interface "eth23"\n'
                            '        }\n    }\n}\n')
        _, conflicts = rename(config, {'eth1': 'eth23'})
        self.assertEqual(conflicts, ["interfaces bonding bond0 member "
                                     "interface eth1: 'eth23' exists already"])

    def _sysctl(self):
        return sorted(self.config.list_nodes(['system', 'sysctl',
                                              'parameter']))

    def test_sysctl_parameters_follow(self):
        changes, _ = rename(self.config, {'eth1': 'eth23'})
        self.assertEqual(self._sysctl(), [
            'net.ipv4.conf.all.forwarding', 'net.ipv4.conf.eth11.tag',
            'net.ipv4.conf.eth2.tag', 'net.ipv4.conf.eth23.tag',
            'net.ipv6.conf.eth23/10.forwarding'])
        self.assertEqual(self._value('system', 'sysctl', 'parameter',
                                     'net.ipv4.conf.eth23.tag', 'value'), '1')
        self.assertIn('system sysctl parameter net.ipv4.conf.eth1.tag -> '
                      'net.ipv4.conf.eth23.tag', changes)

    def test_sysctl_parameters_swap(self):
        rename(self.config, {'eth1': 'eth2', 'eth2': 'eth1'})
        for ifname, value in (('eth1', '2'), ('eth2', '1')):
            with self.subTest(ifname=ifname):
                self.assertEqual(self._value(
                    'system', 'sysctl', 'parameter',
                    f'net.ipv4.conf.{ifname}.tag', 'value'), value)

    def test_a_sysctl_parameter_in_the_way_is_reported(self):
        _, conflicts = rename(self.config, {'eth1': 'eth11'})
        self.assertIn("system sysctl parameter net.ipv4.conf.eth1.tag: "
                      "'net.ipv4.conf.eth11.tag' exists already", conflicts)
        self.assertEqual(self._value('system', 'sysctl', 'parameter',
                                     'net.ipv4.conf.eth11.tag', 'value'),
                         '11')

    def test_without_templates_only_what_needs_none_moves(self):
        changes, _ = rename_in_config(self.config, {'eth1': 'eth23'},
                                      '/nonexistent')
        # sysctl keys are not marked in a template, so they still follow
        self.assertEqual(sorted(changes), [
            'interfaces ethernet eth1 -> eth23',
            'system sysctl parameter net.ipv4.conf.eth1.tag -> '
            'net.ipv4.conf.eth23.tag',
            'system sysctl parameter net.ipv6.conf.eth1/10.forwarding -> '
            'net.ipv6.conf.eth23/10.forwarding'])

    def test_a_swap(self):
        rename(self.config, {'eth1': 'eth2', 'eth2': 'eth1'})
        self.assertEqual(
            self._value('interfaces', 'ethernet', 'eth2', 'address'),
            '192.0.2.1/24')
        self.assertEqual(
            self._value('interfaces', 'ethernet', 'eth1', 'address'),
            '192.0.2.2/24')
        self.assertTrue(self.config.exists(
            ['protocols', 'ospf', 'interface', 'eth2', 'passive']))
        self.assertFalse(self.config.exists(
            ['protocols', 'ospf', 'interface', 'eth1', 'passive']))

    def test_a_name_still_configured_is_not_taken(self):
        self.assertEqual(blocked_renames(self.config, {'eth1': 'eth2'}),
                         {'eth1': 'eth2'})
        self.assertEqual(rename(self.config, {'eth1': 'eth2'}), ([], []))
        # nothing moved, references included
        self.assertEqual(self.config.to_string(), ConfigTree(CONFIG).to_string())

    def test_a_reference_in_the_way_is_reported(self):
        # a stale 'protocols ospf interface eth11' must neither be merged
        # into nor taken over silently
        changes, conflicts = rename(self.config, {'eth1': 'eth11'})
        self.assertIn('interfaces ethernet eth1 -> eth11', changes)
        self.assertEqual(conflicts,
                         ["protocols ospf interface eth1: 'eth11' exists "
                          'already',
                          'system sysctl parameter net.ipv4.conf.eth1.tag: '
                          "'net.ipv4.conf.eth11.tag' exists already"])
        self.assertTrue(self.config.exists(
            ['protocols', 'ospf', 'interface', 'eth1', 'passive']))
        self.assertFalse(self.config.exists(
            ['protocols', 'ospf', 'interface', 'eth11', 'passive']))

    def test_blocking_cascades(self):
        # eth3 stays put because eth2 does, so eth1 cannot take eth3 either
        self.assertEqual(
            blocked_renames(self.config, {'eth3': 'eth2', 'eth1': 'eth3'}),
            {'eth3': 'eth2', 'eth1': 'eth3'})

    def test_an_unconfigured_interface_is_still_referenced(self):
        config = ConfigTree('interfaces {\n    pseudo-ethernet peth0 {\n'
                            '        source-interface "eth1"\n    }\n}\n')
        changes, _ = rename(config, {'eth1': 'eth23'})
        self.assertEqual(len(changes), 1)

    def test_nothing_to_do(self):
        self.assertEqual(rename(self.config, {}), ([], []))
        self.assertEqual(self.config.to_string(), ConfigTree(CONFIG).to_string())


class TestBootRescan(unittest.TestCase):
    """The boot carries the renames it gave the interfaces into the
    configuration before anything else touches it, and only then drops
    them from the record."""

    def setUp(self):
        # the helper opens its log file on import
        with mock.patch('logging.FileHandler',
                        return_value=logging.NullHandler()):
            self.rescan = prepare_module(
                os.path.join(_here, '../helpers/vyos-interface-rescan.py'),
                'vyos_interface_rescan')
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.config_path = d / 'config.boot'
        self.config_path.write_text(CONFIG)
        # no interface present, so the rescan adds no node of its own
        self.sys_class_net = d / 'net'
        self.sys_class_net.mkdir()
        for target, value in (('vyos.ifconfig.ifname_store.lock_path',
                               d / 'lock'),
                              ('vyos.ifconfig.ifname_rename.TEMPLATES',
                               TEMPLATES),
                              (f'{self.rescan.__name__}.boot_config',
                               str(self.config_path))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def booted(renames):
        """A store as the boot naming pass left it, having renamed these"""
        return {'interfaces': {n: f'ID_PATH={n}' for n in renames.values()},
                'hardware': {}, 'pending': dict(renames),
                'renamed': dict(renames)}

    def _run(self, store, saved=True):
        """Returns every store saved, as it was at the time"""
        stores = []

        def save(s, *_a, **_kw):
            stores.append(copy.deepcopy(s))
            return saved

        with mock.patch.object(self.rescan, 'load_store',
                               return_value=copy.deepcopy(store)), \
             mock.patch.object(self.rescan, 'save_store', side_effect=save), \
             mock.patch.object(self.rescan.logger, 'error') as self.errors:
            self.rescan.interface_rescan(str(self.config_path),
                                         str(self.sys_class_net))
        return stores, ConfigTree(self.config_path.read_text())

    def _address(self, config, ifname):
        return config.return_value(['interfaces', 'ethernet', ifname,
                                    'address'])

    def _errors(self):
        return ' '.join(str(c) for c in self.errors.call_args_list)

    def test_the_rename_is_applied_and_cleared(self):
        stores, config = self._run(self.booted({'eth1': 'eth23'}))
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth23',
                                       'address']))
        self.assertFalse(config.exists(['interfaces', 'ethernet', 'eth1']))
        for field in ('pending', 'renamed', 'renamed_config'):
            self.assertNotIn(field, stores[-1])
        self.assertEqual(stores[-1]['interfaces'], {'eth23': 'ID_PATH=eth23'})

    def test_a_rename_the_boot_did_not_carry_out_waits(self):
        # the interface still has its old name, and so does its configuration
        store = self.booted({'eth1': 'eth23'})
        del store['renamed']
        stores, config = self._run(store)
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth1']))
        self.assertEqual(stores, [])

    def test_a_swap_is_not_undone_by_a_boot_cut_short(self):
        store = self.booted({'eth1': 'eth2', 'eth2': 'eth1'})
        stores, config = self._run(store)
        self.assertEqual(self._address(config, 'eth2'), '192.0.2.1/24')
        self.assertEqual(self._address(config, 'eth1'), '192.0.2.2/24')
        first = self.config_path.read_text()

        # the boot stopped after the configuration was written, before the
        # record was cleared: what is on disk is the first store saved
        interrupted = stores[0]
        self.assertEqual(interrupted['pending'], store['pending'])
        self.assertIn('renamed_config', interrupted)
        stores, _ = self._run(interrupted)
        self.assertEqual(self.config_path.read_text(), first)
        self.assertNotIn('pending', stores[-1])

    def test_a_record_written_before_the_configuration_is_applied(self):
        # cut short before the configuration was written: the digest does
        # not match, so the rename is carried out
        store = {**self.booted({'eth1': 'eth23'}),
                 'renamed_config': {'digest': 'stale', 'applied': {}}}
        _, config = self._run(store)
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth23']))

    def test_a_rename_blocked_by_the_configuration_stays_on_record(self):
        # eth2 is still configured for another interface: eth1 keeps its
        # configuration, and the rename waits for the operator to resolve it
        store = self.booted({'eth1': 'eth2'})
        stores, config = self._run(store)
        self.assertEqual(self._address(config, 'eth1'), '192.0.2.1/24')
        self.assertEqual(self._address(config, 'eth2'), '192.0.2.2/24')
        self.assertEqual(stores[-1]['pending'], {'eth1': 'eth2'})
        self.assertEqual(stores[-1]['renamed'], {'eth1': 'eth2'})
        self.assertIn("'eth1' was renamed to 'eth2'", self._errors())

        # retried on every boot, until the other node is gone
        stores, _ = self._run(stores[-1])
        self.assertEqual(stores[-1]['pending'], {'eth1': 'eth2'})
        config.delete(['interfaces', 'ethernet', 'eth2'])
        self.config_path.write_text(config.to_string())
        stores, config = self._run(stores[-1])
        self.assertEqual(self._address(config, 'eth2'), '192.0.2.1/24')
        self.assertNotIn('pending', stores[-1])
        self.assertNotIn('renamed', stores[-1])

    def test_a_boot_cut_short_still_keeps_a_blocked_rename(self):
        store = self.booted({'eth1': 'eth2', 'eth3': 'eth24'})
        stores, _ = self._run(store)
        interrupted = next(s for s in stores if 'renamed_config' in s)
        stores, _ = self._run(interrupted)
        self.assertEqual(stores[-1]['pending'], {'eth1': 'eth2'})

    def test_a_rename_the_record_does_not_hold_is_carried_out(self):
        store = self.booted({'eth1': 'eth2', 'eth2': 'eth1'})
        stores, _ = self._run(store)
        interrupted = stores[0]
        # renamed by this boot after the record was written
        interrupted['interfaces']['eth23'] = 'ID_PATH=eth23'
        interrupted['pending']['eth3'] = 'eth23'
        interrupted['renamed']['eth3'] = 'eth23'
        stores, config = self._run(interrupted)
        # the swap stays, the new one is done
        self.assertEqual(self._address(config, 'eth2'), '192.0.2.1/24')
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth23']))
        self.assertFalse(config.exists(['interfaces', 'ethernet', 'eth3']))
        self.assertNotIn('pending', stores[-1])

    def test_another_boot_file_is_left_alone(self):
        other = self.config_path.parent / 'other.boot'
        other.write_text(CONFIG)
        store = self.booted({'eth1': 'eth23'})
        with mock.patch.object(self.rescan, 'load_store',
                               return_value=copy.deepcopy(store)), \
             mock.patch.object(self.rescan, 'save_store') as save:
            self.rescan.interface_rescan(str(other), str(self.sys_class_net))
        self.assertEqual(other.read_text(), CONFIG)
        save.assert_not_called()

    def test_a_reference_in_the_way_is_logged(self):
        # 'protocols ospf interface eth11' exists already
        _, config = self._run(self.booted({'eth1': 'eth11'}))
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth11']))
        self.assertIn('protocols ospf interface eth1', self._errors())

    def test_the_configuration_is_replaced_keeping_its_mode(self):
        os.chmod(self.config_path, 0o660)
        self._run(self.booted({'eth1': 'eth23'}))
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o660)
        # nothing left behind in the directory
        self.assertEqual(sorted(p.name for p in self.config_path.parent
                                .iterdir() if p.name.startswith('.')), [])

    def test_without_a_rename_the_store_is_not_written(self):
        stores, _ = self._run({'interfaces': {}, 'hardware': {}})
        self.assertEqual(stores, [])

    def test_an_interface_present_without_a_node_is_added(self):
        (self.sys_class_net / 'eth7').mkdir()
        _, config = self._run({'interfaces': {'eth7': 'ID_PATH=y'},
                               'hardware': {}})
        self.assertTrue(config.exists(['interfaces', 'ethernet', 'eth7']))


class TestRenameCommand(unittest.TestCase):
    """What the op-mode command refuses, and what it tells the operator"""

    store = {'version': 1,
             'interfaces': {'eth1': 'ID_PATH=a', 'eth2': 'ID_PATH=b',
                            'eth9': 'ID_PATH=c'},
             'hardware': {}}

    def setUp(self):
        self.cmd = prepare_module(
            os.path.join(_here, '../op_mode/interfaces_rename.py'),
            'interfaces_rename')
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        patcher = mock.patch('vyos.ifconfig.ifname_store.lock_path',
                             d / 'lock')
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, old, new, stores, config=CONFIG, answer=True):
        """config=None: the saved configuration can not be read"""
        def saved(text):
            if text is None:
                raise ConfigTreeError('missing')
            return ConfigTree(text)

        out, err = io.StringIO(), io.StringIO()
        P = 'vyos.ifconfig.ifname_store.'
        with mock.patch(P + 'load_store', side_effect=stores), \
             mock.patch(P + 'save_store', return_value=True) as save, \
             mock.patch(P + 'sync_link_files') as sync, \
             mock.patch(P + 'discover_devices', return_value=[]), \
             mock.patch('vyos.ifconfig.ifname_rename.TEMPLATES', TEMPLATES), \
             mock.patch.object(self.cmd, 'confirmed', return_value=answer), \
             mock.patch('vyos.utils.config.get_saved_config_tree',
                        side_effect=lambda: saved(config)), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.cmd.rename_interface(old, new, assume_yes=False)
        self.save, self.sync = save, sync
        return rc, out.getvalue() + err.getvalue()

    def test_a_rename_is_stored_holding_the_running_names(self):
        rc, out = self._run('eth1', 'eth23', [self.store, self.store])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.save.call_args.args[0]['pending'],
                         {'eth1': 'eth23'})
        self.assertTrue(self.sync.call_args.kwargs['hold_pending'])
        self.assertIn('interfaces ethernet eth1 -> eth23', out)
        self.assertIn('Reboot', out)

    def test_a_name_the_saved_configuration_uses_is_refused(self):
        # eth3 is configured, but not in the map: renaming eth1 there would
        # merge two interfaces' configuration
        rc, out = self._run('eth1', 'eth3', [self.store])
        self.assertEqual(rc, 1)
        self.assertIn("still has 'eth3'", out)
        self.save.assert_not_called()

    def test_a_map_changed_while_asking_is_not_saved(self):
        changed = {**self.store, 'interfaces': {**self.store['interfaces'],
                                                'eth4': 'ID_PATH=d'}}
        rc, out = self._run('eth1', 'eth23', [self.store, changed])
        self.assertEqual(rc, 1)
        self.assertIn('run the command again', out)
        self.save.assert_not_called()

    def test_a_vlan_name_too_long_is_refused(self):
        config = ('interfaces {\n    ethernet eth1 {\n'
                  '        vif-s 4094 {\n            vif-c 4094 {\n'
                  '            }\n        }\n    }\n}\n')
        rc, out = self._run('eth1', 'eth9999999', [self.store], config)
        self.assertEqual(rc, 1)
        self.assertIn("'eth9999999.4094.4094' would be longer", out)
        rc, out = self._run('eth1', 'eth99', [self.store, self.store],
                            config)
        self.assertEqual(rc, 0, out)
        # no VLAN, no limit beyond the name itself
        rc, out = self._run('eth1', 'eth9999999', [self.store, self.store])
        self.assertEqual(rc, 0, out)

    def test_a_record_the_configuration_holds_is_settled_first(self):
        # the boot renamed eth1 to eth23 and the configuration with it, but
        # was cut short before clearing the record
        from vyos.ifconfig.ifname_store import config_digest
        # as the rescan wrote it
        config = ConfigTree(CONFIG.replace('ethernet eth1 {',
                                           'ethernet eth23 {')).to_string()
        store = {**self.store,
                 'interfaces': {'eth23': 'ID_PATH=a', 'eth2': 'ID_PATH=b'},
                 'pending': {'eth1': 'eth23'}, 'renamed': {'eth1': 'eth23'},
                 'renamed_config': {'digest': config_digest(config),
                                    'applied': {'eth1': 'eth23'}}}
        rc, out = self._run('eth23', 'eth24', [store, store], config)
        self.assertEqual(rc, 0, out)
        saved = self.save.call_args.args[0]
        self.assertEqual(saved['pending'], {'eth23': 'eth24'})
        self.assertNotIn('renamed', saved)

    def test_a_link_file_failure_keeps_the_rename(self):
        P = 'vyos.ifconfig.ifname_store.'
        with mock.patch(P + 'sync_link_files', side_effect=OSError('ro')):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch(P + 'load_store',
                            side_effect=[self.store, self.store]), \
                 mock.patch(P + 'save_store', return_value=True), \
                 mock.patch(P + 'discover_devices', return_value=[]), \
                 mock.patch('vyos.ifconfig.ifname_rename.TEMPLATES',
                            TEMPLATES), \
                 mock.patch('vyos.utils.config.get_saved_config_tree',
                            side_effect=lambda: ConfigTree(CONFIG)), \
                 contextlib.redirect_stdout(out), \
                 contextlib.redirect_stderr(err):
                rc = self.cmd.rename_interface('eth1', 'eth23', True)
        self.assertEqual(rc, 0)
        self.assertIn('the next boot rewrites them', err.getvalue())

    def test_no_answer_is_no(self):
        with mock.patch('builtins.input', side_effect=EOFError), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.cmd.confirmed())

    def test_an_unreadable_configuration_is_warned_about(self):
        rc, out = self._run('eth1', 'eth23', [self.store, self.store], None)
        self.assertEqual(rc, 0, out)
        self.assertIn('could not read', out)

    def test_declined(self):
        rc, _ = self._run('eth1', 'eth23', [self.store], answer=False)
        self.assertEqual(rc, 1)
        self.save.assert_not_called()

    def test_cancelling_needs_no_reboot(self):
        store = {**self.store,
                 'interfaces': {'eth23': 'ID_PATH=a', 'eth2': 'ID_PATH=b'},
                 'pending': {'eth1': 'eth23'}}
        rc, out = self._run('eth23', 'eth1', [store, store])
        self.assertEqual(rc, 0, out)
        self.assertIn('is cancelled', out)
        self.assertNotIn('Reboot', out)

    def test_going_back_after_the_boot_renamed_it_needs_a_reboot(self):
        # the boot renamed the interface, the configuration could not follow
        store = {**self.store,
                 'interfaces': {'eth23': 'ID_PATH=a', 'eth2': 'ID_PATH=b'},
                 'pending': {'eth1': 'eth23'}, 'renamed': {'eth1': 'eth23'}}
        rc, out = self._run('eth23', 'eth1', [store, store])
        self.assertEqual(rc, 0, out)
        self.assertIn("gets its name 'eth1' back", out)
        self.assertIn('Reboot', out)


if __name__ == '__main__':
    unittest.main()
