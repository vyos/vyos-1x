#!/usr/bin/env python3
#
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

import re
import subprocess
import unittest

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.template import bracketize_ipv6
from vyos.utils.file import read_file
from vyos.utils.process import process_named_running

PDNS_REC_RUN_DIR = '/run/pdns-recursor'
CONFIG_FILE = f'{PDNS_REC_RUN_DIR}/recursor.conf'
PDNS_REC_LUA_CONF_FILE = f'{PDNS_REC_RUN_DIR}/recursor.conf.lua'
FORWARD_FILE = f'{PDNS_REC_RUN_DIR}/recursor.forward-zones.conf'
HOSTSD_FILE = f'{PDNS_REC_RUN_DIR}/recursor.vyos-hostsd.conf.lua'
PROCESS_NAME= 'pdns_recursor'

base_path = ['service', 'dns', 'forwarding']

allow_from = ['192.0.2.0/24', '2001:db8::/32']
listen_adress = ['127.0.0.1', '::1']

def get_config_value(key, file=CONFIG_FILE):
    tmp = read_file(file)
    tmp = re.findall(r'\n{}=+(.*)'.format(key), tmp)
    return tmp[0]

class TestServicePowerDNS(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestServicePowerDNS, cls).setUpClass()
        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)

    def setUp(self):
        # always forward to base class
        super().setUp()
        for network in allow_from:
            self.cli_set(base_path + ['allow-from', network])
        for address in listen_adress:
            self.cli_set(base_path + ['listen-address', address])

    def tearDown(self):
        was_running = process_named_running(PROCESS_NAME)
        try:
            self.cli_delete(base_path)
            self.cli_commit()
            self.assertFalse(process_named_running(PROCESS_NAME))
            self.assertTrue(was_running)
        finally:
            super().tearDown()

    def test_filtering_reload_and_removal_preserve_resolver(self):
        zone = 'dns-filtering.example'
        name = f'ads.{zone}'
        underscored_name = f'_dmarc.{zone}'
        exception = f'needed.{zone}'
        nonexistent = f'missing.{zone}'
        wildcard_base = f'sub.{zone}'
        wildcard_name = f'nested.{wildcard_base}'
        self.cli_set(base_path + ['allow-from', '127.0.0.1/32'])
        for record in ('ads', '_dmarc', 'needed', 'sub', 'nested.sub'):
            self.cli_set(base_path + ['authoritative-domain', zone, 'records',
                                      'a', record, 'address', '192.0.2.10'])
        self.cli_commit()
        filtering = base_path + ['filtering']

        def check_answer(qname, status, blocked=False):
            answer = subprocess.check_output(
                ['dig', '@127.0.0.1', qname, 'A', '+edns=0', '+tries=1',
                 '+time=1', '+noall', '+comments'], text=True, timeout=3)
            self.assertIn(f'status: {status},', answer)
            self.assertEqual(bool(re.search(r'^; EDE: 15\b', answer, re.MULTILINE)),
                             blocked, answer)

        def control(*args):
            return subprocess.check_output(
                ['sudo', '-n', 'rec_control', f'--config-dir={PDNS_REC_RUN_DIR}', *args],
                stderr=subprocess.STDOUT, text=True, timeout=10)

        def pid():
            return subprocess.check_output(
                ['systemctl', 'show', '--property=MainPID', '--value', 'pdns-recursor.service'],
                text=True, timeout=10).strip()

        previous = pid()
        self.assertNotIn(previous, ('0', ''))
        check_answer(name, 'NOERROR')
        check_answer(wildcard_name, 'NOERROR')
        self.cli_set(filtering + ['block-domain', name])
        self.cli_set(filtering + ['block-domain', underscored_name])
        self.cli_set(filtering + ['block-domain', exception])
        self.cli_set(filtering + ['block-domain', f'*.{wildcard_base}'])
        self.cli_set(filtering + ['allow-domain', exception])
        self.cli_commit()
        self.assertEqual(pid(), previous)
        self.assertIn(f'{name}.', control('dump-rpz', 'vyos-block', '-'))
        self.assertIn(f'{underscored_name}.', control('dump-rpz', 'vyos-block', '-'))
        check_answer(name, 'NXDOMAIN', blocked=True)
        check_answer(underscored_name, 'NXDOMAIN', blocked=True)
        check_answer(exception, 'NOERROR')
        check_answer(nonexistent, 'NXDOMAIN')
        check_answer(wildcard_base, 'NOERROR')
        check_answer(wildcard_name, 'NXDOMAIN', blocked=True)
        check_answer(name, 'NXDOMAIN', blocked=True)
        self.cli_delete(filtering)
        self.cli_commit()
        self.assertEqual(pid(), previous)
        check_answer(name, 'NOERROR')
        check_answer(wildcard_name, 'NOERROR')
        with self.assertRaises(subprocess.CalledProcessError) as error:
            control('dump-rpz', 'vyos-block', '-')
        self.assertIn('No RPZ zone named vyos-block', error.exception.output)

        self.cli_set(filtering + ['block-domain', name])
        self.cli_commit()
        check_answer(name, 'NXDOMAIN', blocked=True)
        subprocess.run(['sudo', '-n', 'systemctl', 'stop', 'pdns-recursor.service'],
                       check=True, timeout=30)
        self.assertEqual(pid(), '0')
        self.cli_delete(filtering)
        self.cli_commit()
        self.assertNotIn(pid(), ('0', ''))
        check_answer(name, 'NOERROR')
        with self.assertRaises(subprocess.CalledProcessError) as error:
            control('dump-rpz', 'vyos-block', '-')
        self.assertIn('No RPZ zone named vyos-block', error.exception.output)

    def test_filtering_list_limits_fit_the_aggregate_download_budget(self):
        list_path = base_path + ['filtering', 'list']
        for index in range(8):
            entry = list_path + [f'feed-{index}']
            self.cli_set(entry + ['url', 'https://example.org/rpz'])
            self.cli_set(entry + ['disable'])
        self.cli_commit()

        self.cli_set(list_path + ['feed-0', 'max-size', '9'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_basic_forwarding(self):
        # Check basic DNS forwarding settings
        cache_size = '20'
        negative_ttl = '120'

        # remove code from setUp() as in this test-case we validate the proper
        # handling of assertions when specific CLI nodes are missing
        self.cli_delete(base_path)

        self.cli_set(base_path + ['cache-size', cache_size])
        self.cli_set(base_path + ['negative-ttl', negative_ttl])

        # check validate() - allow from must be defined
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        for network in allow_from:
            self.cli_set(base_path + ['allow-from', network])

        # check validate() - listen-address must be defined
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        for address in listen_adress:
            self.cli_set(base_path + ['listen-address', address])

        # configure DNSSEC
        self.cli_set(base_path + ['dnssec', 'validate'])

        # Do not use local /etc/hosts file in name resolution
        self.cli_set(base_path + ['ignore-hosts-file'])

        # commit changes
        self.cli_commit()

        # Check configured cache-size
        tmp = get_config_value('max-cache-entries')
        self.assertEqual(tmp, cache_size)

        # Networks allowed to query this server
        tmp = get_config_value('allow-from')
        self.assertEqual(tmp, ','.join(allow_from))

        # Addresses to listen for DNS queries
        tmp = get_config_value('local-address')
        self.assertEqual(tmp, ','.join(listen_adress))

        # Maximum amount of time negative entries are cached
        tmp = get_config_value('max-negative-ttl')
        self.assertEqual(tmp, negative_ttl)

        # Do not use local /etc/hosts file in name resolution
        tmp = get_config_value('export-etc-hosts')
        self.assertEqual(tmp, 'no')

        # RFC1918 addresses are looked up by default
        tmp = get_config_value('serve-rfc1918')
        self.assertEqual(tmp, 'yes')

        # verify default port configuration
        tmp = get_config_value('local-port')
        self.assertEqual(tmp, '53')

    # PowerDNS cache-related recursor options
    def test_recursor_cache_options(self):
        ttl_percent = '10'
        nothing_below_nxdomain = 'yes'
        minimum_ttl_override = '30'

        self.cli_set(base_path + ['ttl-percent', ttl_percent])
        self.cli_set(base_path + ['nothing-below-nxdomain', nothing_below_nxdomain])
        self.cli_set(base_path + ['minimum-ttl-override', minimum_ttl_override])

        self.cli_commit()

        self.assertEqual(get_config_value('refresh-on-ttl-perc'), ttl_percent)
        self.assertEqual(get_config_value('nothing-below-nxdomain'), nothing_below_nxdomain)
        self.assertEqual(get_config_value('minimum-ttl-override'), minimum_ttl_override)

    def test_nothing_below_nxdomain(self):
        for option in ['no', 'dnssec', 'yes']:
            self.cli_set(base_path + ['nothing-below-nxdomain', option])
            self.cli_commit()
            self.assertEqual(get_config_value('nothing-below-nxdomain'), option)

    def test_dnssec(self):
        # DNSSEC option testing
        options = ['off', 'process-no-validate', 'process', 'log-fail', 'validate']
        for option in options:
            self.cli_set(base_path + ['dnssec', option])

            # commit changes
            self.cli_commit()

            tmp = get_config_value('dnssec')
            self.assertEqual(tmp, option)

    def test_external_nameserver(self):
        # Externe Domain Name Servers (DNS) addresses
        nameservers = {'192.0.2.1': {}, '192.0.2.2': {'port': '53'}, '2001:db8::1': {'port': '853'}}
        for h,p in nameservers.items():
            if 'port' in p:
                self.cli_set(base_path + ['name-server', h, 'port', p['port']])
            else:
                self.cli_set(base_path + ['name-server', h])

        # commit changes
        self.cli_commit()

        tmp = get_config_value(r'\+.', file=FORWARD_FILE)
        canonical_entries = [(lambda h, p: f"{bracketize_ipv6(h)}:{p['port'] if 'port' in p else 53}")(h, p)
                             for (h, p) in nameservers.items()]
        self.assertEqual(tmp, ', '.join(canonical_entries))

        # Do not use local /etc/hosts file in name resolution
        # default: yes
        tmp = get_config_value('export-etc-hosts')
        self.assertEqual(tmp, 'yes')

    def test_domain_forwarding(self):
        domains = ['vyos.io', 'vyos.net', 'vyos.com']
        nameservers = {'192.0.2.1': {}, '192.0.2.2': {'port': '53'}, '2001:db8::1': {'port': '853'}}
        for domain in domains:
            for h,p in nameservers.items():
                if 'port' in p:
                    self.cli_set(base_path + ['domain', domain, 'name-server', h, 'port', p['port']])
                else:
                    self.cli_set(base_path + ['domain', domain, 'name-server', h])

            # Test 'recursion-desired' flag for only one domain
            if domain == domains[0]:
                self.cli_set(base_path + ['domain', domain, 'recursion-desired'])

            # Test 'negative trust anchor' flag for the second domain only
            if domain == domains[1]:
                self.cli_set(base_path + ['domain', domain, 'addnta'])

        # commit changes
        self.cli_commit()

        # Test configured name-servers
        hosts_conf = read_file(HOSTSD_FILE)
        for domain in domains:
            # Test 'recursion-desired' flag for the first domain only
            if domain == domains[0]: key =f'\+{domain}'
            else: key =f'{domain}'
            tmp = get_config_value(key, file=FORWARD_FILE)
            canonical_entries = [(lambda h, p: f"{bracketize_ipv6(h)}:{p['port'] if 'port' in p else 53}")(h, p)
                        for (h, p) in nameservers.items()]
            self.assertEqual(tmp, ', '.join(canonical_entries))

            # Test 'negative trust anchor' flag for the second domain only
            if domain == domains[1]:
                self.assertIn(f'addNTA("{domain}", "static")', hosts_conf)

    def test_no_rfc1918_forwarding(self):
        self.cli_set(base_path + ['no-serve-rfc1918'])

        # commit changes
        self.cli_commit()

        # verify configuration
        tmp = get_config_value('serve-rfc1918')
        self.assertEqual(tmp, 'no')

    def test_dns64(self):
        dns_prefix = '64:ff9b::/96'
        # Check dns64-prefix - must be prefix /96
        self.cli_set(base_path + ['dns64-prefix', '2001:db8:aabb::/64'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(base_path + ['dns64-prefix', dns_prefix])

        # commit changes
        self.cli_commit()

        # verify dns64-prefix configuration
        tmp = get_config_value('dns64-prefix')
        self.assertEqual(tmp, dns_prefix)

    def test_recursion_exclude_address(self):
        recursion_exclude_address = [
            '198.18.0.0/15',
            '!127.0.0.0/8',
            '2001:db8:ffff::1',
            '!2001:db8::/32',
        ]
        for network in recursion_exclude_address:
            self.cli_set(base_path + ['recursion-exclude-address', network])

        self.cli_commit()

        self.assertEqual(
            get_config_value(r'dont-query\+'), ','.join(recursion_exclude_address)
        )

        # Removing all configured values must remove the incremental setting,
        # allowing PowerDNS to use its native defaults again.
        self.cli_delete(base_path + ['recursion-exclude-address'])
        self.cli_commit()
        config = read_file(CONFIG_FILE)
        self.assertNotIn('\ndont-query=', config)
        self.assertNotIn('\ndont-query+=', config)

    def test_recursion_exclude_address_conflicting_entry_order(self):
        self.cli_set(base_path + ['recursion-exclude-address', '1.0.0.0/8'])
        self.cli_set(base_path + ['recursion-exclude-address', '!1.0.0.0/8'])
        self.cli_commit()
        self.assertEqual(get_config_value(r'dont-query\+'), '1.0.0.0/8,!1.0.0.0/8')

        self.cli_delete(base_path + ['recursion-exclude-address'])
        self.cli_commit()

        self.cli_set(base_path + ['recursion-exclude-address', '!1.0.0.0/8'])
        self.cli_set(base_path + ['recursion-exclude-address', '1.0.0.0/8'])
        self.cli_commit()
        self.assertEqual(get_config_value(r'dont-query\+'), '!1.0.0.0/8,1.0.0.0/8')

    def test_exclude_throttle_adress(self):
        exclude_throttle_adress_examples = [
            '192.168.128.255',
            '10.0.0.0/25',
            '2001:db8:85a3:8d3:1319:8a2e:370:7348',
            '64:ff9b::/96'
        ]
        for exclude_throttle_adress in exclude_throttle_adress_examples:
            self.cli_set(base_path + ['exclude-throttle-address', exclude_throttle_adress])

        # commit changes
        self.cli_commit()

        # verify dont-throttle-netmasks configuration
        tmp = get_config_value('dont-throttle-netmasks')
        self.assertEqual(tmp, ','.join(exclude_throttle_adress_examples))

    def test_serve_stale_extension(self):
        server_stale = '20'
        self.cli_set(base_path + ['serve-stale-extension', server_stale])
        # commit changes
        self.cli_commit()
        # verify configuration
        tmp = get_config_value('serve-stale-extensions')
        self.assertEqual(tmp, server_stale)

    def test_listening_port(self):
        # We can listen on a different port compared to '53' but only one at a time
        for port in ['10053', '10054']:
            self.cli_set(base_path + ['port', port])
            # commit changes
            self.cli_commit()
            # verify local-port configuration
            tmp = get_config_value('local-port')
            self.assertEqual(tmp, port)

    def test_ecs_add_for(self):
        options = ['0.0.0.0/0', '!10.0.0.0/8', 'fc00::/7', '!fe80::/10']
        for param in options:
            self.cli_set(base_path + ['options', 'ecs-add-for', param])

        # commit changes
        self.cli_commit()
        # verify ecs_add_for configuration
        tmp = get_config_value('ecs-add-for')
        self.assertEqual(tmp, ','.join(options))

    def test_ecs_ipv4_bits(self):
        option_value = '24'
        self.cli_set(base_path + ['options', 'ecs-ipv4-bits', option_value])
        # commit changes
        self.cli_commit()
        # verify ecs_ipv4_bits configuration
        tmp = get_config_value('ecs-ipv4-bits')
        self.assertEqual(tmp, option_value)

    def test_edns_subnet_allow_list(self):
        options = ['192.0.2.1/32', 'example.com', 'fe80::/10']
        for param in options:
            self.cli_set(base_path + ['options', 'edns-subnet-allow-list', param])

        # commit changes
        self.cli_commit()

        # verify edns_subnet_allow_list configuration
        tmp = get_config_value('edns-subnet-allow-list')
        self.assertEqual(tmp, ','.join(options))

    def test_security_status_poll_domain(self):
        # commit changes - the periodic security status poll must be
        # disabled (empty) by default, see T9175
        self.cli_commit()
        tmp = get_config_value('security-poll-suffix')
        self.assertEqual(tmp, '')

        # explicitly configuring a domain must enable and use it
        domain = 'secpoll.powerdns.com'
        self.cli_set(base_path + ['options', 'security-status-poll-domain', domain])
        self.cli_commit()
        tmp = get_config_value('security-poll-suffix')
        self.assertEqual(tmp, domain)

    def test_multiple_ns_records(self):
        test_zone = 'example.com'
        self.cli_set(base_path + ['authoritative-domain', test_zone, 'records', 'ns', 'test', 'target', f'ns1.{test_zone}'])
        self.cli_set(base_path + ['authoritative-domain', test_zone, 'records', 'ns', 'test', 'target', f'ns2.{test_zone}'])
        self.cli_commit()
        zone_config = read_file(f'{PDNS_REC_RUN_DIR}/zone.{test_zone}.conf')
        self.assertRegex(zone_config, fr'test\s+\d+\s+NS\s+ns1\.{test_zone}\.')
        self.assertRegex(zone_config, fr'test\s+\d+\s+NS\s+ns2\.{test_zone}\.')

    def test_zone_cache_url(self):
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'source', 'url', 'https://www.internic.net/domain/root.zone'])
        self.cli_commit()

        lua_config = read_file(PDNS_REC_LUA_CONF_FILE)
        self.assertIn('zoneToCache("smoketest", "url", "https://www.internic.net/domain/root.zone", { dnssec = "validate", zonemd = "validate", maxReceivedMBytes = 0, retryOnErrorPeriod = 60, refreshPeriod = 86400, timeout = 20 })', lua_config)

    def test_zone_cache_axfr(self):

        self.cli_set(base_path + ['zone-cache', 'smoketest', 'source', 'axfr', '127.0.0.1'])
        self.cli_commit()

        lua_config = read_file(PDNS_REC_LUA_CONF_FILE)
        self.assertIn('zoneToCache("smoketest", "axfr", "127.0.0.1", { dnssec = "validate", zonemd = "validate", maxReceivedMBytes = 0, retryOnErrorPeriod = 60, refreshPeriod = 86400, timeout = 20 })', lua_config)

    def test_zone_cache_options(self):
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'source', 'url', 'https://www.internic.net/domain/root.zone'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'dnssec', 'ignore'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'max-zone-size', '100'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'refresh', 'interval', '10'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'retry-interval', '90'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'timeout', '50'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'options', 'zonemd', 'require'])
        self.cli_commit()

        lua_config = read_file(PDNS_REC_LUA_CONF_FILE)
        self.assertIn('zoneToCache("smoketest", "url", "https://www.internic.net/domain/root.zone", { dnssec = "ignore", maxReceivedMBytes = 100, refreshPeriod = 10, retryOnErrorPeriod = 90, timeout = 50, zonemd = "require" })', lua_config)

    def test_zone_cache_wrong_source(self):
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'source', 'url', 'https://www.internic.net/domain/root.zone'])
        self.cli_set(base_path + ['zone-cache', 'smoketest', 'source', 'axfr', '127.0.0.1'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        # correct config to correct finish the test
        self.cli_delete(base_path + ['zone-cache', 'smoketest', 'source', 'axfr'])
        self.cli_commit()


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
