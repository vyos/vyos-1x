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
# along with this program. If not, see <http://www.gnu.org/licenses/>.

from contextlib import contextmanager
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


from vyos import dns_filtering


SAMPLE_RPZ = b"""$TTL 3600
@ SOA localhost. root.localhost. 1797116460 28800 3600 259200 3600
  NS localhost.
; feed comment
Ads.Example CNAME .
*.trackers.example CNAME .
Ads.Example CNAME .
"""


class DNSFilteringTests(unittest.TestCase):
    def setUp(self):
        self.lock_dir = tempfile.TemporaryDirectory()
        root = Path(self.lock_dir.name)
        self.lock_patch = patch.object(dns_filtering, 'LOCK_FILE', root / 'lock')
        self.recursor_lock_patch = patch.object(
            dns_filtering, 'RECURSOR_LOCK_FILE', root / 'recursor.lock')
        self.barrier_patch = patch.object(dns_filtering, 'BARRIER_FILE', root / 'barrier.json')
        self.barrier_lock_patch = patch.object(
            dns_filtering, 'APPLY_BARRIER_LOCK_FILE', root / 'apply-barrier.lock')
        self.lock_patch.start()
        self.recursor_lock_patch.start()
        self.barrier_patch.start()
        self.barrier_lock_patch.start()

    def tearDown(self):
        self.barrier_lock_patch.stop()
        self.barrier_patch.stop()
        self.recursor_lock_patch.stop()
        self.lock_patch.stop()
        self.lock_dir.cleanup()

    def test_normalize_configuration_and_defaults(self):
        config = dns_filtering.normalize_filtering({
            'list': {'sample-feed': {'url': 'https://example.org/rpz'}},
            'allow_domain': ['Example.COM.', '*.Safe.example'],
            'block_domain': ['bad.example'],
        })
        self.assertEqual(config['list']['sample-feed']['update_interval'], 8)
        self.assertEqual(config['list']['sample-feed']['max_size'], 8)
        self.assertEqual(config['allow_domain'], ['*.safe.example', 'example.com'])

    def test_normalize_rejects_per_list_limits_over_the_aggregate_budget(self):
        config = {
            'list': {f'list-{i}': {'url': f'https://example.org/{i}'}
                     for i in range(dns_filtering.MAX_LISTS)}
        }
        normalized = dns_filtering.normalize_filtering(config)
        self.assertEqual(
            sum(settings['max_size'] for settings in normalized['list'].values()),
            dns_filtering.MAX_TOTAL_DOWNLOAD_MIB)
        config['list']['list-0']['max_size'] = 9
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'aggregate download limit'):
            dns_filtering.normalize_filtering(config)

    def _cache_large_feed(self, name, config, store):
        manifest_path = store / 'manifest.json'
        result = {
            'download_bytes': 25 * 1024 * 1024,
            'body_sha256': 'a' * 64,
            'etag': '"large"',
        }
        parsed = dns_filtering.parse_rpz_bytes(SAMPLE_RPZ, len(SAMPLE_RPZ))
        dns_filtering._store_feed(name, config, result, parsed, store, None, None, None)
        manifest = dns_filtering._load_manifest(manifest_path)
        manifest['lists'][name] = manifest['pending'].pop(name)
        dns_filtering._write_json(manifest_path, manifest)
        return manifest['lists'][name]['object']

    def test_legacy_desired_snapshot_migrates_limits_without_withdrawing_cached_feed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'run'
            runtime.mkdir()
            path = runtime / 'desired.json'
            generation = 'a' * 32
            legacy = {
                'list': {
                    f'list-{index}': {
                        'url': f'https://example.org/{index}',
                        'update_interval': 8,
                        'max_size': 32,
                        'disable': False,
                    }
                    for index in range(3)
                },
                'allow_domain': [],
                'block_domain': [],
                '_generation': generation,
            }
            accepted = self._cache_large_feed('list-0', legacy, store)
            path.write_text(json.dumps(legacy))

            with self.assertLogs(level='WARNING'):
                config, migrated_generation = dns_filtering._read_snapshot(
                    path, migrate=True)

            self.assertEqual(migrated_generation, generation)
            self.assertEqual(
                sum(item['max_size'] for item in config['list'].values()),
                dns_filtering.MAX_TOTAL_DOWNLOAD_MIB)
            persisted = json.loads(path.read_text())
            self.assertEqual(persisted['_schema_version'],
                             dns_filtering.DESIRED_CONFIG_VERSION)
            self.assertEqual(dns_filtering._read_snapshot(path), (config, generation))
            zones = dns_filtering.reconcile(config, store, runtime,
                                            reload_config=False, generation=generation)
            self.assertEqual([Path(zone[1]).name for zone in zones], [accepted])

            def fetch(url, max_bytes, etag, last_modified):
                self.assertEqual(max_bytes, config['list']['list-0']['max_size'] * 1024 * 1024)
                return {'status': 200, 'body': SAMPLE_RPZ + b'new.example CNAME .\n'}

            result = dns_filtering.update_list('list-0', config, store, fetch,
                                               desired_path=path, generation=generation)
            self.assertEqual(result['status'], 'accepted')
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            self.assertEqual(manifest['lists']['list-0']['object'], accepted)
            self.assertIn('list-0', manifest['pending'])

    def test_default_and_explicit_reductions_both_drop_oversized_cached_feed(self):
        settings = {'url': 'https://example.org/rpz'}
        for limit in ({}, {'max_size': 8}):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                store, runtime = root / 'store', root / 'run'
                previous = dns_filtering.normalize_filtering({
                    'list': {'sample': {**settings, 'max_size': 32}},
                })
                self._cache_large_feed('sample', previous, store)
                dns_filtering.reconcile(previous, store, runtime,
                                        reload_config=False, configure=True)
                config = dns_filtering.normalize_filtering({
                    'list': {'sample': {**settings, **limit}},
                })

                def not_modified(url, max_bytes, etag, last_modified):
                    self.assertIsNone(etag)
                    return {'status': 304, 'body': b''}

                with self.assertRaisesRegex(dns_filtering.FilteringError,
                                            '304 without an accepted local copy'):
                    dns_filtering.update_list('sample', config, store, not_modified)
                zones = dns_filtering.reconcile(config, store, runtime,
                                                reload_config=False, configure=True)
                self.assertEqual(zones, [])
                self.assertNotIn('sample', dns_filtering._load_manifest(
                    store / 'manifest.json')['lists'])

    def test_prepare_round_trips_enabled_feed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = {
                'list': {'enabled': {'url': 'https://example.org/rpz'},
                         'disabled': {'url': 'https://example.org/rpz', 'disable': None}},
            }
            normalized = dns_filtering.normalize_filtering(config)
            dns_filtering.prepare(normalized, root / 'store', root / 'run', publish=False)
            self.assertEqual(dns_filtering._read_desired(root / 'run' / 'desired.json'),
                             normalized)

    def test_normalize_rejects_bad_names_url_and_resource_limits(self):
        for name in ('', '.', '*..example', 'bad..example', '-bad.example'):
            with self.subTest(name=name), self.assertRaises(dns_filtering.FilteringError):
                dns_filtering._domain(name)
        for name in ('example..', 'www.example...'):
            with self.subTest(name=name), self.assertRaises(dns_filtering.FilteringError):
                dns_filtering._domain(name)
        for url in ('http://example.org/list', 'https://127.0.0.1/list',
                    'https://user@example.org/list', 'https://example.org:444/list',
                    'https://example.org/list#fragment', 'https://example.org/a\r\nb',
                    'https://-bad.example/list', 'https://a' + 'b' * 64 + '.example/list'):
            with self.subTest(url=url), self.assertRaises(dns_filtering.FilteringError):
                dns_filtering.normalize_url(url)
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'At most 8'):
            dns_filtering.normalize_filtering({
                'list': {f'list-{i}': {'url': 'https://example.org/list'} for i in range(9)}
            })
        for interval in (0, 169):
            with self.subTest(interval=interval), self.assertRaisesRegex(
                    dns_filtering.FilteringError, '1..168 hours'):
                dns_filtering.normalize_filtering({
                    'list': {'sample': {'url': 'https://example.org/rpz',
                                        'update_interval': interval}},
                })
        for name in ('allow', 'block'):
            with self.subTest(reserved=name), self.assertRaisesRegex(
                    dns_filtering.FilteringError, 'reserved'):
                dns_filtering.normalize_filtering({
                    'list': {name: {'url': 'https://example.org/list'}}
                })

    def test_url_identity_canonicalizes_only_scheme_host_and_default_port(self):
        self.assertEqual(
            dns_filtering.normalize_url('HTTPS://EXAMPLE.org:443/Block%2FList?key=AbC'),
            'https://example.org/Block%2FList?key=AbC')
        for url in ('https://[bad/list', 'https://example.org:/list',
                    'https://example.org/list#', 'https://example.org/a\\b',
                    'https://example.org/list?q=a|b'):
            with self.subTest(url=url), self.assertRaises(dns_filtering.FilteringError):
                dns_filtering.normalize_url(url)

    def test_reject_names_that_do_not_fit_under_the_generated_apex(self):
        name = '.'.join(('a' * 63,) * 3 + ('a' * 40,))
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'too long'):
            dns_filtering.normalize_filtering({'block_domain': [name]})
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'too long'):
            dns_filtering.parse_rpz_bytes(SAMPLE_RPZ + f'{name} CNAME .\n'.encode())

    def test_underscored_policy_owners_are_supported(self):
        config = dns_filtering.normalize_filtering({
            'block_domain': ['_dmarc.example.com'],
        })
        self.assertEqual(config['block_domain'], ['_dmarc.example.com'])
        parsed = dns_filtering.parse_rpz_bytes(
            SAMPLE_RPZ + b'_dmarc.example.com CNAME .\n')
        self.assertIn('_dmarc.example.com', parsed['rules'])

    def test_parse_ticket_style_rpz_and_deduplicate(self):
        parsed = dns_filtering.parse_rpz_bytes(SAMPLE_RPZ)
        self.assertEqual(parsed['origin'], '')
        self.assertEqual(parsed['serial'], 1797116460)
        self.assertEqual(parsed['rules'], ['*.trackers.example', 'ads.example'])
        self.assertEqual(parsed['rule_count'], 2)

    def test_parser_ignores_utf8_comments_but_not_non_ascii_record_data(self):
        comment = '; Feed maintained by the café team\n'.encode('utf-8')
        parsed = dns_filtering.parse_rpz_bytes(comment + SAMPLE_RPZ)
        self.assertEqual(parsed['rules'], ['*.trackers.example', 'ads.example'])
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'ASCII'):
            dns_filtering.parse_rpz_bytes(SAMPLE_RPZ + 'café.example CNAME .\n'.encode('utf-8'))

    def test_parse_explicit_origin_and_multiline_soa(self):
        data = b"""$ORIGIN rpz.example.
$TTL 60
@ IN SOA ns.example. hostmaster.example. (
  42 3600 600 86400 60 )
@ IN NS ns.example.
foo.example.com CNAME .
"""
        parsed = dns_filtering.parse_rpz_bytes(data)
        self.assertEqual(parsed['origin'], 'rpz.example')
        self.assertEqual(parsed['rules'], ['foo.example.com'])

    def test_parser_accepts_absolute_apex_and_inherited_owner(self):
        parsed = dns_filtering.parse_rpz_bytes(b"""$ORIGIN feed.example.
$TTL 1h
feed.example. IN SOA ns.example. hostmaster.example. 42 1h 10m 1d 60
  60 IN NS ns.example.
ads.example.feed.example. 60 IN CNAME .
  IN 60 CNAME .
""")
        self.assertEqual(parsed['serial'], 42)
        self.assertEqual(parsed['rules'], ['ads.example'])

    def test_parser_skips_and_counts_valid_unsupported_cname_records(self):
        parsed = dns_filtering.parse_rpz_bytes(SAMPLE_RPZ + b"""\
passthru.example CNAME rpz-passthru.
wildcard.example CNAME *.
192.0.2.32.rpz-ip CNAME .
""")
        self.assertEqual(parsed['rules'], ['*.trackers.example', 'ads.example'])
        self.assertEqual(parsed['skipped_records'], 3)

    def test_parser_rejects_untrusted_or_unsupported_zone_features(self):
        invalid = (
            SAMPLE_RPZ.replace(b'CNAME .', b'CNAME bad..target.'),
            SAMPLE_RPZ.replace(b'NS localhost.', b'NS localhost.\n$INCLUDE /etc/passwd'),
            SAMPLE_RPZ.replace(b'@ SOA', b'bad.example SOA'),
            SAMPLE_RPZ.replace(b'@ SOA', b'@ SOA').replace(b'1797116460', b'4294967296'),
            b'$TTL 60\n@ SOA localhost. root.localhost. 1 1 1 1 1\n'
            b'@ NS localhost.\nfoo.example A 127.0.0.1\n',
            b'$TTL 60\n@ SOA localhost. root.localhost. 1 1 1 1 1\n'
            b'@ NS localhost.\n' + b'x' * (dns_filtering.MAX_LINE_LENGTH + 1),
            SAMPLE_RPZ + b'@ CNAME .\n',
            SAMPLE_RPZ.replace(b'28800', b'not-a-timer'),
            SAMPLE_RPZ.replace(b'NS localhost.', b'NS <markup>'),
            SAMPLE_RPZ.replace(b'CNAME .', b'IN IN CNAME .'),
            SAMPLE_RPZ.replace(b'CNAME .', b'CNAME\r .'),
            SAMPLE_RPZ + b'stray.example CNAME . )(\n',
        )
        for data in invalid:
            with self.subTest(data=data[:60]), self.assertRaises(dns_filtering.FilteringError):
                dns_filtering.parse_rpz_bytes(data)

    def test_local_policy_and_lua_rendering(self):
        apex, zone = dns_filtering.local_zone(
            ['Example.com', '*.ads.example'], 'vyos-allow', 'allow')
        text = zone.decode()
        self.assertTrue(apex.startswith('rpz-vyos-'))
        self.assertIn('$ORIGIN ' + apex, text)
        self.assertIn('example.com 60 IN CNAME rpz-passthru.', text)
        self.assertIn('*.ads.example 60 IN CNAME rpz-passthru.', text)
        lua = dns_filtering.render_lua([
            ('vyos-allow', '/run/vyos/dns-filtering/allow.rpz', 2, 'allow'),
            ('sample-feed', '/run/vyos/dns-filtering/hash.rpz', 10, 'block'),
        ])
        self.assertLess(lua.index('vyos-allow'), lua.index('vyos-sample-feed'))
        self.assertIn('extendedErrorCode=15', lua)
        self.assertNotIn('extendedErrorCode', lua.splitlines()[1])

    def test_generated_zone_serial_tracks_policy_content(self):
        first = {'serial': 1, 'rules': ['one.example']}
        second = {'serial': 1, 'rules': ['two.example']}
        _, first_zone = dns_filtering.canonical_zone(first, 'sample-feed')
        _, second_zone = dns_filtering.canonical_zone(second, 'sample-feed')
        self.assertNotEqual(first_zone, second_zone)
        self.assertNotEqual(first_zone.splitlines()[2], second_zone.splitlines()[2])

    def test_validate_active_generation_against_dump_and_removals(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'zone.rpz'
            apex, data = dns_filtering.local_zone(['example'], 'sample-feed', 'block')
            path.write_bytes(data)

            def dump(_):
                return (f'{apex} IN SOA localhost. root.localhost. 1 1 1 1 1\n'
                        f'example.{apex} 60 IN CNAME .\n').encode()

            zones = [('sample-feed', path, 1, 'block')]
            dns_filtering._verify_zones(zones, dump)
            with self.assertRaisesRegex(dns_filtering.FilteringError, 'expected 2'):
                dns_filtering._verify_zones([('sample-feed', path, 2, 'block')], dump)
            with self.assertRaisesRegex(dns_filtering.FilteringError, 'requested policy'):
                dns_filtering._verify_zones(
                    zones, lambda name: dump(name).replace(b'example.', b'wrong.'))
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'still loaded'):
            dns_filtering._verify_removed(
                'rpzFile("/run/old", {policyName="vyos-old"})',
                [], lambda name: b'zone still present')

        def control_failure(_name):
            raise dns_filtering.FilteringError('rec_control failed: connection refused')

        with self.assertRaisesRegex(dns_filtering.FilteringError, 'connection refused'):
            dns_filtering._verify_removed(
                'rpzFile("/run/old", {policyName="vyos-old"})',
                [], control_failure)

        def missing(name):
            raise dns_filtering.FilteringError(f'rec_control failed: No RPZ zone named {name}')

        dns_filtering._verify_removed(
            'rpzFile("/run/old", {policyName="vyos-old"})', [], missing)

    def test_failed_reload_restores_previous_local_policy_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            include = runtime / 'recursor.conf.lua'
            dns_filtering.prepare(dns_filtering.normalize_filtering(
                {'block_domain': ['old.example']}), store, runtime)
            previous = include.read_bytes()
            refused = dns_filtering.FilteringError('activation refused')
            seen = []

            def control_output(args, timeout):
                if args[-1] == 'reload-lua-config':
                    seen.append(include.read_bytes())
                    if len(seen) == 1:
                        raise refused
                return b''

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, '_available_memory', return_value=64 << 20),
                  patch.object(dns_filtering, 'socket_output',
                               side_effect=control_output) as control):
                with self.assertRaises(dns_filtering.FilteringError) as raised:
                    dns_filtering.reconcile(
                        dns_filtering.normalize_filtering({'block_domain': ['new.example']}),
                        store, runtime, self._local_dump(runtime, b'old.example'),
                        configure=True)
            self.assertIs(raised.exception, refused)
            self.assertEqual(include.read_bytes(), previous)
            self.assertEqual(len(seen), 2)
            candidate_zone = Path(dns_filtering._lua_zones(seen[0].decode())[0][1])
            self.assertIn(b'new.example', candidate_zone.read_bytes())
            self.assertEqual(seen[1], previous)
            commands = [arg for call in control.call_args_list for arg in call.args[0]
                        if arg in ('reload-lua-config', 'wipe-cache')]
            self.assertEqual(commands, ['reload-lua-config', 'reload-lua-config', 'wipe-cache'])

    def _fail_include_write(self, include, restore_fails=False):
        real_write = dns_filtering._atomic_write
        writes = []

        def write(path, data, mode=0o600):
            if Path(path) != include:
                return real_write(path, data, mode)
            writes.append(data)
            if len(writes) == 1:
                real_write(path, data, mode)
                raise OSError('directory sync failed')
            if restore_fails:
                raise OSError('restore failed')
            return real_write(path, data, mode)
        return write

    def test_late_include_write_failure_restores_previous_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            include = runtime / 'recursor.conf.lua'
            dns_filtering.prepare(dns_filtering.normalize_filtering(
                {'block_domain': ['old.example']}), store, runtime)
            previous = include.read_bytes()
            candidate = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            for reload_config in (True, False):
                with (patch.object(dns_filtering, '_available_memory', return_value=64 << 20),
                      patch.object(dns_filtering, '_atomic_write',
                                   side_effect=self._fail_include_write(include)),
                      patch.object(dns_filtering, 'socket_output') as control):
                    with self.assertRaisesRegex(OSError, 'directory sync'):
                        dns_filtering.reconcile(candidate, store, runtime, configure=True,
                                                reload_config=reload_config)
                control.assert_not_called()
                self.assertEqual(include.read_bytes(), previous)
                self.assertFalse((runtime / 'publication.json').exists())

    def test_unrestorable_include_keeps_the_recovery_journal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            include = runtime / 'recursor.conf.lua'
            dns_filtering.prepare(dns_filtering.normalize_filtering(
                {'block_domain': ['old.example']}), store, runtime)
            previous = include.read_text()
            candidate = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            with (patch.object(dns_filtering, '_available_memory', return_value=64 << 20),
                  patch.object(dns_filtering, '_atomic_write',
                               side_effect=self._fail_include_write(include, True)),
                  patch.object(dns_filtering, 'socket_output') as control):
                with self.assertRaises(dns_filtering.IncludeRestoreError):
                    dns_filtering.reconcile(candidate, store, runtime, configure=True)
            control.assert_not_called()
            self.assertEqual(dns_filtering._publication_state(runtime)['previous'], previous)

    def test_offline_withdrawal_restores_publication_on_state_write_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['old.example']})
            candidate = dns_filtering.normalize_filtering({})
            dns_filtering.prepare(previous, store, runtime)
            store.mkdir()
            manifest = store / 'manifest.json'
            manifest.write_text(json.dumps(dns_filtering._empty_manifest(), indent=2))
            paths = [runtime / 'recursor.conf.lua', runtime / 'desired.json', manifest]
            old = [path.read_bytes() for path in paths]
            save_desired = dns_filtering._save_desired
            write_json = dns_filtering._write_json

            def fail_manifest(path, data):
                write_json(path, data)
                raise OSError('manifest write failed')

            def fail_desired(path, config):
                save_desired(path, config)
                raise OSError('desired state write failed')

            for name, fail in (('_write_json', fail_manifest), ('_save_desired', fail_desired)):
                with self.subTest(operation=name), patch.object(dns_filtering, name, fail):
                    with self.assertRaisesRegex(OSError, 'write failed'):
                        dns_filtering.reconcile(candidate, store, runtime, configure=True,
                                                reload_config=False)
                    self.assertEqual([path.read_bytes() for path in paths], old)

    def test_worker_reload_yields_to_a_configuration_apply(self):
        barrier = {'pid': os.getpid() + 1, 'start_time': '0', 'boot_id': 'boot'}
        with (patch.object(dns_filtering, '_read_apply_barrier', return_value=barrier),
              patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
              patch.object(dns_filtering, 'socket_output') as control):
            with self.assertRaises(dns_filtering.ConfigurationChangedError):
                dns_filtering._reload_and_verify([], [], lambda _: b'')
        control.assert_not_called()

    def test_failed_startup_withdrawal_restores_previous_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['old.example']})
            candidate = dns_filtering.normalize_filtering({})
            dns_filtering.prepare(previous, store, runtime)
            include = runtime / 'recursor.conf.lua'
            before = include.read_bytes()
            with dns_filtering.boot_policy(candidate, store, runtime):
                self.assertEqual(dns_filtering._lua_zones(include.read_text()), [])
            active = include.read_bytes()
            write_json = dns_filtering._write_json

            def write(path, data):
                if path == store / 'manifest.json':
                    raise OSError('manifest write failed')
                return write_json(path, data)

            with (patch.object(dns_filtering, '_write_json', side_effect=write),
                  patch.object(dns_filtering, '_reload_and_verify', return_value='epoch') as verify):
                with self.assertRaisesRegex(OSError, 'manifest write failed'):
                    dns_filtering.reconcile(candidate, store, runtime, configure=True,
                                            verify_loaded=True)
            self.assertEqual(verify.call_args_list[0].args[0], dns_filtering._lua_zones(active.decode()))
            self.assertFalse(verify.call_args_list[0].kwargs['reload_config'])
            self.assertEqual(verify.call_args_list[1].args[0], dns_filtering._lua_zones(before.decode()))
            self.assertTrue(verify.call_args_list[1].kwargs['flush_cache'])
            self.assertEqual(include.read_bytes(), before)
            self.assertEqual(dns_filtering._read_desired(runtime / 'desired.json'), previous)

    def test_failed_startup_withdrawal_before_journal_restores_previous_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['old.example']})
            candidate = dns_filtering.normalize_filtering({})
            dns_filtering.prepare(previous, store, runtime)
            include = runtime / 'recursor.conf.lua'
            before = include.read_bytes()
            with dns_filtering.boot_policy(candidate, store, runtime):
                pass
            write_json = dns_filtering._write_json

            def write(path, data):
                if path == runtime / 'publication.json':
                    raise OSError('journal write failed')
                return write_json(path, data)

            with patch.object(dns_filtering, '_write_json', side_effect=write):
                with self.assertRaisesRegex(OSError, 'journal write failed'):
                    dns_filtering.reconcile(candidate, store, runtime, configure=True,
                                            verify_loaded=True)
            self.assertEqual(dns_filtering._lua_zones(include.read_text()), [])

            with patch.object(dns_filtering, '_reload_and_verify', return_value='epoch') as verify:
                self.assertTrue(dns_filtering.restore_journaled_policy(runtime))
            self.assertEqual(include.read_bytes(), before)
            self.assertEqual(verify.call_args.args[0], dns_filtering._lua_zones(before.decode()))
            self.assertIn('vyos-block', verify.call_args.args[1])
            self.assertTrue(verify.call_args.kwargs['flush_cache'])
            self.assertEqual(dns_filtering._read_desired(runtime / 'desired.json'), previous)

    def test_feeds_deferred_at_boot_are_left_for_the_worker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            config = dns_filtering.normalize_filtering({
                'block_domain': ['local.example'],
                'list': {'sample': {'url': 'https://example.org/rpz'}},
            })
            dns_filtering.prepare(config, store, runtime)
            dns_filtering.update_list(
                'sample', config, store, lambda *_: {'status': 200, 'body': SAMPLE_RPZ})
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            manifest['lists']['sample'] = manifest['pending'].pop('sample')
            dns_filtering._write_json(store / 'manifest.json', manifest)

            with patch.object(dns_filtering, '_available_memory', return_value=0):
                with dns_filtering.boot_policy(config, store, runtime):
                    pass
            include = runtime / 'recursor.conf.lua'
            supplied = include.read_text()
            self.assertEqual([zone[0] for zone in dns_filtering._lua_zones(supplied)],
                             ['vyos-block'])

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output') as control):
                for operation in ('startup', 'forwarding-only apply'):
                    with self.subTest(operation=operation):
                        zones = dns_filtering.reconcile(
                            config, store, runtime, self._local_dump(runtime, b'local.example'),
                            verify_loaded=True, configure=True)
                        self.assertEqual([zone[0] for zone in zones], ['vyos-block'])
                        self.assertEqual(include.read_text(), supplied)
            control.assert_not_called()
            self.assertEqual(dns_filtering._read_desired(runtime / 'desired.json'), config)
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            self.assertNotIn('process_epoch', manifest)
            self.assertNotIn('process_epoch', manifest['lists']['sample'])

    def test_failed_configuration_keeps_previous_desired_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['old.example']})
            candidate = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            dns_filtering.prepare(previous, store, runtime)
            include = runtime / 'recursor.conf.lua'
            old_include = include.read_bytes()
            apex = Path(dns_filtering._lua_zones(old_include.decode())[0][1]).read_bytes().splitlines()[1].split()[1]
            def dump(_):
                return b'old.example.' + apex + b' 60 IN CNAME .\n'
            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output',
                               side_effect=[dns_filtering.FilteringError('failed'), b'', b'']) as control):
                with self.assertRaisesRegex(dns_filtering.FilteringError, 'failed'):
                    dns_filtering.reconcile(candidate, store, runtime, dump, configure=True)
            self.assertEqual(control.call_args_list[0].args[0][-1], 'reload-lua-config')
            self.assertEqual(control.call_args_list[-1].args[0][-2:], ['wipe-cache', '.$'])
            self.assertEqual(dns_filtering._read_desired(runtime / 'desired.json'), previous)
            self.assertEqual(include.read_bytes(), old_include)
            self.assertFalse((runtime / 'publication.json').exists())

    def test_verify_only_preserves_interrupted_feed_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            config = dns_filtering.normalize_filtering({
                'list': {'sample': {'url': 'https://example.org/rpz'}},
            })
            dns_filtering.prepare(config, store, runtime)
            _, generation = dns_filtering._read_snapshot(runtime / 'desired.json')
            manifest_path = store / 'manifest.json'
            include = runtime / 'recursor.conf.lua'

            def refresh(body):
                dns_filtering.update_list(
                    'sample', config, store, lambda *_: {'status': 200, 'body': body},
                    generation=generation)
                return dns_filtering._load_manifest(manifest_path)

            manifest = refresh(SAMPLE_RPZ)
            accepted = manifest['pending'].pop('sample')
            manifest['lists']['sample'] = accepted
            dns_filtering._write_json(manifest_path, manifest)
            dns_filtering._managed_zones(config, manifest, runtime, store)
            previous = include.read_text()
            manifest = refresh(SAMPLE_RPZ + b'new.example CNAME .\n')
            dns_filtering._write_json(runtime / 'publication.json', {
                'previous': previous, 'policies': ['vyos-sample'],
            })
            supplied = dns_filtering._managed_zones(
                config, manifest, runtime, store, include_pending=True)

            with patch.object(dns_filtering, '_reload_and_verify', return_value='epoch') as verify:
                dns_filtering.reconcile(config, store, runtime, configure=True, verify_loaded=True)
            self.assertEqual(verify.call_args.args[0], supplied)
            self.assertEqual(dns_filtering._publication_state(runtime)['previous'], previous)
            self.assertTrue((runtime / accepted['object']).is_file())
            manifest = dns_filtering._load_manifest(manifest_path)
            self.assertEqual(manifest['lists']['sample']['object'], accepted['object'])
            self.assertNotIn('process_epoch', manifest)

    def _local_dump(self, runtime, name):
        def dump(_policy):
            zones = dns_filtering._lua_zones((runtime / 'recursor.conf.lua').read_text())
            apex = Path(zones[0][1]).read_bytes().splitlines()[1].split()[1]
            return name + b'.' + apex + b' 60 IN CNAME .\n'
        return dump

    def test_reload_and_witness_run_without_the_publication_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            dns_filtering.prepare(dns_filtering.normalize_filtering({}), store, runtime)
            candidate = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            witness = self._local_dump(runtime, b'new.example')

            def dump(policy):
                with dns_filtering.publication_lock(timeout=0):
                    pass
                return witness(policy)

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output', return_value=b'')):
                zones = dns_filtering.reconcile(candidate, store, runtime, dump, configure=True)
            self.assertEqual([zone[0] for zone in zones], ['vyos-block'])
            self.assertFalse((runtime / 'publication.json').exists())

    def test_worker_superseded_during_witness_leaves_the_newer_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            desired, include = runtime / 'desired.json', runtime / 'recursor.conf.lua'
            config = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            dns_filtering.prepare(dns_filtering.normalize_filtering({}), store, runtime)
            dns_filtering.prepare(config, store, runtime, publish=False)
            _, generation = dns_filtering._read_snapshot(desired)
            newer = b'-- newer publication\n'
            witness = self._local_dump(runtime, b'new.example')

            def dump(policy):
                result = witness(policy)
                dns_filtering._write_json(desired, {**config, '_generation': 'f' * 32})
                dns_filtering._atomic_write(include, newer, 0o644)
                return result

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output', return_value=b'') as control):
                with self.assertRaises(dns_filtering.ConfigurationChangedError):
                    dns_filtering.reconcile(config, store, runtime, dump, generation=generation)
            self.assertEqual(include.read_bytes(), newer)
            reloads = [call for call in control.call_args_list
                       if 'reload-lua-config' in call.args[0]]
            self.assertEqual(len(reloads), 1)
            self.assertNotIn('process_epoch', dns_filtering._load_manifest(store / 'manifest.json'))

    def test_unchanged_policy_verification_releases_publication_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            config = dns_filtering.normalize_filtering({'block_domain': ['local.example']})
            dns_filtering.prepare(config, store, runtime)
            witness = self._local_dump(runtime, b'local.example')

            def dump(policy):
                with dns_filtering.publication_lock(timeout=0):
                    pass
                return witness(policy)

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output') as control):
                dns_filtering.reconcile(config, store, runtime, dump, configure=True)
            control.assert_not_called()
            self.assertFalse((runtime / 'publication.json').exists())

    def test_already_loaded_pending_feed_is_promoted_without_reload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            config = dns_filtering.normalize_filtering({
                'list': {'sample': {'url': 'https://example.org/rpz'}},
            })
            dns_filtering.prepare(config, store, runtime)
            _, generation = dns_filtering._read_snapshot(runtime / 'desired.json')
            dns_filtering.update_list(
                'sample', config, store, lambda *_: {'status': 200, 'body': SAMPLE_RPZ},
                generation=generation,
            )
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            zones = dns_filtering._managed_zones(
                config, manifest, runtime, store, include_pending=True,
            )
            lines = Path(zones[0][1]).read_text().splitlines()
            apex = lines[1].split()[1]
            dumped = ''.join(
                f'{fields[0]}.{apex} 60 IN CNAME {fields[-1]}\n'
                for line in lines if len(fields := line.split()) == 5
                and fields[3] == 'CNAME'
            ).encode('ascii')

            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering, 'socket_output') as control):
                dns_filtering.reconcile(
                    config, store, runtime, lambda _: dumped,
                    activate_pending=True, generation=generation,
                )
            control.assert_not_called()
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            self.assertFalse(manifest['pending'])
            self.assertEqual(manifest['lists']['sample']['process_epoch'], 'epoch')

    def test_hostsd_conversion_does_not_mutate_candidate_configuration(self):
        from helper import prepare_module
        from unittest.mock import MagicMock

        forwarding = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'conf_mode/service_dns_forwarding.py'),
            'dns_forwarding_conf',
        )
        config = {
            'name_server': {'2001:db8::1': {'port': 853}},
            'domain': {'example.com': {
                'name_server': {'192.0.2.1': {'port': 53}},
                'recursion_desired': None,
            }},
            'authoritative_zones': [{'name': 'internal.example'}],
        }
        previous = json.loads(json.dumps(config))
        client = MagicMock()
        client.get_forward_zones.return_value = {}
        client.get_authoritative_zones.return_value = []
        client.get_name_server_tags_recursor.return_value = []
        with patch.object(forwarding, 'hostsd_client', return_value=client):
            forwarding._apply_resolver(config)

        self.assertEqual(config, previous)
        client.add_name_servers.assert_called_once_with({
            'static': ['[2001:db8::1]:853'],
        })
        client.add_forward_zones.assert_called_once_with({
            'example.com': {
                'name_server': ['192.0.2.1:53'], 'recursion_desired': None,
            },
        })
        client.add_authoritative_zones.assert_called_once_with(['internal.example'])
        client.apply.assert_called_once_with(defer_recursor_reload=True)

    def test_hostsd_lua_reload_is_deferred_and_memory_checked(self):
        from contextlib import nullcontext
        from helper import prepare_module

        hostsd = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'services/vyos-hostsd'),
            'dns_filtering_hostsd_test',
        )
        pending = {'reload-lua-config': 1}
        with (patch.object(hostsd.dns_filtering, 'apply_in_progress', return_value=True),
              patch.object(hostsd.dns_filtering, 'recursor_reload_guard') as guard,
              patch.object(hostsd, 'pdns_rec_control') as reload):
            self.assertFalse(hostsd._run_pending_reloads(pending))
        guard.assert_not_called()
        reload.assert_not_called()

        with (patch.object(hostsd.dns_filtering, 'apply_in_progress', return_value=False),
              patch.object(hostsd.dns_filtering, 'recursor_reload_guard',
                           side_effect=dns_filtering.FilteringError('low memory')) as guard,
              patch.object(hostsd, 'pdns_rec_control') as reload):
            self.assertFalse(hostsd._run_pending_reloads(pending))
        guard.assert_called_once_with()
        reload.assert_not_called()

        hostsd.PDNS_REC_PENDING.clear()
        hostsd.PDNS_REC_PENDING.update(pending)
        with (patch.object(hostsd.dns_filtering, 'apply_in_progress', return_value=False),
              patch.object(hostsd.dns_filtering, 'recursor_reload_guard',
                           return_value=nullcontext()) as guard,
              patch.object(hostsd, 'pdns_rec_control', return_value=True) as reload):
            self.assertTrue(hostsd._run_pending_reloads(pending))
        guard.assert_called_once_with()
        reload.assert_called_once_with('reload-lua-config', timeout=60)
        self.assertNotIn('reload-lua-config', hostsd.PDNS_REC_PENDING)

    def test_hostsd_acknowledges_only_reload_generations_included_by_config_apply(self):
        from helper import prepare_module

        hostsd = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'services/vyos-hostsd'),
            'dns_filtering_hostsd_ack_test',
        )
        hostsd.validate_schema({
            'op': 'ack_recursor_reload',
            'reloads': {'reload-lua-config': 4},
            'instance': hostsd.PDNS_REC_INSTANCE,
        })
        hostsd.validate_schema({'op': 'ack_recursor_reload', 'reloads': {},
                                'instance': hostsd.PDNS_REC_INSTANCE})
        hostsd.PDNS_REC_PENDING.clear()
        hostsd.PDNS_REC_RELOAD_SEQUENCE = 0
        hostsd._queue_recursor_reload('reload-lua-config')
        included = dict(hostsd.PDNS_REC_PENDING)
        hostsd._queue_recursor_reload('reload-lua-config')
        newer = hostsd.PDNS_REC_PENDING['reload-lua-config']

        hostsd._acknowledge_recursor_reload(included, hostsd.PDNS_REC_INSTANCE)
        self.assertEqual(hostsd.PDNS_REC_PENDING['reload-lua-config'], newer)
        hostsd._acknowledge_recursor_reload(
            {'reload-lua-config': newer}, hostsd.PDNS_REC_INSTANCE)
        self.assertFalse(hostsd.PDNS_REC_PENDING)
        hostsd._queue_recursor_reload('reload-lua-config')
        hostsd._acknowledge_recursor_reload(
            {'reload-lua-config': hostsd.PDNS_REC_PENDING['reload-lua-config']},
            'stale-instance')
        self.assertIn('reload-lua-config', hostsd.PDNS_REC_PENDING)

    def test_hostsd_accepts_apply_with_or_without_deferral(self):
        from voluptuous import MultipleInvalid
        from helper import prepare_module

        hostsd = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'services/vyos-hostsd'),
            'dns_filtering_hostsd_apply_test',
        )
        hostsd.validate_schema({'op': 'apply'})
        hostsd.validate_schema({'op': 'apply', 'defer_recursor_reload': True})
        with self.assertRaises(MultipleInvalid):
            hostsd.validate_schema({'op': 'apply', 'defer_recursor_reload': 'yes'})
        with tempfile.TemporaryDirectory() as temporary:
            hostsd.STATE_FILE = Path(temporary) / 'missing' / 'state.json'
            hostsd.PDNS_REC_PENDING.clear()
            self.assertEqual(
                hostsd.handle_message({
                    'op': 'ack_recursor_reload',
                    'reloads': {},
                    'instance': hostsd.PDNS_REC_INSTANCE,
                }),
                {'message': 'Acknowledged recursor reload'},
            )

    def test_conf_mode_acknowledges_deferred_hostsd_reloads_after_resolver_apply(self):
        from contextlib import nullcontext
        from helper import prepare_module
        from unittest.mock import MagicMock

        forwarding = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'conf_mode/service_dns_forwarding.py'),
            'dns_forwarding_ack_test',
        )
        client = MagicMock()
        reloads = {'reload-lua-config': 12}
        reload_instance = 'hostsd-instance'
        config = {
            'filtering_only': False,
            'filtering_config': dns_filtering.normalize_filtering({}),
        }
        events = []
        client.acknowledge_recursor_reload.side_effect = (
            lambda *_: events.append('acknowledge'))

        def systemctl(*args, **_):
            events.append(('systemctl', args))

        def apply_resolver(*_):
            events.append('apply-resolver')
            return client, reloads, reload_instance

        with (patch.object(forwarding.dns_filtering, '_read_desired', return_value=None),
              patch.object(forwarding, '_systemctl', side_effect=systemctl),
              patch.object(forwarding, '_apply_resolver', side_effect=apply_resolver),
              patch.object(forwarding.dns_filtering, 'resolver_is_running', return_value=True),
              patch.object(forwarding.dns_filtering, 'recursor_reload_lock',
                           side_effect=lambda **_: nullcontext())):
            forwarding._apply(config)
        client.acknowledge_recursor_reload.assert_called_once_with(reloads, reload_instance)
        restart = ('systemctl', ('reload-or-restart', 'pdns-recursor.service'))
        self.assertLess(events.index('apply-resolver'), events.index(restart))
        self.assertGreater(events.index('acknowledge'), events.index(restart))

        events.clear()

        def fail_restart(*args, **_):
            events.append(('systemctl', args))
            if args[0] == 'reload-or-restart':
                raise forwarding.ConfigError('resolver restart failed')

        with (patch.object(forwarding.dns_filtering, '_read_desired', return_value=None),
              patch.object(forwarding, '_systemctl', side_effect=fail_restart),
              patch.object(forwarding, '_apply_resolver', side_effect=apply_resolver),
              patch.object(forwarding.dns_filtering, 'resolver_is_running', return_value=True),
              patch.object(forwarding.dns_filtering, 'recursor_reload_lock',
                           side_effect=lambda **_: nullcontext())):
            with self.assertRaisesRegex(forwarding.ConfigError, 'resolver restart failed'):
                forwarding._apply(config)
        self.assertNotIn('acknowledge', events)

    def test_startup_policy_rolls_back_if_deferral_state_cannot_be_saved(self):
        from contextlib import nullcontext
        from helper import prepare_module

        forwarding = prepare_module(
            str(Path(__file__).resolve().parents[1] / 'conf_mode/service_dns_forwarding.py'),
            'dns_forwarding_startup_rollback_test',
        )
        config = {
            'filtering_only': False,
            'filtering_config': dns_filtering.normalize_filtering({
                'block_domain': ['blocked.example'],
            }),
        }
        with (patch.object(forwarding.dns_filtering, '_read_desired', return_value=None),
              patch.object(forwarding, '_systemctl'),
              patch.object(forwarding, '_apply_resolver',
                           return_value=(None, {}, 'instance')),
              patch.object(forwarding.dns_filtering, 'resolver_is_running', return_value=False),
              patch.object(forwarding.dns_filtering, 'boot_policy',
                           side_effect=lambda *_: nullcontext()),
              patch.object(forwarding, '_apply_filtering',
                           side_effect=OSError('deferred state is unwritable')),
              patch.object(forwarding, '_restore_startup_policy') as restore):
            with self.assertRaisesRegex(OSError, 'deferred state is unwritable'):
                forwarding._apply(config)
        restore.assert_called_once()

    def test_failed_recovery_backs_off_instead_of_reloading_every_tick(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            config = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            dns_filtering.prepare(config, store, runtime)
            clock = 1_000.0
            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering.time, 'monotonic', side_effect=lambda: clock),
                  patch.object(dns_filtering, 'reconcile',
                               side_effect=dns_filtering.FilteringError('witness mismatch')) as attempt):
                statuses = [dns_filtering.run_worker(store, runtime)['status']]
                clock += 59
                statuses.append(dns_filtering.run_worker(store, runtime)['status'])
                clock += 1
                statuses.append(dns_filtering.run_worker(store, runtime)['status'])
                clock += 119
                statuses.append(dns_filtering.run_worker(store, runtime)['status'])
            self.assertEqual(statuses, ['recovery-failed', 'recovery-deferred',
                                        'recovery-failed', 'recovery-deferred'])
            self.assertEqual(attempt.call_count, 2)
            with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
                  patch.object(dns_filtering.time, 'monotonic', return_value=clock + 1),
                  patch.object(dns_filtering, 'reconcile', return_value=[])):
                self.assertEqual(dns_filtering.run_worker(store, runtime)['status'], 'reconciled')
            self.assertFalse((runtime / 'recovery.json').exists())

    def test_epoch_change_during_witness_never_reports_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            old_config = dns_filtering.normalize_filtering({})
            new_config = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            dns_filtering.prepare(old_config, store, runtime)

            def dump(_):
                include = (runtime / 'recursor.conf.lua').read_text()
                zones = dns_filtering._lua_zones(include)
                if not zones:
                    raise dns_filtering.FilteringError('rec_control failed: No RPZ zone named vyos-block')
                apex = Path(zones[0][1]).read_bytes().splitlines()[1].split()[1]
                return b'new.example.' + apex + b' 60 IN CNAME .\n'

            with (patch.object(dns_filtering, '_process_epoch', side_effect=['one', 'two', 'two', 'two']),
                  patch.object(dns_filtering, 'socket_output', return_value=b'')):
                with self.assertRaisesRegex(dns_filtering.FilteringError, 'epoch'):
                    dns_filtering.reconcile(new_config, store, runtime, dump, configure=True)
            self.assertEqual(dns_filtering._read_desired(runtime / 'desired.json'), old_config)

    def test_corrupt_objects_do_not_remove_valid_cached_or_local_zones(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = dns_filtering.normalize_filtering({
                'list': {'one': {'url': 'https://example.org/one'},
                         'two': {'url': 'https://example.org/two'}},
                'block_domain': ['local.example'],
            })
            store, runtime = root / 'store', root / 'runtime'
            for name in config['list']:
                dns_filtering.update_list(
                    name, config, store, lambda *_: {'status': 200, 'body': SAMPLE_RPZ})
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            manifest['lists'], manifest['pending'] = manifest['pending'], {}
            (store / 'objects' / manifest['lists']['one']['object']).write_bytes(b'corrupt')
            with self.assertLogs(level='WARNING'):
                zones = dns_filtering._managed_zones(config, manifest, runtime, store)
            self.assertEqual([zone[0] for zone in zones], ['vyos-block', 'two'])
            self.assertEqual(manifest['lists']['one']['last_error']['code'], 'cache-invalid')

    def test_oversized_manifest_does_not_prevent_policy_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            store.mkdir()
            path = store / 'manifest.json'
            path.write_bytes(b' ' * (dns_filtering.MAX_STATE_BYTES + 1))
            config = dns_filtering.normalize_filtering({'block_domain': ['local.example']})
            with (self.assertLogs(level='WARNING'),
                  patch.object(dns_filtering, '_reload_and_verify', return_value='epoch')):
                zones = dns_filtering.reconcile(config, store, runtime, configure=True)
            self.assertEqual([zone[0] for zone in zones], ['vyos-block'])
            self.assertEqual(dns_filtering._load_manifest(path)['process_epoch'], 'epoch')

    def test_malformed_object_reference_does_not_prevent_cache_pruning(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary)
            manifest = dns_filtering._empty_manifest()
            manifest['lists']['broken'] = {'object': ['not-a-filename']}
            path = store / 'manifest.json'
            path.write_text(json.dumps(manifest))
            with self.assertLogs(level='WARNING'):
                manifest = dns_filtering._load_manifest(path)
            self.assertNotIn('broken', manifest['lists'])
            dns_filtering._prune_store(store, manifest)

    def test_withdrawal_flushes_cache_before_removing_desired_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['local.example']})
            dns_filtering.prepare(previous, store, runtime)
            desired = runtime / 'desired.json'

            def reload(*args, flush_cache=False, **kwargs):
                self.assertTrue(flush_cache)
                self.assertEqual(dns_filtering._read_desired(desired), previous)
                return 'epoch'

            with patch.object(dns_filtering, '_reload_and_verify', side_effect=reload):
                dns_filtering.reconcile(dns_filtering.normalize_filtering({}), store, runtime,
                                        configure=True)
            self.assertFalse(desired.exists())

    def test_policy_cache_flush_covers_all_names(self):
        with patch.object(dns_filtering, 'socket_output') as control:
            dns_filtering._flush_policy_cache()
        self.assertEqual(control.call_args.args[0][-2:], ['wipe-cache', '.$'])

    def test_store_rejects_over_budget_update_without_replacing_accepted_data(self):
        settings = {'url': 'https://example.org/rpz', 'max_size': 1}
        config = {'list': {'first': settings, 'second': settings}}

        def fetch(*_):
            return {'status': 200, 'body': SAMPLE_RPZ}

        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary)
            with patch.object(dns_filtering, 'MAX_TOTAL_DOWNLOAD_BYTES', len(SAMPLE_RPZ)):
                dns_filtering.update_list('first', config, store, fetch)
                objects = list((store / 'objects').iterdir())
                with self.assertRaisesRegex(dns_filtering.FilteringError, 'aggregate download'):
                    dns_filtering.update_list('second', config, store, fetch)
            self.assertEqual(list((store / 'objects').iterdir()), objects)
            self.assertEqual(set(dns_filtering._load_manifest(store / 'manifest.json')['pending']),
                             {'first'})

    def test_multiple_large_feeds_are_admitted_without_a_fixed_aggregate_rule_cap(self):
        counts = {
            'sample-feed': 467_562, 'hagezi-tif': 251_428, 'oisd-big': 427_374,
        }
        config = {'list': {name: {'url': f'https://example.org/{name}', 'max_size': 1}
                           for name in counts}}
        parsed = dns_filtering.parse_rpz_bytes(SAMPLE_RPZ)
        result = {'download_bytes': len(SAMPLE_RPZ), 'body_sha256': '0' * 64}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'run'
            manifest_path = store / 'manifest.json'
            with patch.object(dns_filtering, 'canonical_zone', return_value=('example.', SAMPLE_RPZ)):
                for name, count in counts.items():
                    feed = {**parsed, 'rule_count': count}
                    dns_filtering._store_feed(name, config, result, feed, store, None, None, None)
            manifest = dns_filtering._load_manifest(manifest_path)
            zones = dns_filtering._managed_zones(config, manifest, runtime, store,
                                                include_pending=True, publish=False)
            self.assertEqual({name: count for name, _, count, _ in zones},
                             counts)
            self.assertGreater(sum(count for _, _, count, _ in zones), 1_000_000)

    def test_reload_memory_estimate_counts_current_and_replacement_policies(self):
        previous = dns_filtering.render_lua([
            ('old', '/run/old.rpz', 100_000, 'block'),
        ])
        candidate = [('new', '/run/new.rpz', 200_000, 'block')]
        self.assertEqual(
            dns_filtering._activation_memory_required(previous, candidate),
            32 * 1024 * 1024 + 256 * 300_000,
        )
        self.assertEqual(
            dns_filtering._activation_memory_required(previous, candidate, initial_load=True),
            32 * 1024 * 1024 + 256 * 200_000,
        )

    def test_hostsd_reload_memory_check_includes_resident_and_reloaded_zones(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            include = dns_filtering.render_lua([
                ('sample', '/run/sample.rpz', 10_000, 'block'),
            ])
            (runtime / 'recursor.conf.lua').write_text(include, encoding='ascii')
            required = dns_filtering._activation_memory_required(
                include, dns_filtering._lua_zones(include))
            with patch.object(dns_filtering, '_available_memory', return_value=required - 1):
                with self.assertRaisesRegex(dns_filtering.FilteringError, 'memory headroom'):
                    dns_filtering.check_reload_memory(runtime)
            with patch.object(dns_filtering, '_available_memory', return_value=required):
                dns_filtering.check_reload_memory(runtime)

            empty_runtime = runtime / 'empty'
            empty_runtime.mkdir()
            with patch.object(dns_filtering, '_available_memory',
                              side_effect=AssertionError('no RPZ reload needs a memory check')):
                dns_filtering.check_reload_memory(empty_runtime)

    def test_hostsd_reload_memory_guard_counts_policy_before_staged_include(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            previous = dns_filtering.render_lua([
                ('sample', '/run/old.rpz', 500_000, 'block'),
            ])
            candidate = dns_filtering.render_lua([
                ('sample', '/run/new.rpz', 1_000, 'block'),
            ])
            (runtime / 'recursor.conf.lua').write_text(candidate, encoding='ascii')
            (runtime / 'publication.json').write_text(json.dumps({
                'previous': previous,
                'policies': ['vyos-sample'],
            }), encoding='ascii')
            zones = dns_filtering._lua_zones(candidate)
            required = dns_filtering._activation_memory_required(previous, zones)

            with patch.object(dns_filtering, '_available_memory',
                              return_value=required - 1):
                with self.assertRaisesRegex(dns_filtering.FilteringError,
                                            'memory headroom'):
                    with dns_filtering.recursor_reload_guard(runtime):
                        self.fail('staged policy was incorrectly admitted')

            with patch.object(dns_filtering, '_available_memory', return_value=required):
                with dns_filtering.recursor_reload_guard(runtime):
                    pass

    def test_activation_preserves_previous_policy_when_overlap_headroom_is_low(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'runtime'
            previous = dns_filtering.normalize_filtering({'block_domain': ['old.example']})
            candidate = dns_filtering.normalize_filtering({'block_domain': ['new.example']})
            dns_filtering.prepare(previous, store, runtime)
            include = runtime / 'recursor.conf.lua'
            old_include = include.read_bytes()
            required = 32 * 1024 * 1024 + 256 * 2
            with (patch.object(dns_filtering, '_available_memory', return_value=required - 1),
                  patch.object(dns_filtering, '_reload_and_verify') as reload_policy):
                with self.assertRaisesRegex(dns_filtering.FilteringError, 'memory headroom'):
                    dns_filtering.reconcile(candidate, store, runtime, configure=True)
            reload_policy.assert_not_called()
            self.assertEqual(include.read_bytes(), old_include)

    def test_update_keeps_metadata_and_stores_only_canonical_zone(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary)
            settings = {'url': 'https://example.org/rpz', 'max_size': 1}
            config = {'list': {'sample-feed': settings}}

            def fetch(url, max_bytes, etag, last_modified):
                self.assertEqual(max_bytes, 1024 * 1024)
                return {'status': 200, 'body': SAMPLE_RPZ, 'etag': '"v1"',
                        'last_modified': None, 'retry_after': None}

            result = dns_filtering.update_list('sample-feed', config, store, fetch)
            self.assertEqual(result['status'], 'accepted')
            self.assertEqual(result['rule_count'], 2)
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            entry = manifest['pending']['sample-feed']
            self.assertEqual(entry['etag'], '"v1"')
            self.assertNotIn('url', entry)
            self.assertEqual((store / 'objects' / entry['object']).read_bytes()[:6], b'$TTL 6')

    def test_reconcile_rejects_a_stale_desired_generation_before_activation(self):
        config = dns_filtering.normalize_filtering({
            'list': {'sample-feed': {'url': 'https://example.org/rpz'}},
        })
        newer = dns_filtering.normalize_filtering({'block_domain': ['blocked.example']})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / 'runtime'
            runtime.mkdir()
            (runtime / 'desired.json').write_text(
                __import__('json').dumps(newer), encoding='ascii')
            with self.assertRaises(dns_filtering.ConfigurationChangedError):
                dns_filtering.reconcile(
                    config, root / 'store', runtime,
                    dump=lambda _name: self.fail('stale policy must not be loaded'))

    def test_apply_barrier_is_active_only_while_its_transaction_lock_is_held(self):
        with dns_filtering.apply_barrier():
            barrier = dns_filtering._read_apply_barrier()
            self.assertEqual(barrier['pid'], os.getpid())
            self.assertTrue(barrier['token'])
        self.assertIsNone(dns_filtering._read_apply_barrier())

    def test_apply_barrier_recovers_stale_and_corrupt_markers(self):
        marker = dns_filtering.BARRIER_FILE
        marker.parent.mkdir(parents=True, exist_ok=True)
        dns_filtering._write_json(marker, {
            'pid': os.getpid(), 'start_time': '1', 'boot_id': 'boot', 'token': 'stale',
        })
        self.assertIsNone(dns_filtering._read_apply_barrier())
        self.assertFalse(marker.exists())

        with self.assertRaisesRegex(dns_filtering.FilteringError, 'barrier is corrupt'):
            with dns_filtering.apply_barrier():
                marker.write_bytes(b'{')
        self.assertTrue(marker.exists())
        self.assertIsNone(dns_filtering._read_apply_barrier())
        self.assertFalse(marker.exists())

    def test_apply_barrier_cleanup_lock_failure_does_not_block_future_workers(self):
        real_lock = dns_filtering.publication_lock
        calls = 0

        @contextmanager
        def fail_cleanup_lock(timeout=dns_filtering.LOCK_TIMEOUT):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise dns_filtering.FilteringError('cleanup lock failed')
            with real_lock(timeout):
                yield

        with patch.object(dns_filtering, 'publication_lock', fail_cleanup_lock):
            with self.assertRaisesRegex(dns_filtering.FilteringError, 'cleanup lock failed'):
                with dns_filtering.apply_barrier():
                    pass
        self.assertTrue(dns_filtering.BARRIER_FILE.exists())
        self.assertIsNone(dns_filtering._read_apply_barrier())
        self.assertFalse(dns_filtering.BARRIER_FILE.exists())

    def test_apply_barrier_waits_for_reload_admission_lock(self):
        lock_requested = threading.Event()
        allow_lock = threading.Event()
        barrier_entered = threading.Event()
        failures = []

        @contextmanager
        def held_reload_lock(timeout):
            self.assertEqual(timeout, dns_filtering.ACTIVATION_TIMEOUT
                             + dns_filtering.LOCK_TIMEOUT)
            lock_requested.set()
            if not allow_lock.wait(5):
                raise TimeoutError('test did not release reload lock')
            yield

        def apply():
            try:
                with dns_filtering.apply_barrier():
                    barrier_entered.set()
            except Exception as error:
                failures.append(error)

        with patch.object(dns_filtering, 'recursor_reload_lock', held_reload_lock):
            worker = threading.Thread(target=apply)
            worker.start()
            self.assertTrue(lock_requested.wait(5))
            self.assertIsNone(dns_filtering._read_apply_barrier())
            self.assertFalse(barrier_entered.is_set())
            allow_lock.set()
            self.assertTrue(barrier_entered.wait(5))
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertIsNone(dns_filtering._read_apply_barrier())

    def test_publication_lock_and_control_output_have_deadlines(self):
        with dns_filtering.publication_lock():
            with self.assertRaisesRegex(dns_filtering.FilteringError, 'Timed out'):
                with dns_filtering.publication_lock(timeout=0):
                    self.fail('Second lock holder was admitted')
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'oversized'):
            dns_filtering.socket_output(
                [sys.executable, '-c', 'print("x" * 4096)'], max_output=1024, timeout=2)
        with self.assertRaisesRegex(dns_filtering.FilteringError, 'could not complete'):
            dns_filtering.socket_output(
                [sys.executable, '-c', 'import time; time.sleep(5)'], timeout=0.1)

    def test_activation_and_withdrawal_pass_native_control_timeouts(self):
        def control(argv, _target, timeout, _max_output):
            options, command = argv[2], argv[3:]
            self.assertEqual(options, f'--timeout={int(timeout)}')
            if command == ['dump-rpz', 'vyos-old', '-']:
                self.assertEqual(timeout, 17.5)
                raise dns_filtering.FilteringError('rec_control failed: No RPZ zone named vyos-old')
            self.assertEqual(command, ['reload-lua-config'])
            self.assertEqual(timeout, 60)

        with (patch.object(dns_filtering, '_process_epoch', return_value='epoch'),
              patch.object(dns_filtering, '_check_deadline', side_effect=[119, 17.5, 10]),
              patch.object(dns_filtering, '_control_output', side_effect=control) as output):
            self.assertEqual(dns_filtering._reload_and_verify(
                [], {'vyos-old'}, dns_filtering._zone_dump), 'epoch')
            self.assertEqual(output.call_count, 2)

    def test_desired_state_round_trips_maximum_local_rules(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            names = [f'{i:04d}.{"a" * 63}.{"b" * 63}.{"c" * 63}.example'
                     for i in range(dns_filtering.MAX_LOCAL_RULES)]
            config = {'allow_domain': names, 'block_domain': names}
            dns_filtering.prepare(config, root / 'store', root / 'run', publish=False)
            self.assertEqual(dns_filtering._read_desired(root / 'run' / 'desired.json'),
                             dns_filtering.normalize_filtering(config))

    def test_feed_transport_rejects_ambiguous_framing_and_truncation(self):
        from io import BytesIO

        class Response(BytesIO):
            status = 200

            def __init__(self, headers, body):
                super().__init__(body)
                self.headers = headers

            def getheader(self, name, default=None):
                return self.headers.get(name, default)

        cases = (({'Content-Length': '4', 'Transfer-Encoding': 'chunked'}, b'abcd', 'framing'),
                 ({'Content-Length': '4'}, b'ab', 'before Content-Length'),
                 ({}, b'abcde', 'download limit'))
        with patch.object(dns_filtering, '_PinnedHTTPSConnection') as connection:
            for headers, body, message in cases:
                with self.subTest(message=message):
                    connection.return_value.getresponse.return_value = Response(headers, body)
                    with self.assertRaisesRegex(dns_filtering.FilteringError, message):
                        dns_filtering.fetch_url('https://example.org/rpz', 4)

    def test_feed_transport_uses_bounded_retry_after_and_public_addresses(self):
        self.assertEqual(dns_filtering._retry_after('Sun, 13 Sep 2020 12:28:40 GMT',
                                                   1_600_000_000), 120)
        self.assertIsNone(dns_filtering._retry_after('not a date'))
        for address in ('127.0.0.1', '100.64.0.1', '224.0.0.1', '::ffff:8.8.8.8',
                        'fe80::1', '3fff::1'):
            with self.subTest(address=address):
                self.assertFalse(dns_filtering._is_public_address(address))
        self.assertTrue(dns_filtering._is_public_address('8.8.8.8'))
        self.assertTrue(dns_filtering._is_public_address('2001:4860:4860::8888'))

    def test_manual_queue_deduplicates_names_and_preserves_distinct_requests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / 'run'
            config = {'list': {name: {'url': 'https://example.org/rpz'}
                               for name in ('sample-feed', 'malware')}}
            dns_filtering.prepare(config, root / 'store', runtime, publish=False)
            self.assertEqual(dns_filtering.queue_update('sample-feed', runtime), 'queued')
            self.assertEqual(dns_filtering.queue_update('sample-feed', runtime), 'already queued')
            self.assertEqual(dns_filtering.queue_update('malware', runtime), 'queued')
            queue = json.loads((runtime / 'manual-update.json').read_text(encoding='ascii'))
            self.assertEqual(queue['names'], ['sample-feed', 'malware'])

    def test_manual_spacing_does_not_consume_request_or_starve_due_feed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'run'
            config = dns_filtering.normalize_filtering({
                'list': {name: {'url': f'https://example.org/{name}'}
                         for name in ('recent', 'due')},
            })
            dns_filtering.prepare(config, store, runtime, publish=False)
            dns_filtering.queue_update('recent', runtime)
            manifest = dns_filtering._empty_manifest()
            manifest['process_epoch'] = 'epoch'
            manifest['lists']['recent'] = {
                'url_hash': dns_filtering._url_hash(config['list']['recent']),
                'last_attempt_at': 9_975,
            }
            dns_filtering._write_json(store / 'manifest.json', manifest)

            def fetch(url, *_):
                self.assertEqual(url, 'https://example.org/due')
                raise dns_filtering.FeedHTTPError(429, 720)

            with patch.object(dns_filtering, '_process_epoch', return_value='epoch'):
                result = dns_filtering.run_worker(store, runtime, fetch=fetch, now=10_000)
            self.assertEqual((result['name'], result['status']), ('due', 'failed'))
            self.assertEqual(json.loads((runtime / 'manual-update.json').read_text())['names'],
                             ['recent'])
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            self.assertEqual(manifest['lists']['due']['retry_after'], 720)

    def test_fetch_from_retired_config_generation_is_fenced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, runtime = root / 'store', root / 'run'
            config = dns_filtering.normalize_filtering({
                'list': {'same': {'url': 'https://example.org/rpz'}},
            })
            dns_filtering.prepare(config, store, runtime, publish=False)
            desired = runtime / 'desired.json'
            _, generation = dns_filtering._read_snapshot(desired)

            def fetch(*_):
                dns_filtering.prepare({}, store, runtime, publish=False)
                dns_filtering.prepare(config, store, runtime, publish=False)
                return {'status': 200, 'body': SAMPLE_RPZ}

            with self.assertRaises(dns_filtering.ConfigurationChangedError):
                dns_filtering.update_list('same', config, store, fetch,
                                          desired_path=desired, generation=generation)
            self.assertFalse(dns_filtering._load_manifest(store / 'manifest.json')['pending'])

    def test_304_requires_matching_valid_local_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary)
            settings = {'url': 'https://example.org/rpz', 'max_size': 1}
            config = {'list': {'sample-feed': settings}}

            def not_modified(url, max_bytes, etag=None, last_modified=None):
                return {'status': 304, 'body': b'', 'etag': etag,
                        'last_modified': last_modified, 'retry_after': None}

            with self.assertRaisesRegex(dns_filtering.FilteringError, 'without an accepted'):
                dns_filtering.update_list('sample-feed', config, store, not_modified)

    def test_304_retry_cannot_start_after_the_refresh_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dns_filtering.normalize_filtering({
                'list': {'test': {'url': 'https://example.org/rpz'}},
            })
            clock = 100

            def fetch(*_):
                nonlocal clock
                clock += dns_filtering.FETCH_TOTAL_TIMEOUT
                return {'status': 304, 'body': b''}

            with (patch.object(dns_filtering.time, 'monotonic', side_effect=lambda: clock),
                  self.assertRaisesRegex(dns_filtering.FilteringError, 'deadline exceeded')):
                dns_filtering.update_list('test', config, Path(temporary), fetch)
            self.assertEqual(clock, 100 + dns_filtering.FETCH_TOTAL_TIMEOUT)

    def test_304_refreshes_only_a_matching_verified_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary)
            settings = {'url': 'https://example.org/rpz', 'max_size': 1}
            config = {'list': {'sample-feed': settings}}

            def fetch(url, max_bytes, etag=None, last_modified=None):
                return {'status': 200, 'body': SAMPLE_RPZ, 'etag': '"v1"',
                        'last_modified': None, 'retry_after': None}

            dns_filtering.update_list('sample-feed', config, store, fetch)
            manifest = dns_filtering._load_manifest(store / 'manifest.json')
            manifest['lists']['sample-feed'] = manifest['pending'].pop('sample-feed')
            (store / 'manifest.json').write_text(json.dumps(manifest), encoding='ascii')

            def not_modified(url, max_bytes, etag=None, last_modified=None):
                self.assertEqual(etag, '"v1"')
                return {'status': 304, 'body': b'', 'etag': etag,
                        'last_modified': last_modified, 'retry_after': None}

            result = dns_filtering.update_list('sample-feed', config, store, not_modified)
            self.assertEqual(result, {'status': 'unchanged', 'rule_count': 2})

    def test_atomic_write_rejects_symlink_parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real = root / 'real'
            real.mkdir()
            alias = root / 'alias'
            alias.symlink_to(real, target_is_directory=True)
            with self.assertRaisesRegex(dns_filtering.FilteringError, 'symlink'):
                dns_filtering._atomic_write(alias / 'manifest.json', b'{}')

    def test_retry_backoff_is_bounded(self):
        self.assertEqual(dns_filtering.retry_delay(1), 60)
        self.assertEqual(dns_filtering.retry_delay(6), 1800)
        self.assertEqual(dns_filtering.retry_delay(99), 1800)
        self.assertEqual(dns_filtering.retry_delay(4, 3600, 1), 3600)
        self.assertEqual(dns_filtering.retry_delay(4, 'invalid', 5), 480)

    def test_update_interval_is_scheduled_in_hours(self):
        settings = {'url': 'https://example.org/rpz', 'update_interval': 2}
        entry = {'url_hash': dns_filtering._url_hash(settings),
                 'last_attempt_at': 10_000, 'attempt_monotonic': 100,
                 'attempt_boot_id': 'boot'}
        due = dns_filtering._refresh_due(
            'sample', settings, entry, 10_000, 100, 'boot')
        self.assertGreaterEqual(due - 10_000, 2 * 3600)
        self.assertLessEqual(due - 10_000, 2 * 3600 + 60)

    def test_error_text_redacts_urls_and_control_characters(self):
        message = dns_filtering._safe_error_text(
            'request https://feed.example/list?token=secret\r\nfailed')
        self.assertNotIn('secret', message)
        self.assertNotIn('\r', message)
        self.assertIn('[URL]', message)

    def test_first_feed_failure_is_visible_for_the_current_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            url = 'https://feed.example/list'
            url_hash = dns_filtering.hashlib.sha256(url.encode()).hexdigest()
            dns_filtering._record_failure(
                'sample-feed', dns_filtering.FilteringError(
                    'HTTP 503 from https://feed.example/list?token=secret'),
                url_hash, Path(temporary))
            entry = dns_filtering._load_manifest(
                Path(temporary) / 'manifest.json')['lists']['sample-feed']
        self.assertEqual(entry['url_hash'], url_hash)
        self.assertEqual(entry['consecutive_failures'], 1)
        self.assertNotIn('secret', entry['last_error']['message'])


if __name__ == '__main__':
    unittest.main()
