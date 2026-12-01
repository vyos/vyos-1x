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

import os
import tempfile
import unittest

from helper import prepare_module
from vyos.configtree import ConfigTree

_here = os.path.dirname(__file__)

dns_dynamic_5_to_6 = prepare_module(
    os.path.join(_here, '../migration-scripts/dns-dynamic/5-to-6'),
    'dns_dynamic_5_to_6',
)


class TestDNSDynamicMigration5to6(unittest.TestCase):
    def setUp(self):
        self.parse = dns_dynamic_5_to_6.parse_tsig_key_file

    def _write(self, content):
        with tempfile.NamedTemporaryFile(mode='w', delete=False) as f:
            f.write(content)
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_named_conf_style_key_is_parsed(self):
        path = self._write(
            'key "vyos-tsig" {\n'
            '\talgorithm hmac-sha256;\n'
            '\tsecret "c3VwZXJzZWNyZXRrZXk=";\n'
            '};\n'
        )
        self.assertEqual(
            self.parse(path), ('vyos-tsig', 'sha256', 'c3VwZXJzZWNyZXRrZXk=')
        )

    def test_uppercase_algorithm_and_extra_whitespace(self):
        # tsig-keygen/older BIND tools may emit e.g. "HMAC-MD5", and
        # whitespace/formatting can vary
        path = self._write(
            'key "rndc-key" { algorithm HMAC-MD5;   secret "aGVsbG8=";};'
        )
        self.assertEqual(self.parse(path), ('rndc-key', 'md5', 'aGVsbG8='))

    def test_algorithm_without_hmac_prefix(self):
        path = self._write('key "plainalgo" { algorithm sha512; secret "aGVsbG8="; };')
        self.assertEqual(self.parse(path), ('plainalgo', 'sha512', 'aGVsbG8='))

    def test_reversed_order_and_quoted_algorithm(self):
        path = self._write(
            'key "reordered" {\n\tsecret "aGVsbG8=";\n\talgorithm "hmac-sha384";\n};\n'
        )
        self.assertEqual(self.parse(path), ('reordered', 'sha384', 'aGVsbG8='))

    def test_invalid_base64_secret_returns_none(self):
        path = self._write(
            'key "badsecret" { algorithm hmac-sha256; secret "not base64!"; };'
        )
        self.assertIsNone(self.parse(path))

    def test_non_utf8_file_returns_none(self):
        with tempfile.NamedTemporaryFile(mode='wb', delete=False) as f:
            f.write(b'key "k" { algorithm hmac-sha256; secret "\xff\xfe"; };')
        self.addCleanup(os.unlink, f.name)
        self.assertIsNone(self.parse(f.name))

    def test_non_ascii_secret_returns_none(self):
        path = self._write('key "k" { algorithm hmac-sha256; secret "\u00e9"; };')
        self.assertIsNone(self.parse(path))

    def test_commented_out_key_is_ignored(self):
        live = 'key "live" { algorithm hmac-sha256; secret "bmV3"; };\n'
        retired = 'key "retired" { algorithm hmac-sha256; secret "b2xk"; };'
        for commented in (f'# {retired}\n', f'// {retired}\n', f'/* {retired} */\n'):
            path = self._write(commented + live)
            self.assertEqual(self.parse(path), ('live', 'sha256', 'bmV3'), commented)

    def test_commented_out_secret_is_ignored(self):
        path = self._write(
            'key "k" {\n\talgorithm hmac-sha256;\n'
            '\t# secret "b2xk";\n\tsecret "bmV3";\n};\n'
        )
        self.assertEqual(self.parse(path), ('k', 'sha256', 'bmV3'))

    def test_double_slash_inside_secret_is_kept(self):
        path = self._write('key "k" { algorithm hmac-sha256; secret "ab//cd=="; };')
        self.assertEqual(self.parse(path), ('k', 'sha256', 'ab//cd=='))

    def test_multiple_active_keys_returns_none(self):
        path = self._write(
            'key "a" { algorithm hmac-sha256; secret "bmV3"; };\n'
            'key "b" { algorithm hmac-sha256; secret "b2xk"; };\n'
        )
        self.assertIsNone(self.parse(path))

    def test_canonical_md5_name(self):
        for alg in (
            'hmac-md5.sig-alg.reg.int',
            'hmac-md5.sig-alg.reg.int.',
            '"HMAC-MD5.SIG-ALG.REG.INT"',
        ):
            path = self._write(f'key "k" {{ algorithm {alg}; secret "aGVsbG8="; }};')
            self.assertEqual(self.parse(path), ('k', 'md5', 'aGVsbG8='), alg)

    def test_missing_file_returns_none(self):
        self.assertIsNone(self.parse('/does/not/exist/foo.key'))

    def test_unrelated_content_returns_none(self):
        # e.g. a config.boot or otherwise unrelated file
        path = self._write('system {\n\thost-name vyos\n}\n')
        self.assertIsNone(self.parse(path))

    def test_unsupported_algorithm_returns_none(self):
        path = self._write('key "badalgo" { algorithm hmac-sha3; secret "aGVsbG8="; };')
        self.assertIsNone(self.parse(path))

    def test_dotted_key_name(self):
        # ddns-confgen -z/-s default: ddns-key.<zone>
        path = self._write(
            'key "ddns-key.example.com" { algorithm hmac-sha256; secret "aGVsbG8="; };'
        )
        self.assertEqual(
            self.parse(path), ('ddns-key.example.com', 'sha256', 'aGVsbG8=')
        )

    def test_key_name_with_disallowed_characters_returns_none(self):
        for name in ('bad/name', 'name\n'):
            path = self._write(
                f'key "{name}" {{ algorithm hmac-sha256; secret "aGVsbG8="; }};'
            )
            self.assertIsNone(self.parse(path), repr(name))

    def test_dnssec_keygen_private_file_returns_none(self):
        # The other format ddclient documents (a dnssec-keygen key pair)
        # does not match the named.conf-style block and cannot be
        # recovered from a single file
        path = self._write(
            'Private-key-format: v1.3\nAlgorithm: 163 (HMAC_SHA256)\nKey: aGVsbG8=\n'
        )
        self.assertIsNone(self.parse(path))

    def _migrate(self, service, protocol, key_file):
        ct = ConfigTree(
            f'service {{\n dns {{\n  dynamic {{\n   name {service} {{\n'
            f'    key {key_file}\n    protocol {protocol}\n   }}\n  }}\n }}\n}}\n'
        )
        dns_dynamic_5_to_6.migrate(ct)
        return ct, dns_dynamic_5_to_6.base_path + [service]

    def test_migrate_converts_nsupdate_key_file(self):
        path = self._write(
            'key "vyos-tsig" { algorithm hmac-sha256; secret "aGVsbG8="; };'
        )
        ct, svc = self._migrate('ns', 'nsupdate', path)
        self.assertFalse(ct.exists(svc + ['key']))
        tsig = svc + ['tsig-key', 'vyos-tsig']
        self.assertEqual(ct.return_value(tsig + ['algorithm']), 'sha256')
        self.assertEqual(ct.return_value(tsig + ['secret']), 'aGVsbG8=')

    def test_migrate_removes_unconvertible_nsupdate_service(self):
        ct, svc = self._migrate('ns', 'nsupdate', '/does/not/exist/foo.key')
        self.assertFalse(ct.exists(svc))

    def test_migrate_keeps_other_protocol_with_stray_key(self):
        # 'key' was never rejected for non-nsupdate protocols - a working
        # service must survive with only the stray leaf dropped
        ct, svc = self._migrate('cf', 'cloudflare', '/does/not/exist/foo.key')
        self.assertEqual(ct.return_value(svc + ['protocol']), 'cloudflare')
        self.assertFalse(ct.exists(svc + ['key']))
        self.assertFalse(ct.exists(svc + ['tsig-key']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
