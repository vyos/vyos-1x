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

import os
import unittest

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.utils.file import read_file
from vyos.utils.process import cmdl
from vyos.utils.process import process_named_running
from vyos.xml_ref import default_value

DDCLIENT_SYSTEMD_UNIT = '/run/systemd/system/ddclient.service.d/override.conf'
DDCLIENT_CONF = '/run/ddclient/ddclient.conf'
DDCLIENT_PNAME = 'ddclient'

base_path = ['service', 'dns', 'dynamic']
name_path = base_path + ['name']
default_interval = default_value(base_path + ['interval'])
server = 'ddns.vyos.io'
hostname = 'test.ddns.vyos.io'
zone = 'vyos.io'
username = 'vyos_user'
password = 'paSS_@4ord'
ttl = '300'
interface = 'eth0'


class TestServiceDDNS(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestServiceDDNS, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)

    def tearDown(self):
        # Check for running process
        self.assertTrue(process_named_running(DDCLIENT_PNAME, timeout=10))

        # Delete DDNS configuration
        self.cli_delete(base_path)
        self.cli_commit()

        # Check for process not running anymore
        self.assertFalse(process_named_running(DDCLIENT_PNAME))
        # always forward to base class
        super().tearDown()

    # IPv4 standard DDNS service configuration
    def test_01_dyndns_service_standard(self):
        services = {
            'cloudflare': {'protocol': 'cloudflare'},
            'freedns': {'protocol': 'freedns', 'username': username},
            'zoneedit': {'protocol': 'zoneedit1', 'username': username},
        }

        for svc, details in services.items():
            self.cli_set(name_path + [svc, 'address', 'interface', interface])
            self.cli_set(name_path + [svc, 'host-name', hostname])
            self.cli_set(name_path + [svc, 'password', password])
            for opt, value in details.items():
                self.cli_set(name_path + [svc, opt, value])

            # 'zone' option is supported by 'cloudflare' and 'zoneedit1', but not 'freedns'
            self.cli_set(name_path + [svc, 'zone', zone])
            if details['protocol'] in ['cloudflare', 'zoneedit1']:
                pass
            else:
                # exception is raised for unsupported ones
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(name_path + [svc, 'zone'])

            # 'ttl' option is supported by 'cloudflare', but not 'freedns' and 'zoneedit'
            self.cli_set(name_path + [svc, 'ttl', ttl])
            if details['protocol'] == 'cloudflare':
                pass
            else:
                # exception is raised for unsupported ones
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(name_path + [svc, 'ttl'])

            # commit changes
            self.cli_commit()

            # Check the generating config parameters
            ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
            self.assertIn(f'usev4=ifv4', ddclient_conf)
            self.assertIn(f'ifv4={interface}', ddclient_conf)
            self.assertIn(f"password='{password}'", ddclient_conf)

            # Check default interval of 300 seconds
            systemd_override = read_file(DDCLIENT_SYSTEMD_UNIT)
            self.assertIn(f'--daemon {default_interval}', systemd_override)

            for opt in details.keys():
                if opt == 'username':
                    login = details[opt]
                    self.assertIn(f'login={login}', ddclient_conf)
                else:
                    tmp = details[opt]
                    self.assertIn(f'{opt}={tmp}', ddclient_conf)

    # IPv6 only DDNS service configuration
    def test_02_dyndns_service_ipv6(self):
        interval = '60'
        svc_path = name_path + ['dynv6']
        proto = 'dyndns2'
        ip_version = 'ipv6'
        wait_time = '600'
        expiry_time_good = '3600'
        expiry_time_bad = '360'

        self.cli_set(base_path + ['interval', interval])
        self.cli_set(svc_path + ['address', 'interface', interface])
        self.cli_set(svc_path + ['ip-version', ip_version])
        self.cli_set(svc_path + ['protocol', proto])
        self.cli_set(svc_path + ['server', server])
        self.cli_set(svc_path + ['username', username])
        self.cli_set(svc_path + ['password', password])
        self.cli_set(svc_path + ['host-name', hostname])
        self.cli_set(svc_path + ['wait-time', wait_time])

        # expiry-time must be greater than wait-time, exception is raised otherwise
        with self.assertRaises(ConfigSessionError):
            self.cli_set(svc_path + ['expiry-time', expiry_time_bad])
            self.cli_commit()
        self.cli_set(svc_path + ['expiry-time', expiry_time_good])

        # commit changes
        self.cli_commit()

        # Check the generating config parameters
        ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
        self.assertIn(f'usev6=ifv6', ddclient_conf)
        self.assertIn(f'ifv6={interface}', ddclient_conf)
        self.assertIn(f'protocol={proto}', ddclient_conf)
        self.assertIn(f'server={server}', ddclient_conf)
        self.assertIn(f'login={username}', ddclient_conf)
        self.assertIn(f"password='{password}'", ddclient_conf)
        self.assertIn(f'min-interval={wait_time}', ddclient_conf)
        self.assertIn(f'max-interval={expiry_time_good}', ddclient_conf)

        # default value 300 seconds
        systemd_override = read_file(DDCLIENT_SYSTEMD_UNIT)
        self.assertIn(f'--daemon {interval}', systemd_override)

    # IPv4+IPv6 dual DDNS service configuration
    def test_03_dyndns_service_dual_stack(self):
        services = {
            'cloudflare': {'protocol': 'cloudflare', 'zone': zone},
            'freedns': {'protocol': 'freedns', 'username': username},
            'changeip': {'protocol': 'changeip', 'username': username},
        }
        ip_version = 'both'

        for name, details in services.items():
            self.cli_set(name_path + [name, 'address', 'interface', interface])
            self.cli_set(name_path + [name, 'host-name', hostname])
            self.cli_set(name_path + [name, 'password', password])
            for opt, value in details.items():
                self.cli_set(name_path + [name, opt, value])

            # Dual stack is supported by 'cloudflare' and 'freedns' but not 'changeip'
            # exception is raised for unsupported ones
            self.cli_set(name_path + [name, 'ip-version', ip_version])
            if details['protocol'] not in ['cloudflare', 'freedns']:
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(name_path + [name, 'ip-version'])

            # commit changes
            self.cli_commit()

            # Check the generating config parameters
            ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
            if details['protocol'] not in ['cloudflare', 'freedns']:
                self.assertIn(f'usev4=ifv4', ddclient_conf)
                self.assertNotIn(f'usev6=ifv6', ddclient_conf)
                self.assertIn(f'ifv4={interface}', ddclient_conf)
                self.assertNotIn(f'ifv6={interface}', ddclient_conf)
            else:
                self.assertIn(f'usev4=ifv4', ddclient_conf)
                self.assertIn(f'usev6=ifv6', ddclient_conf)
                self.assertIn(f'ifv4={interface}', ddclient_conf)
                self.assertIn(f'ifv6={interface}', ddclient_conf)
            self.assertIn(f"password='{password}'", ddclient_conf)

            for opt in details.keys():
                if opt == 'username':
                    login = details[opt]
                    self.assertIn(f'login={login}', ddclient_conf)
                else:
                    tmp = details[opt]
                    self.assertIn(f'{opt}={tmp}', ddclient_conf)

            # cleanup for next iteration
            self.cli_delete(name_path + [name])

    def test_04_dyndns_rfc2136(self):
        # Check if DDNS service can be configured and runs
        svc_path = name_path + ['vyos']
        proto = 'nsupdate'
        tsig_key_name = 'ddns-key.vyos.io'
        tsig_algorithm = 'sha512'  # non-default
        tsig_secret = 'aGVsbG8='  # base64 encoded, arbitrary value
        tsig_key_file = '/run/ddclient/vyos.key'

        self.cli_set(svc_path + ['address', 'interface', interface])
        self.cli_set(svc_path + ['protocol', proto])
        self.cli_set(svc_path + ['server', server])
        self.cli_set(svc_path + ['zone', zone])
        self.cli_set(svc_path + ['ttl', ttl])
        self.cli_set(svc_path + ['host-name', hostname])
        self.cli_set(svc_path + ['ip-version', 'both'])

        # nsupdate requires exactly one 'tsig-key' with a 'secret'
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(
            svc_path + ['tsig-key', tsig_key_name, 'algorithm', tsig_algorithm]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(svc_path + ['tsig-key', tsig_key_name, 'secret', tsig_secret])
        self.cli_set(svc_path + ['tsig-key', 'second', 'secret', tsig_secret])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(svc_path + ['tsig-key', 'second'])

        # commit changes
        self.cli_commit()

        # The TSIG key file is (re-)generated dynamically at commit time -
        # it must never be a static, pre-existing file
        tsig_key_content = cmdl(['cat', tsig_key_file], sudo=True)
        self.assertIn(f'key "{tsig_key_name}"', tsig_key_content)
        self.assertIn(f'algorithm hmac-{tsig_algorithm};', tsig_key_content)
        self.assertIn(f'secret "{tsig_secret}";', tsig_key_content)

        # Check some generating config parameters
        ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
        self.assertIn('usev4=ifv4', ddclient_conf)
        self.assertIn('usev6=ifv6', ddclient_conf)
        self.assertIn(f'ifv4={interface}', ddclient_conf)
        self.assertIn(f'ifv6={interface}', ddclient_conf)
        self.assertIn(f'protocol={proto}', ddclient_conf)
        self.assertIn(f'server={server}', ddclient_conf)
        self.assertIn(f'zone={zone}', ddclient_conf)
        self.assertIn(f"password='{tsig_key_file}'", ddclient_conf)
        self.assertIn(f'ttl={ttl}', ddclient_conf)

    def test_05_dyndns_hostname(self):
        # Check if DDNS service can be configured and runs
        svc_path = name_path + ['namecheap']
        proto = 'namecheap'
        hostnames = ['@', 'www', hostname, f'@.{hostname}']

        for name in hostnames:
            self.cli_set(svc_path + ['address', 'interface', interface])
            self.cli_set(svc_path + ['protocol', proto])
            self.cli_set(svc_path + ['server', server])
            self.cli_set(svc_path + ['username', username])
            self.cli_set(svc_path + ['password', password])
            self.cli_set(svc_path + ['host-name', name])

            # commit changes
            self.cli_commit()

            # Check the generating config parameters
            ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
            self.assertIn(f'protocol={proto}', ddclient_conf)
            self.assertIn(f'server={server}', ddclient_conf)
            self.assertIn(f'login={username}', ddclient_conf)
            self.assertIn(f"password='{password}'", ddclient_conf)
            self.assertIn(f'{name}', ddclient_conf)

    def test_06_dyndns_web_options(self):
        # Check if DDNS service can be configured and runs
        svc_path = name_path + ['cloudflare']
        proto = 'cloudflare'
        web_url = 'https://ifconfig.me/ip'
        web_skip = 'Current IP Address:'

        self.cli_set(svc_path + ['protocol', proto])
        self.cli_set(svc_path + ['zone', zone])
        self.cli_set(svc_path + ['password', password])
        self.cli_set(svc_path + ['host-name', hostname])

        # not specifying either 'interface' or 'web' will raise an exception
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(svc_path + ['address', 'web'])

        # specifying both 'interface' and 'web' will raise an exception as well
        with self.assertRaises(ConfigSessionError):
            self.cli_set(svc_path + ['address', 'interface', interface])
            self.cli_commit()
        self.cli_delete(svc_path + ['address', 'interface'])
        self.cli_commit()

        # web option 'skip' is useless without the option 'url'
        with self.assertRaises(ConfigSessionError):
            self.cli_set(svc_path + ['address', 'web', 'skip', web_skip])
            self.cli_commit()
        self.cli_set(svc_path + ['address', 'web', 'url', web_url])
        self.cli_commit()

        # Check the generating config parameters
        ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
        self.assertIn(f'usev4=webv4', ddclient_conf)
        self.assertIn(f'webv4={web_url}', ddclient_conf)
        self.assertIn(f"webv4-skip='{web_skip}'", ddclient_conf)
        self.assertIn(f'protocol={proto}', ddclient_conf)
        self.assertIn(f'zone={zone}', ddclient_conf)
        self.assertIn(f"password='{password}'", ddclient_conf)
        self.assertIn(f'{hostname}', ddclient_conf)

    def test_07_dyndns_dynamic_interface(self):
        # Check if DDNS service can be configured and runs
        svc_path = name_path + ['namecheap']
        proto = 'namecheap'
        dyn_interface = 'pppoe587'

        self.cli_set(svc_path + ['address', 'interface', dyn_interface])
        self.cli_set(svc_path + ['protocol', proto])
        self.cli_set(svc_path + ['server', server])
        self.cli_set(svc_path + ['username', username])
        self.cli_set(svc_path + ['password', password])
        self.cli_set(svc_path + ['host-name', hostname])

        # Dynamic interface will raise a warning but still go through
        # XXX: We should have idiomatic class "ConfigSessionWarning" wrapping
        #      "Warning" similar to "ConfigSessionError".
        # with self.assertWarns(Warning):
        #     self.cli_commit()
        self.cli_commit()

        # Check the generating config parameters
        ddclient_conf = cmdl(['cat', DDCLIENT_CONF], sudo=True)
        self.assertIn(f'ifv4={dyn_interface}', ddclient_conf)
        self.assertIn(f'protocol={proto}', ddclient_conf)
        self.assertIn(f'server={server}', ddclient_conf)
        self.assertIn(f'login={username}', ddclient_conf)
        self.assertIn(f"password='{password}'", ddclient_conf)
        self.assertIn(f'{hostname}', ddclient_conf)

    def test_08_dyndns_vrf(self):
        # Table number randomized, but should be within range 100-65535
        vrf_table = '58710'
        vrf_name = f'vyos-test-{vrf_table}'
        svc_path = name_path + ['cloudflare']
        proto = 'cloudflare'

        self.cli_set(['vrf', 'name', vrf_name, 'table', vrf_table])
        self.cli_set(base_path + ['vrf', vrf_name])

        self.cli_set(svc_path + ['address', 'interface', interface])
        self.cli_set(svc_path + ['protocol', proto])
        self.cli_set(svc_path + ['host-name', hostname])
        self.cli_set(svc_path + ['zone', zone])
        self.cli_set(svc_path + ['password', password])

        # commit changes
        self.cli_commit()

        # Check for process in VRF
        systemd_override = read_file(DDCLIENT_SYSTEMD_UNIT)
        self.assertIn(
            f'ExecStart=ip vrf exec {vrf_name} /usr/bin/ddclient '
            f'--file {DDCLIENT_CONF} --cache {DDCLIENT_CONF.replace("conf", "cache")} '
            f'--foreground --daemon {default_interval}',
            systemd_override,
        )

        # Check for process in VRF
        self.verify_process_in_vrf(DDCLIENT_PNAME, vrf_name)

        # Cleanup VRF
        self.cli_delete(['vrf', 'name', vrf_name])

    def test_09_dyndns_rfc2136_tsig_key_cleanup(self):
        # The ephemeral TSIG key file generated for an nsupdate service must
        # be removed again once that service is deleted or switched away
        # from the 'nsupdate' protocol - it must never linger on disk with
        # stale key material. A second, unrelated service is kept around so
        # ddclient keeps running for the duration of the test.
        keep_path = name_path + ['cloudflare']
        self.cli_set(keep_path + ['address', 'interface', interface])
        self.cli_set(keep_path + ['protocol', 'cloudflare'])
        self.cli_set(keep_path + ['host-name', hostname])
        self.cli_set(keep_path + ['zone', zone])
        self.cli_set(keep_path + ['password', password])

        svc_path = name_path + ['vyos']
        tsig_key_file = '/run/ddclient/vyos.key'

        self.cli_set(svc_path + ['address', 'interface', interface])
        self.cli_set(svc_path + ['protocol', 'nsupdate'])
        self.cli_set(svc_path + ['server', server])
        self.cli_set(svc_path + ['zone', zone])
        self.cli_set(svc_path + ['tsig-key', 'vyos-tsig', 'secret', 'aGVsbG8='])
        self.cli_set(svc_path + ['host-name', hostname])
        self.cli_commit()

        # 'algorithm' not set - default applies
        self.assertIn('algorithm hmac-sha256;', cmdl(['cat', tsig_key_file], sudo=True))

        # 'tsig-key' is only valid with nsupdate
        self.cli_set(keep_path + ['tsig-key', 'vyos-tsig', 'secret', 'aGVsbG8='])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(keep_path + ['tsig-key'])

        # Switch the service away from 'nsupdate' - the stale key file for
        # "vyos" must be removed even though ddclient keeps running because
        # of the "cloudflare" service configured above
        self.cli_delete(svc_path)
        self.cli_set(svc_path + ['address', 'interface', interface])
        self.cli_set(svc_path + ['protocol', 'cloudflare'])
        self.cli_set(svc_path + ['host-name', hostname])
        self.cli_set(svc_path + ['zone', zone])
        self.cli_set(svc_path + ['password', password])
        self.cli_commit()

        self.assertFalse(os.path.exists(tsig_key_file))


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
