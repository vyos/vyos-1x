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

import json
import os
import unittest

from glob import glob
from ipaddress import IPv4Network
from netifaces import interfaces # pylint: disable = no-name-in-module
from time import sleep

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.utils.process import cmdl
from vyos.utils.process import popen
from vyos.utils.process import process_named_running
from vyos.utils.process import is_systemd_service_running
from vyos.utils.file import read_file
from vyos.pki import create_certificate
from vyos.pki import create_certificate_request
from vyos.pki import create_ec_private_key
from vyos.pki import encode_certificate
from vyos.pki import encode_private_key
from vyos.utils.network import get_interface_config
from vyos.netlink.ovpn import get_ovpn_mode
from vyos.netlink.ovpn import OVPN_MODE_MP
from vyos.netlink.ovpn import OVPN_MODE_P2P
from vyos.template import address_from_cidr
from vyos.template import inc_ip
from vyos.template import last_host_address
from vyos.template import netmask_from_cidr
from vyos.xml_ref import default_value

PROCESS_NAME = 'openvpn'

base_path = ['interfaces', 'openvpn']



dh_data = """
MIIBCAKCAQEApzGAPcQlLJiOyfGZgl1qxNgufXkdpjG7lMaOrO4TGr1giFe3jIFO
FxJNC/G9Dn+KSukaWssVVR+Jwr/JesZFPawihS03wC7cZsccykNRIjiteqJDwYJZ
UHieOxyCuCeY4pqOUCl1uswRGjLvIFtwynpnXKKuz2YtjNifma90PEgv/vVWKix+
Q0TAbdbzJzO5xp8UVn9DuYfSr10k3LbDqDM7w5ezHZxFk24S5pN/yoOpdbxB8TS6
7q3IYXxR3F+RseKu4J3AvkxXSP1j7COXddPpLnvbJT/SW8NrjuC/n0eKGvmeyqNv
108Y89jnT79MxMMRQk66iwlsd1m4pa/OYwIBAg==
"""

ovpn_key_data = """
443f2a710ac411c36894b2531e62c4550b079b8f3f08997f4be57c64abfdaaa4
31d2396b01ecec3a2c0618959e8186d99f489742d25673ffb3268841ebb2e704
2a2daabe584e79d51d2b1d7409bf8840f7e42efa3e660a521719b04ee88b9043
e6315ae12da7c9abd55f67eeed71a9ee8c6e163b5d2661fc332cf90cb45658b4
adf892f79537d37d3a3d90da283ce885adf325ffd2b5be92067cdf0345c7712c
9d36b642c170351b6d9ce9f6230c7a2617b0c181121bce7d5373404fb68e6521
0b36e6d40ef2769cf8990503859f6f2db3c85ba74420430a6250d6a74ca51ece
4b85124bfdfec0c8a530cefa7350378d81a4539f74bed832a902ae4798142e4a
"""

remote_port = '1194'
protocol = 'udp'
path = []
interface = ''
remote_host = ''
vrf_name = 'orange'
dummy_if = 'dum1301'
# the MTU interfaces_openvpn.py picks when data channel offload is enabled
dco_default_mtu = 1420
# the one OpenVPN uses on its own
default_mtu = int(default_value(base_path + ['vtun0', 'mtu']))


def wait_for_socket(port, expected):
    """OpenVPN opens its socket asynchronously, e.g. after a reload pause."""
    for _ in range(20):
        sockets = cmdl(['ss', '-ulnH', f'sport = :{port}'])
        if expected in sockets:
            break
        sleep(0.5)
    return sockets


def get_vrf(interface):
    for upper in glob(f'/sys/class/net/{interface}/upper*'):
        # an upper interface could be named: upper_bond0.1000.1100, thus
        # we need top drop the upper_ prefix
        tmp = os.path.basename(upper)
        tmp = tmp.replace('upper_', '')
        return tmp

def generate_pki():
    """A self-signed certificate that is its own CA, which is all "ovpn_test"
    ever was. Generated per run so it cannot expire out from under the tests -
    a hard coded one did, and only a test that completes a real handshake
    would have noticed."""
    subject = {
        'country': 'GB',
        'state': 'Some-State',
        'locality': 'Some-City',
        'organization': 'VyOS',
        'common_name': 'VyOS Test',
    }
    key = create_ec_private_key(256)
    request = create_certificate_request(subject, key)
    # is_ca gives it both CLIENT_AUTH and SERVER_AUTH, so one certificate
    # serves either end of a tunnel
    cert = create_certificate(request, request, key, valid_days=3650, is_ca=True)

    def body(pem):
        return ''.join(pem.strip().splitlines()[1:-1])

    return body(encode_certificate(cert)), body(encode_private_key(key))


class TestInterfacesOpenVPN(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestInterfacesOpenVPN, cls).setUpClass()

        cls.cli_set(cls, ['interfaces', 'dummy', dummy_if, 'address', '192.0.2.1/32'])
        cls.cli_set(cls, ['vrf', 'name', vrf_name, 'table', '12345'])

        cert_data, key_data = generate_pki()
        cls.cli_set(cls, ['pki', 'ca', 'ovpn_test', 'certificate', cert_data])
        cls.cli_set(cls, ['pki', 'certificate', 'ovpn_test', 'certificate', cert_data])
        cls.cli_set(
            cls, ['pki', 'certificate', 'ovpn_test', 'private', 'key', key_data]
        )
        cls.cli_set(
            cls, ['pki', 'dh', 'ovpn_test', 'parameters', dh_data.replace('\n', '')]
        )
        cls.cli_set(
            cls,
            [
                'pki',
                'openvpn',
                'shared-secret',
                'ovpn_test',
                'key',
                ovpn_key_data.replace('\n', ''),
            ],
        )

    @classmethod
    def tearDownClass(cls):
        cls.cli_delete(cls, ['interfaces', 'dummy', dummy_if])
        cls.cli_delete(cls, ['vrf'])

        super(TestInterfacesOpenVPN, cls).tearDownClass()

    def tearDown(self):
        self.cli_delete(base_path)
        self.cli_commit()

        # always forward to base class
        super().tearDown()

    def test_openvpn_client_verify(self):
        # Create OpenVPN client interface and test verify() steps.
        interface = 'vtun2000'
        path = base_path + [interface]
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes192gcm'])

        # check validate() - cannot specify local-port in client mode
        self.cli_set(path + ['local-port', '5000'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['local-port'])

        # check validate() - cannot specify local-host in client mode
        self.cli_set(path + ['local-host', '127.0.0.1'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['local-host'])

        # check validate() - cannot specify protocol tcp-passive in client mode
        self.cli_set(path + ['protocol', 'tcp-passive'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['protocol'])

        # check validate() - remote-host must be set in client mode
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['remote-host', '192.0.9.9'])

        # check validate() - cannot specify "tls dh-params" in client mode
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['tls'])

        # check validate() - must specify one of "shared-secret-key" and "tls"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])

        # check validate() - must specify one of "shared-secret-key" and "tls"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['shared-secret-key', 'ovpn_test'])

        # check validate() - cannot specify "encryption cipher" in  client mode
        self.cli_set(path + ['encryption', 'cipher', 'aes192gcm'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['encryption', 'cipher'])

        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])

        # check validate() - cannot have auth username without a password
        self.cli_set(path + ['authentication', 'username', 'vyos'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['authentication', 'password', 'vyos'])

        # client commit must pass
        self.cli_commit()

        self.assertTrue(process_named_running(PROCESS_NAME))
        self.assertIn(interface, interfaces())

    def test_openvpn_client_dco(self):
        # A client that can not reach its server never gets far enough to make
        # the interface, so this is the one case where VyOS is definitively the
        # creator - and the only coverage of the point-to-point mode.
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['remote-host', '192.0.2.1'])
        self.cli_set(path + ['remote-port', '1194'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertDcoDataPath(interface, multipoint=False)

        # the default is left to OpenVPN, which applies it - or whatever the
        # server pushes - once connected, so only the rendered option can tell
        self.assertIn(
            f'tun-mtu {dco_default_mtu}', read_file(f'/run/openvpn/{interface}.conf')
        )

    def test_openvpn_dco_peer_reaches_the_kernel(self):
        # VyOS creates the "ovpn" device itself whenever the daemon cannot -
        # a client whose server is not up yet never opens its tun, which is
        # the very reason for pre-creating it. OpenVPN then has to adopt a
        # device it did not make once the server appears, and only a peer in
        # the Kernel proves it ended up with a usable one: the link kind, the
        # operating mode and a running daemon all look exactly the same when
        # the offload carries nothing at all.
        server = 'vtun5100'
        client = 'vtun5101'
        port = '1195'

        # the client first, with nothing listening - VyOS makes the device
        path = base_path + [client]
        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['remote-host', '127.0.0.1'])
        self.cli_set(path + ['remote-port', port])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertDcoDataPath(client, multipoint=False)

        # now give it something to connect to
        path = base_path + [server]
        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', port])
        self.cli_set(path + ['server', 'subnet', '10.99.0.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_set(path + ['keep-alive', 'interval', '1'])
        self.cli_set(path + ['keep-alive', 'failure-count', '2'])
        self.cli_commit()

        self.assertDcoDataPath(server)

        self.assertGreater(
            self._peers(server),
            0,
            f'the Kernel holds no peer for {server}\n' f'{self._openvpn_log(server)}',
        )
        # the side that had to adopt a device VyOS made for it
        self.assertGreater(
            self._peers(client),
            0,
            f'{client} has no peer after adopting the device VyOS made\n'
            f'probe: {getattr(self, "_peer_detail", "")}\n'
            f'{self._ip_link(client)}\n{self._openvpn_log(client)}',
        )

        # A correct adoption costs the daemon nothing. Take the ifindex of the
        # adopted device away and dco_new_peer() fails, the daemon exits, the
        # device goes with it and systemd starts the whole thing again - the
        # tunnel comes back, so only the restart counter tells the two apart.
        restarts = cmdl(
            [
                'systemctl',
                'show',
                '-p',
                'NRestarts',
                '--value',
                f'openvpn@{client}.service',
            ]
        ).strip()
        self.assertEqual(
            restarts,
            '0',
            f'{client} restarted {restarts} time(s) adopting its device\n'
            f'{self._openvpn_log(client)}',
        )

    def test_openvpn_dco_chacha20poly1305(self):
        # ChaCha20-Poly1305 is offloaded just like AES-GCM. A peer only shows
        # up in the Kernel once its key got installed, so a client and a server
        # offering nothing else prove the module took that very cipher.
        server = 'vtun5110'
        client = 'vtun5111'
        port = '1196'

        path = base_path + [server]
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', port])
        self.cli_set(path + ['server', 'subnet', '10.98.0.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'chacha20poly1305'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{server}.conf')
        self.assertIn('data-ciphers CHACHA20-POLY1305', config)
        self.assertDcoDataPath(server)

        path = base_path + [client]
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['remote-host', '127.0.0.1'])
        self.cli_set(path + ['remote-port', port])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'chacha20poly1305'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertDcoDataPath(client, multipoint=False)
        self.assertGreater(
            self._peers(server),
            0,
            f'the Kernel holds no peer for {server}\n{self._openvpn_log(server)}',
        )
        self.assertGreater(
            self._peers(client),
            0,
            f'the Kernel holds no peer for {client}\n{self._openvpn_log(client)}',
        )

        # and it is the cipher the two of them settled on
        log = cmdl(
            ['sudo', 'journalctl', '-u', f'openvpn@{client}.service', '-o', 'cat']
        )
        self.assertIn("Data Channel: cipher 'CHACHA20-POLY1305'", log)

    def test_openvpn_site2site_dco_chacha20poly1305(self):
        # the fallback cipher decides the offload in site-to-site mode
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'chacha20poly1305'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('data-ciphers-fallback CHACHA20-POLY1305', config)
        self.assertDcoDataPath(interface, multipoint=False)

    def test_openvpn_site2site_tls_auth(self):
        # Site-to-site has no client or server mode, so the tls-auth key
        # direction is derived from the TLS role instead
        interface = 'vtun5001'
        path = base_path + [interface]
        auth_key = f'/run/openvpn/{interface}_auth.key'

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'auth-key', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256gcm'])

        # the auth-key only signs handshake packets, it does not replace the
        # certificate
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_commit()

        # the active peer initiates TLS and takes the client key direction
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('tls-client', config)
        self.assertIn(f'tls-auth {auth_key} 1', config)

        # the passive peer waits for TLS and takes the server key direction
        self.cli_set(path + ['tls', 'role', 'passive'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('tls-server', config)
        self.assertIn(f'tls-auth {auth_key} 0', config)

    def test_openvpn_site2site_raw_tls_auth(self):
        # A raw tls-auth without a direction is bidirectional, but OpenVPN
        # keeps a direction rendered ahead of it - so none must be rendered
        interface = 'vtun5002'
        path = base_path + [interface]
        auth_key = f'/run/openvpn/{interface}_auth.key'
        override = f'/run/systemd/system/openvpn@{interface}.service.d/20-override.conf'

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'auth-key', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256gcm'])
        self.cli_set(path + ['openvpn-option', f'--tls-auth {auth_key}'])
        self.cli_commit()

        self.assertNotIn('tls-auth', read_file(f'/run/openvpn/{interface}.conf'))
        self.assertIn(f'--tls-auth {auth_key}', read_file(override))

        # once the raw option is gone, the rendered one is back
        self.cli_delete(path + ['openvpn-option'])
        self.cli_commit()

        self.assertIn(
            f'tls-auth {auth_key} 1', read_file(f'/run/openvpn/{interface}.conf')
        )

    def test_openvpn_site2site_shared_secret_aead(self):
        # OpenVPN's static key mode only does CBC and exits on an AEAD cipher,
        # which in site-to-site mode can also come in as the fallback cipher
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])

        # check validate() - the static cipher is refused just the same
        self.cli_set(path + ['encryption', 'cipher', 'aes256gcm'])
        with self.assertRaisesRegex(ConfigSessionError, r'encryption\s+cipher'):
            self.cli_commit()
        self.cli_delete(path + ['encryption', 'cipher'])

        # check validate() - every AEAD cipher the CLI offers
        for cipher in ['aes128gcm', 'aes192gcm', 'aes256gcm', 'chacha20poly1305']:
            self.cli_set(path + ['encryption', 'data-ciphers-fallback', cipher])
            with self.assertRaisesRegex(
                ConfigSessionError, r'encryption\s+data-ciphers-fallback'
            ):
                self.cli_commit()

        # a CBC cipher is what static key mode runs with
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256'])
        self.cli_commit()

        for _ in range(10):
            if is_systemd_service_running(f'openvpn@{interface}.service'):
                break
            sleep(1)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

    def test_openvpn_site2site_generated_shared_secret(self):
        # A key from "generate pki openvpn shared-secret install" must be stored
        # without its BEGIN/END wrapper, as that is added again on commit
        interface = 'vtun5000'
        path = base_path + [interface]
        key_name = 'ovpn_generated'
        key_path = ['pki', 'openvpn', 'shared-secret', key_name]

        # op-mode inherits the session environment and installs into it
        out = self.op_mode(
            ['generate', 'pki', 'openvpn', 'shared-secret', 'install', key_name]
        )
        self.assertNotIn('not in configure mode', out)

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['shared-secret-key', key_name])
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])
        self.cli_commit()

        key_file = read_file(f'/run/openvpn/{interface}_shared.key')
        self.assertEqual(key_file.count('BEGIN OpenVPN Static key'), 1)

        for _ in range(10):
            if is_systemd_service_running(f'openvpn@{interface}.service'):
                break
            sleep(1)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

        self.cli_delete(key_path)

    # OVPN_CMD_PEER_GET carries GENL_ADMIN_PERM, hence the detour through
    # sudo. The probe swallows its own errors so a missing interface or a
    # refused dump reads as "no peer" with the reason attached, instead of
    # erroring out of the test with nothing to go on.
    _peer_probe = (
        'import sys\n'
        'from vyos.netlink.ovpn import get_ovpn_peers\n'
        'try:\n'
        '    print(len(get_ovpn_peers(sys.argv[1])))\n'
        'except Exception as e:\n'
        '    print(f"0 {type(e).__name__}: {e}")\n'
    )

    def _peers(self, interface):
        out = ''
        for _ in range(30):
            out = cmdl(['sudo', 'python3', '-c', self._peer_probe, interface]).strip()
            if out.split()[0] != '0':
                return int(out.split()[0])
            sleep(1)
        self._peer_detail = out
        return 0

    def _ip_link(self, interface):
        out, _ = popen(f'sudo ip -d link show dev {interface}')
        return f'--- ip -d link {interface}\n{out}'

    def _openvpn_log(self, interface):
        unit = f'openvpn@{interface}.service'
        out = cmdl(['sudo', 'journalctl', '-u', unit, '-n', '25', '--no-pager'])
        return f'--- {unit}\n{out}'

    def test_openvpn_client_dco_raw_option(self):
        # A raw option no longer keeps VyOS from creating the device: the
        # offload is the user's responsibility once they pass one, and a
        # client that cannot reach its server would otherwise never get an
        # interface for update() to configure.
        interface = 'vtun5040'
        path = base_path + [interface]

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['remote-host', '192.0.2.1'])
        self.cli_set(path + ['remote-port', '1194'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_set(path + ['openvpn-option', '--verb 3'])
        self.cli_commit()

        self.assertDcoDataPath(interface, multipoint=False)

    def test_openvpn_device_type_change(self):
        # The Kernel pins tun against tap when the device is made, so changing
        # "device-type" has to recreate it - a daemon asking for "tap" can not
        # be handed the "tun" device left behind.
        interface = 'vtun5010'
        path = base_path + [interface]

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['remote-host', '192.0.2.1'])
        self.cli_set(path + ['remote-port', '1194'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_commit()

        tmp = get_interface_config(interface)
        self.assertEqual(tmp['linkinfo']['info_data']['type'], 'tun')

        self.cli_set(path + ['device-type', 'tap'])
        self.cli_commit()

        tmp = get_interface_config(interface)
        self.assertEqual(tmp['linkinfo']['info_data']['type'], 'tap')
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

    def test_openvpn_client_interfaces(self):
        # Create OpenVPN client interfaces connecting to different
        # server IP addresses. Validate configuration afterwards.
        num_range = range(10, 15)
        for ii in num_range:
            interface = f'vtun{ii}'
            remote_host = f'192.0.2.{ii}'
            path = base_path + [interface]
            auth_hash = 'sha1'

            self.cli_set(path + ['device-type', 'tun'])
            self.cli_set(path + ['encryption', 'data-ciphers', 'aes256'])
            self.cli_set(path + ['hash', auth_hash])
            self.cli_set(path + ['mode', 'client'])
            self.cli_set(path + ['persistent-tunnel'])
            self.cli_set(path + ['protocol', protocol])
            self.cli_set(path + ['remote-host', remote_host])
            self.cli_set(path + ['remote-port', remote_port])
            self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
            self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
            self.cli_set(path + ['vrf', vrf_name])
            self.cli_set(path + ['authentication', 'username', interface+'user'])
            self.cli_set(path + ['authentication', 'password', interface+'secretpw'])

        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            remote_host = f'192.0.2.{ii}'
            config_file = f'/run/openvpn/{interface}.conf'
            pw_file = f'/run/openvpn/{interface}.pw'
            config = read_file(config_file)

            self.assertIn(f'dev {interface}', config)
            self.assertIn(f'dev-type tun', config)
            self.assertIn(f'persist-key', config)
            self.assertIn(f'proto {protocol}', config)
            self.assertIn(f'rport {remote_port}', config)
            self.assertIn(f'remote {remote_host}', config)
            self.assertIn(f'persist-tun', config)
            self.assertIn(f'auth {auth_hash}', config)
            self.assertIn(f'data-ciphers AES-256-CBC', config)

            # TLS options
            self.assertIn(f'ca /run/openvpn/{interface}_ca.pem', config)
            self.assertIn(f'cert /run/openvpn/{interface}_cert.pem', config)
            self.assertIn(f'key /run/openvpn/{interface}_cert.key', config)

            self.assertTrue(process_named_running(PROCESS_NAME))
            self.assertEqual(get_vrf(interface), vrf_name)
            self.assertIn(interface, interfaces())

            pw = cmdl(['cat', pw_file], sudo=True)
            self.assertIn(f'{interface}user', pw)
            self.assertIn(f'{interface}secretpw', pw)

        # check that no interface remained after deleting them
        self.cli_delete(base_path)
        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            self.assertNotIn(interface, interfaces())

    def test_openvpn_client_ip_version(self):
        # Test the client mode behavior combined with different IP protocol versions

        interface = 'vtun10'
        remote_host = '192.0.2.10'
        remote_host_v6 = 'fd00::2:10'
        path = base_path + [interface]
        auth_hash = 'sha1'

        # Default behavior: client uses uspecified protocol version (udp)
        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256'])
        self.cli_set(path + ['hash', auth_hash])
        self.cli_set(path + ['mode', 'client'])
        self.cli_set(path + ['persistent-tunnel'])
        self.cli_set(path + ['protocol', 'udp'])
        self.cli_set(path + ['remote-host', remote_host])
        self.cli_set(path + ['remote-port', remote_port])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['vrf', vrf_name])
        self.cli_set(path + ['authentication', 'username', interface+'user'])
        self.cli_set(path + ['authentication', 'password', interface+'secretpw'])

        self.cli_commit()

        config_file = f'/run/openvpn/{interface}.conf'
        config = read_file(config_file)

        self.assertIn(f'dev vtun10', config)
        self.assertIn(f'dev-type tun', config)
        self.assertIn(f'persist-key', config)
        self.assertIn(f'proto udp', config)
        self.assertIn(f'rport {remote_port}', config)
        self.assertIn(f'remote {remote_host}', config)
        self.assertIn(f'persist-tun', config)

        # IPv4 only: client uses udp4 protocol
        self.cli_set(path + ['ip-version', 'ipv4'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp4', config)

        # IPv6 only: client uses udp6 protocol
        self.cli_set(path + ['ip-version', 'ipv6'])
        self.cli_delete(path + ['remote-host', remote_host])
        self.cli_set(path + ['remote-host', remote_host_v6])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp6', config)

        # IPv6 dual-stack: not allowed in client mode
        self.cli_set(path + ['ip-version', 'dual-stack'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_path)
        self.cli_commit()

    def test_openvpn_server_verify(self):
        # Create one OpenVPN server interface and check required verify() stages
        interface = 'vtun5000'
        path = base_path + [interface]

        # check validate() - must specify operating mode
        self.cli_set(path)
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['mode', 'server'])

        # check validate() - cannot specify protocol tcp-active in server mode
        self.cli_set(path + ['protocol', 'tcp-active'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['protocol'])

        # check validate() - cannot specify local-port in client mode
        self.cli_set(path + ['remote-port', '5000'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['remote-port'])

        # check validate() - cannot specify local-host in client mode
        self.cli_set(path + ['remote-host', '127.0.0.1'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['remote-host'])

        # check validate() - must specify "tls dh-params" when not using EC keys
        # in server mode
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        # check validate() - must specify "server subnet" or add interface to
        # bridge in server mode
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # check validate() - server client-ip-pool is too large
        # [100.64.0.4 -> 100.127.255.251 = 4194295], maximum is 65536 addresses.
        self.cli_set(path + ['server', 'subnet', '100.64.0.0/10'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # check validate() - cannot specify more than 1 IPv4 and 1 IPv6 server subnet
        self.cli_set(path + ['server', 'subnet', '100.64.0.0/20'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['server', 'subnet', '100.64.0.0/10'])

        # check validate() - must specify "tls ca-certificate"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])

        # check validate() - must specify "tls certificate"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])

        # check validate() - cannot specify "tls role" in client-server mode'
        self.cli_set(path + ['tls', 'role', 'active'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # check validate() - cannot specify "tls role" in client-server mode'
        self.cli_set(path + ['tls', 'auth-key', 'ovpn_test'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # check validate() - cannot specify "tcp-passive" when "tls role" is "active"
        self.cli_set(path + ['protocol', 'tcp-passive'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['protocol'])

        # check validate() - cannot specify "tls dh-params" when "tls role" is "active"
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['tls', 'dh-params'])

        # check validate() - cannot specify "encryption cipher" in server mode
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['encryption', 'cipher'])

        # Now test the other path with tls role passive
        self.cli_set(path + ['tls', 'role', 'passive'])
        # check validate() - cannot specify "tcp-active" when "tls role" is "passive"
        self.cli_set(path + ['protocol', 'tcp-active'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['protocol'])

        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        self.cli_commit()

        self.assertTrue(process_named_running(PROCESS_NAME))
        self.assertIn(interface, interfaces())

    def assertServiceRunning(self, interface):
        # a commit restarts the daemon, so the unit needs a moment to reach
        # "running" - asserting straight after the commit races it, which shows
        # up as a failure on a cold boot and a pass on a warm one
        for _ in range(10):
            if is_systemd_service_running(f'openvpn@{interface}.service'):
                return
            sleep(1)
        self.fail(f'openvpn@{interface}.service is not running')

    def assertDcoDataPath(self, interface, multipoint=True):
        # An "ovpn" device in the wrong operating mode is adopted by the daemon
        # just the same and then rejects every peer, and iproute2 cannot show
        # the mode - so ask the Kernel for it directly. Checking only the link
        # kind would not tell a working tunnel from a broken one.
        wanted = OVPN_MODE_MP if multipoint else OVPN_MODE_P2P
        mode = None
        for _ in range(10):
            mode = get_ovpn_mode(interface)
            if mode == wanted:
                break
            sleep(1)

        # tell "the daemon never came up" apart from "DCO was declined"
        self.assertIn(interface, interfaces(), f'{interface} does not exist')
        self.assertEqual(mode, wanted, f'{interface} is not DCO backed, mode is {mode}')

        # VyOS creates the device itself, so finding it in the right mode does
        # not yet mean the daemon took the configuration and stayed up
        self.assertTrue(
            is_systemd_service_running(f'openvpn@{interface}.service'),
            f'openvpn@{interface}.service is not running',
        )

    def test_openvpn_server_dco_raw_option(self):
        # A raw option OpenVPN still offloads must leave the tunnel offloaded.
        # VyOS creates the device either way - verify() turns away the options
        # known to drop the offload, and beyond those it is the user's own
        # responsibility.
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_set(path + ['openvpn-option', '--persist-tun'])
        self.cli_commit()

        self.assertDcoDataPath(interface)

    def test_openvpn_server_dco_toggle(self):
        # Enabling the offload on a running interface must move the data path
        # into the Kernel. The interface already exists as a tun device, so a
        # stale one has to be dropped or the offload is silently declined.
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_commit()

        # without the offload the daemon is told to keep away from the Kernel
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))
        self.assertIn('disable-dco', read_file(f'/run/openvpn/{interface}.conf'))

        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertNotIn('disable-dco', read_file(f'/run/openvpn/{interface}.conf'))
        self.assertDcoDataPath(interface)

        # and back off again - the offloaded device must not survive either
        self.cli_delete(path + ['offload'])
        self.cli_commit()

        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))
        self.assertIn('disable-dco', read_file(f'/run/openvpn/{interface}.conf'))
        self.assertIsNone(get_ovpn_mode(interface))
        tmp = json.loads(cmdl(['ip', '-d', '-j', 'link', 'show', 'dev', interface]))
        self.assertEqual(tmp[0].get('linkinfo', {}).get('info_kind'), 'tun')

    def assertMtu(self, interface, mtu):
        # the daemon applies "tun-mtu" on its own once it brings the tunnel up
        tmp = None
        for _ in range(10):
            # the interface can briefly be gone while the daemon restarts
            tmp = (get_interface_config(interface) or {}).get('mtu')
            if tmp == mtu:
                break
            sleep(1)
        self.assertEqual(tmp, mtu)

    def main_pid(self, interface):
        return cmdl(
            [
                'systemctl',
                'show',
                '--property=MainPID',
                '--value',
                f'openvpn@{interface}.service',
            ]
        ).strip()

    def assertRestarted(self, interface, old_pid):
        # OpenVPN applies "tun-mtu" only when it brings the tunnel up, so the
        # MTU on the link alone - which VyOS sets too - can not tell
        pid = old_pid
        for _ in range(10):
            pid = self.main_pid(interface)
            if pid not in (old_pid, '0'):
                break
            sleep(1)
        self.assertNotIn(pid, (old_pid, '0'), f'openvpn@{interface} not restarted')

    def test_openvpn_server_dco_mtu(self):
        # The "ovpn" Kernel module does not clamp the MSS, so enabling the
        # offload must lower the MTU unless one is configured explicitly
        interface = 'vtun5000'
        path = base_path + [interface]
        config_file = f'/run/openvpn/{interface}.conf'

        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_commit()

        # the userspace data path keeps OpenVPN's own default and its mssfix
        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertMtu(interface, default_mtu)

        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertIn(f'tun-mtu {dco_default_mtu}', read_file(config_file))
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, dco_default_mtu)

        # an explicit MTU wins over the default, and takes a restart to apply
        pid = self.main_pid(interface)
        self.cli_set(path + ['mtu', '1380'])
        self.cli_commit()

        self.assertIn('tun-mtu 1380', read_file(config_file))
        self.assertRestarted(interface, pid)
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, 1380)

        # check validate() - one MTU only, a raw one would silently win
        self.cli_set(path + ['openvpn-option', '--tun-mtu 1400'])
        with self.assertRaisesRegex(ConfigSessionError, r'openvpn-option\s+tun-mtu'):
            self.cli_commit()

        # without the CLI one the raw option is honoured, no default added
        self.cli_delete(path + ['mtu'])
        self.cli_commit()

        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, 1400)

        # and once the raw option is gone, the default is back
        self.cli_delete(path + ['openvpn-option'])
        self.cli_commit()

        self.assertIn(f'tun-mtu {dco_default_mtu}', read_file(config_file))
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, dco_default_mtu)

        # an option merely named alike does not size the tunnel
        self.cli_set(path + ['openvpn-option', '--tun-mtu-max 1600'])
        self.cli_commit()

        self.assertIn(f'tun-mtu {dco_default_mtu}', read_file(config_file))
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, dco_default_mtu)
        self.cli_delete(path + ['openvpn-option'])

        # OpenVPN refuses "tun-mtu" next to "link-mtu", so a raw "link-mtu"
        # must keep the default out or the daemon would not start
        self.cli_set(path + ['openvpn-option', '--link-mtu 1450'])
        self.cli_commit()

        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertDcoDataPath(interface)

        # check validate() - the same goes for an explicit MTU
        self.cli_set(path + ['mtu', '1380'])
        with self.assertRaisesRegex(ConfigSessionError, r'openvpn-option\s+link-mtu'):
            self.cli_commit()
        self.cli_delete(path + ['mtu'])
        self.cli_delete(path + ['openvpn-option'])
        self.cli_commit()

        self.assertIn(f'tun-mtu {dco_default_mtu}', read_file(config_file))
        self.assertDcoDataPath(interface)
        self.assertMtu(interface, dco_default_mtu)

        # check validate() - IPv6 inside the tunnel needs its minimum MTU
        self.cli_set(path + ['server', 'subnet', '2001:db8::/64'])
        self.cli_set(path + ['mtu', '1200'])
        with self.assertRaisesRegex(ConfigSessionError, r'minimum\s+MTU\s+is\s+"1280"'):
            self.cli_commit()
        self.cli_delete(path + ['server', 'subnet', '2001:db8::/64'])
        self.cli_delete(path + ['mtu'])

        # and without the offload the default goes away with it
        self.cli_delete(path + ['offload'])
        self.cli_commit()

        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertMtu(interface, default_mtu)

    def test_openvpn_server_mtu(self):
        # Without the offload an MTU is only ever what the CLI asks for
        interface = 'vtun5000'
        path = base_path + [interface]
        config_file = f'/run/openvpn/{interface}.conf'

        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['mtu', '1380'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn('disable-dco', config)
        self.assertIn('tun-mtu 1380', config)
        self.assertMtu(interface, 1380)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

        # check validate() - OpenVPN refuses anything below its own minimum
        self.cli_set(path + ['mtu', '99'])
        with self.assertRaisesRegex(ConfigSessionError, r'at\s+least\s+100'):
            self.cli_commit()
        self.cli_set(path + ['mtu', '1380'])

        # check validate() - one MTU only, whichever raw option sizes it
        for option in ['--tun-mtu 1400', '--link-mtu 1450', '--udp-mtu 1450']:
            keyword = option.split()[0].lstrip('-')
            self.cli_set(path + ['openvpn-option', option])
            with self.assertRaisesRegex(
                ConfigSessionError, rf'openvpn-option\s+{keyword}'
            ):
                self.cli_commit()
            self.cli_delete(path + ['openvpn-option'])

        # dropping the MTU restarts the daemon, which then falls back to its
        # own default
        pid = self.main_pid(interface)
        self.cli_delete(path + ['mtu'])
        self.cli_commit()

        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertRestarted(interface, pid)
        self.assertMtu(interface, default_mtu)
        # a new PID alone would also come from a daemon stuck restarting
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

        # the XML default is no configured MTU, so a raw option sizing the
        # tunnel neither conflicts with it nor is overridden by it
        self.cli_set(path + ['openvpn-option', '--tun-mtu 1400'])
        self.cli_commit()

        self.assertNotIn('tun-mtu', read_file(config_file))
        self.assertMtu(interface, 1400)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

    def test_openvpn_site2site_dco_mtu(self):
        # the default applies to the point-to-point data path just the same
        interface = 'vtun5000'
        path = base_path + [interface]
        config_file = f'/run/openvpn/{interface}.conf'

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        self.assertIn(f'tun-mtu {dco_default_mtu}', read_file(config_file))
        self.assertDcoDataPath(interface, multipoint=False)
        self.assertMtu(interface, dco_default_mtu)

        self.cli_set(path + ['mtu', '1380'])
        self.cli_commit()

        self.assertIn('tun-mtu 1380', read_file(config_file))
        self.assertDcoDataPath(interface, multipoint=False)
        self.assertMtu(interface, 1380)

    def test_openvpn_site2site_mtu_ipv6(self):
        # IPv6 inside a site-to-site tunnel comes from its local-address
        interface = 'vtun5000'
        path = base_path + [interface]
        config_file = f'/run/openvpn/{interface}.conf'

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '2001:db8:1::1'])
        self.cli_set(path + ['remote-address', '2001:db8:ffff::1'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])
        self.cli_set(path + ['mtu', '1279'])

        # check validate() - IPv6 needs its minimum link MTU
        with self.assertRaisesRegex(ConfigSessionError, r'minimum\s+MTU\s+is\s+"1280"'):
            self.cli_commit()

        self.cli_set(path + ['mtu', '1280'])
        self.cli_commit()

        self.assertIn('tun-mtu 1280', read_file(config_file))
        self.assertMtu(interface, 1280)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

    def test_openvpn_server_dco_verify(self):
        # Configurations the "ovpn" Kernel module can not serve must be
        # rejected once data channel offload is requested
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_commit()

        config_file = f'/run/openvpn/{interface}.conf'
        self.assertDcoDataPath(interface)

        # check validate() - DCO is tun only
        self.cli_set(path + ['device-type', 'tap'])
        with self.assertRaisesRegex(ConfigSessionError, r'device-type\s+tun'):
            self.cli_commit()
        self.cli_set(path + ['device-type', 'tun'])

        # check validate() - DCO serves "topology subnet" only
        self.cli_set(path + ['server', 'topology', 'net30'])
        with self.assertRaisesRegex(ConfigSessionError, r'topology\s+subnet'):
            self.cli_commit()
        self.cli_set(path + ['server', 'topology', 'subnet'])

        # check validate() - DCO implements AES-GCM only
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes256'])
        with self.assertRaisesRegex(ConfigSessionError, r'support\s+cipher'):
            self.cli_commit()
        self.cli_delete(path + ['encryption', 'data-ciphers', 'aes256'])

        # check validate() - DCO has no compression
        self.cli_set(path + ['use-lzo-compression'])
        with self.assertRaisesRegex(ConfigSessionError, 'use-lzo-compression'):
            self.cli_commit()
        self.cli_delete(path + ['use-lzo-compression'])

        # check validate() - a raw option OpenVPN refuses to offload
        self.cli_set(path + ['openvpn-option', '--fragment 1300'])
        with self.assertRaisesRegex(ConfigSessionError, r'openvpn-option\s+fragment'):
            self.cli_commit()
        self.cli_delete(path + ['openvpn-option', '--fragment 1300'])

        # check validate() - a raw negotiation list overrides the CLI one, so a
        # cipher DCO can not serve must be caught there as well
        self.cli_set(path + ['openvpn-option', '--data-ciphers AES-256-CBC'])
        with self.assertRaisesRegex(ConfigSessionError, r'support\s+cipher'):
            self.cli_commit()
        self.cli_delete(path + ['openvpn-option', '--data-ciphers AES-256-CBC'])

        # check validate() - OpenVPN still honours the 2.4 name for it
        self.cli_set(path + ['openvpn-option', '--ncp-ciphers AES-256-CBC'])
        with self.assertRaisesRegex(ConfigSessionError, r'support\s+cipher'):
            self.cli_commit()
        self.cli_delete(path + ['openvpn-option', '--ncp-ciphers AES-256-CBC'])

        # an offloadable raw list is fine, ChaCha20-Poly1305 included
        self.cli_set(
            path + ['openvpn-option', '--data-ciphers AES-256-GCM:CHACHA20-POLY1305']
        )
        self.cli_commit()
        self.cli_delete(
            path + ['openvpn-option', '--data-ciphers AES-256-GCM:CHACHA20-POLY1305']
        )

        # so is the built-in list, which OpenVPN expands to AEAD ciphers alone
        self.cli_set(path + ['openvpn-option', '--data-ciphers DEFAULT'])
        self.cli_commit()
        self.cli_delete(path + ['openvpn-option', '--data-ciphers DEFAULT'])

        self.cli_commit()

        # every rejection above stopped in verify(), so nothing has touched the
        # interface yet - reconfigure it for real and check the offload survives
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes128gcm'])
        self.cli_delete(path + ['encryption', 'data-ciphers', 'aes256gcm'])
        self.cli_commit()

        self.assertIn('data-ciphers AES-128-GCM', read_file(config_file))
        self.assertDcoDataPath(interface)

    def test_openvpn_two_dco_interfaces(self):
        # The script runs once per interface, so the first invocation must not
        # take the Kernel module away while the second daemon still holds an
        # "ovpn" device - rmmod returns EBUSY and the commit used to fail.
        ifnames = ['vtun5030', 'vtun5031']

        for ii, ifname in enumerate(ifnames):
            path = base_path + [ifname]
            self.cli_set(path + ['device-type', 'tun'])
            self.cli_set(path + ['mode', 'server'])
            self.cli_set(path + ['local-port', str(2001 + ii)])
            self.cli_set(path + ['server', 'subnet', f'192.0.{30 + ii}.0/24'])
            self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
            self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
            self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
            self.cli_set(path + ['encryption', 'data-ciphers', 'aes256gcm'])
            self.cli_set(path + ['offload', 'dco'])

        self.cli_commit()

        # the premise of this test is that both daemons hold an "ovpn" device
        # when the first one goes away, so check the offload, not just the
        # service - assertDcoDataPath() covers the service too
        for ifname in ifnames:
            self.assertDcoDataPath(ifname)

        # both at once, so one daemon still holds the module when the other goes
        for ifname in ifnames:
            self.cli_delete(base_path + [ifname])
        self.cli_commit()

        for ifname in ifnames:
            self.assertNotIn(ifname, interfaces())

    def test_openvpn_server_subnet_topology(self):
        # Create OpenVPN server interfaces using different client subnets.
        # Validate configuration afterwards.

        auth_hash = 'sha256'
        num_range = range(20, 25)
        port = ''
        client1_routes = ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16']
        for ii in num_range:
            interface = f'vtun{ii}'
            subnet = f'192.0.{ii}.0/24'
            client_ip = inc_ip(subnet, '5')
            path = base_path + [interface]
            port = str(2000 + ii)

            self.cli_set(path + ['device-type', 'tun'])
            self.cli_set(path + ['encryption', 'data-ciphers', 'aes192'])
            self.cli_set(path + ['hash', auth_hash])
            self.cli_set(path + ['mode', 'server'])
            self.cli_set(path + ['local-port', port])
            self.cli_set(path + ['server', 'mfa', 'totp'])
            self.cli_set(path + ['server', 'subnet', subnet])
            self.cli_set(path + ['server', 'topology', 'subnet'])
            self.cli_set(path + ['keep-alive', 'failure-count', '5'])
            self.cli_set(path + ['keep-alive', 'interval', '5'])

            # clients
            self.cli_set(path + ['server', 'client', 'client1', 'ip', client_ip])
            for route in client1_routes:
                self.cli_set(path + ['server', 'client', 'client1', 'subnet', route])

            self.cli_set(path + ['replace-default-route'])
            self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
            self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
            self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
            self.cli_set(path + ['vrf', vrf_name])

        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            plugin = f'plugin "/usr/lib/openvpn/openvpn-otp.so" "otp_secrets=/config/auth/openvpn/{interface}-otp-secrets otp_slop=180 totp_t0=0 totp_step=30 totp_digits=6 password_is_cr=1"'
            subnet = f'192.0.{ii}.0/24'

            start_addr = inc_ip(subnet, '2')
            stop_addr = last_host_address(subnet)

            client_ip = inc_ip(subnet, '5')
            client_netmask = netmask_from_cidr(subnet)

            port = str(2000 + ii)

            config_file = f'/run/openvpn/{interface}.conf'
            client_config_file = f'/run/openvpn/ccd/{interface}/client1'
            config = read_file(config_file)

            self.assertIn(f'dev {interface}', config)
            self.assertIn(f'dev-type tun', config)
            self.assertIn(f'persist-key', config)
            self.assertIn(f'proto udp', config) # default protocol
            self.assertIn(f'auth {auth_hash}', config)
            self.assertIn(f'data-ciphers AES-192-CBC', config)
            self.assertIn(f'topology subnet', config)
            self.assertIn(f'lport {port}', config)
            self.assertIn(f'push "redirect-gateway def1"', config)
            self.assertIn(f'{plugin}', config)
            self.assertIn(f'keepalive 5 25', config)

            # TLS options
            self.assertIn(f'ca /run/openvpn/{interface}_ca.pem', config)
            self.assertIn(f'cert /run/openvpn/{interface}_cert.pem', config)
            self.assertIn(f'key /run/openvpn/{interface}_cert.key', config)
            self.assertIn(f'dh /run/openvpn/{interface}_dh.pem', config)

            # IP pool configuration
            netmask = IPv4Network(subnet).netmask
            network = IPv4Network(subnet).network_address
            self.assertIn(f'server {network} {netmask}', config)

            # Verify client
            client_config = read_file(client_config_file)

            self.assertIn(f'ifconfig-push {client_ip} {client_netmask}', client_config)
            for route in client1_routes:
                self.assertIn('iroute {} {}'.format(address_from_cidr(route), netmask_from_cidr(route)), client_config)

            self.assertTrue(process_named_running(PROCESS_NAME))
            self.assertEqual(get_vrf(interface), vrf_name)
            self.assertIn(interface, interfaces())

        # check that no interface remained after deleting them
        self.cli_delete(base_path)
        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            self.assertNotIn(interface, interfaces())

    def test_openvpn_missing_shared_secret_references(self):
        interface = 'vtun5099'
        path = base_path + [interface]
        missing_key = 'NONEXISTENT'
        pki_key_path = ['pki', 'openvpn', 'shared-secret', 'ovpn_test']

        self.cli_delete(pki_key_path)

        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['server', 'subnet', '10.20.30.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        self.cli_set(path + ['tls', 'auth-key', missing_key])
        with self.assertRaisesRegex(
            ConfigSessionError,
            rf'Invalid "tls auth-key" value "{missing_key}" on OpenVPN interface\s+{interface}',
        ):
            self.cli_commit()

        self.cli_delete(path + ['tls', 'auth-key'])
        self.cli_set(path + ['tls', 'crypt-key', missing_key])
        with self.assertRaisesRegex(
            ConfigSessionError,
            rf'Invalid "tls crypt-key" value "{missing_key}" on OpenVPN interface\s+{interface}',
        ):
            self.cli_commit()

        self.cli_delete(path + ['tls'])
        self.cli_delete(path + ['server'])
        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '10.0.0.2'])
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])
        self.cli_set(path + ['shared-secret-key', missing_key])
        with self.assertRaisesRegex(
            ConfigSessionError,
            rf'Invalid "shared-secret-key" value "{missing_key}" on OpenVPN interface\s+{interface}',
        ):
            self.cli_commit()

        self.cli_set(pki_key_path + ['key'], ovpn_key_data.replace('\n', ''))

    def test_openvpn_server_ip_version(self):
        # Test the server mode behavior combined with each IP protocol version

        auth_hash = 'sha256'
        port = '2000'

        interface = 'vtun20'
        subnet = '192.0.20.0/24'
        path = base_path + [interface]

        # Default behavior: client uses uspecified protocol version (udp)
        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes192'])
        self.cli_set(path + ['hash', auth_hash])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', port])
        self.cli_set(path + ['server', 'subnet', subnet])
        self.cli_set(path + ['server', 'topology', 'subnet'])

        self.cli_set(path + ['replace-default-route'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        self.cli_commit()

        start_addr = inc_ip(subnet, '2')
        stop_addr = last_host_address(subnet)

        config_file = f'/run/openvpn/{interface}.conf'
        config = read_file(config_file)

        self.assertIn(f'dev {interface}', config)
        self.assertIn(f'dev-type tun', config)
        self.assertIn(f'persist-key', config)
        self.assertIn(f'proto udp', config) # default protocol
        self.assertIn(f'auth {auth_hash}', config)
        self.assertIn(f'data-ciphers AES-192-CBC', config)
        self.assertIn(f'topology subnet', config)
        self.assertIn(f'lport {port}', config)
        self.assertIn(f'push "redirect-gateway def1"', config)

        # IPv4 only: server uses udp4 protocol
        self.cli_set(path + ['ip-version', 'ipv4'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp4', config)

        # IPv6 only: server uses udp6 protocol + bind ipv6only
        self.cli_set(path + ['ip-version', 'ipv6'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp6', config)
        self.assertIn(f'bind ipv6only', config)

        # IPv6 dual-stack: server uses udp6 protocol without bind ipv6only
        self.cli_set(path + ['ip-version', 'dual-stack'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp6', config)
        self.assertNotIn(f'bind ipv6only', config)

        self.cli_delete(base_path)
        self.cli_commit()

    def test_openvpn_site2site_verify(self):
        # Create one OpenVPN site2site interface and check required
        # verify() stages

        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])

        # check validate() - cipher negotiation cannot be enabled in site-to-site mode
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes192gcm'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['encryption'])

        # check validate() - must specify "local-address" or add interface to bridge
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['local-address', '2001:db8:1::1'])

        # check validate() - cannot specify more than 1 IPv4 local-address
        self.cli_set(path + ['local-address', '10.0.0.2'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['local-address', '10.0.0.2'])

        # check validate() - cannot specify more than 1 IPv6 local-address
        self.cli_set(path + ['local-address', '2001:db8:1::2'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['local-address', '2001:db8:1::2'])

        # check validate() - IPv4 "local-address" requires IPv4 "remote-address"
        # or IPv4 "local-address subnet"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['remote-address', '2001:db8:ffff::1'])

        # check validate() - Cannot specify more than 1 IPv4 "remote-address"
        self.cli_set(path + ['remote-address', '192.168.0.2'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['remote-address', '192.168.0.2'])

        # check validate() - Cannot specify more than 1 IPv6 "remote-address"
        self.cli_set(path + ['remote-address', '2001:db8:ffff::2'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(path + ['remote-address', '2001:db8:ffff::2'])

        # check validate() - Must specify one of "shared-secret-key" and "tls"
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])

        # check validate() - Must define "encryption cipher" or "encryption
        # data-ciphers-fallback" for site-to-site encryption
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(path + ['encryption', 'cipher', '3des'])

        self.cli_commit()

    def test_openvpn_site2site_dco_verify(self):
        # DCO has no static key data path
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'cipher', '3des'])
        self.cli_commit()

        # 2.7 refuses --secret without the compatibility directive
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('secret /run/openvpn/', config)
        self.assertIn('allow-deprecated-insecure-static-crypto', config)
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))

        # check validate() - DCO cannot be combined with a shared secret
        self.cli_set(path + ['offload', 'dco'])
        with self.assertRaisesRegex(ConfigSessionError, 'shared-secret-key'):
            self.cli_commit()

    def test_openvpn_site2site_dco_cipher(self):
        # "encryption cipher" reaches OpenVPN as --cipher, which on a
        # site-to-site tunnel also turns on the cipher fallback - so a non-AEAD
        # value would make OpenVPN decline the offload exactly like
        # "data-ciphers-fallback" does. verify_dco() does not need to say so
        # only because a cipher can never be combined with TLS, and DCO always
        # requires TLS. Pin that down: relaxing either rule brings the
        # combination back into reach.
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.1'])
        self.cli_set(path + ['remote-address', '192.168.0.1'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_set(path + ['encryption', 'cipher', '3des'])

        with self.assertRaisesRegex(ConfigSessionError, r'deprecated\s+for\s+TLS'):
            self.cli_commit()

        # without the cipher the same tunnel is accepted, so the rejection is
        # attributable and not an unrelated failure
        self.cli_delete(path + ['encryption', 'cipher'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256'])
        with self.assertRaisesRegex(ConfigSessionError, r'support\s+cipher'):
            self.cli_commit()

        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256gcm'])
        self.cli_commit()

        # a raw "--cipher" is the fallback cipher in this mode, so it decides
        # the offload the very same way
        self.cli_set(path + ['openvpn-option', '--cipher AES-256-CBC'])
        with self.assertRaisesRegex(ConfigSessionError, r'support\s+cipher'):
            self.cli_commit()

        self.cli_delete(path + ['openvpn-option', '--cipher AES-256-CBC'])
        self.cli_set(path + ['openvpn-option', '--cipher AES-256-GCM'])
        self.cli_commit()

        self.assertDcoDataPath(interface, multipoint=False)

    def test_openvpn_options(self):
        # Ensure OpenVPN process restart on openvpn-option CLI node change

        interface = 'vtun5001'
        path = base_path + [interface]
        encryption_cipher = 'aes256'

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '10.0.0.2'])
        self.cli_set(path + ['remote-address', '192.168.0.3'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'cipher', encryption_cipher])

        self.cli_commit()

        # Now verify the OpenVPN "raw" option passing. Once an openvpn-option is
        # added, modified or deleted from the CLI, OpenVPN daemon must be restarted
        cur_pid = process_named_running('openvpn')
        self.cli_set(path + ['openvpn-option', '--persist-tun'])
        self.cli_commit()

        # PID must be different as OpenVPN Must be restarted
        new_pid = process_named_running('openvpn')
        self.assertNotEqual(cur_pid, new_pid)
        cur_pid = new_pid

        self.cli_set(path + ['openvpn-option', '--persist-key'])
        self.cli_commit()

        # PID must be different as OpenVPN Must be restarted
        new_pid = process_named_running('openvpn')
        self.assertNotEqual(cur_pid, new_pid)
        cur_pid = new_pid

        self.cli_delete(path + ['openvpn-option'])
        self.cli_commit()

        # PID must be different as OpenVPN Must be restarted
        new_pid = process_named_running('openvpn')
        self.assertNotEqual(cur_pid, new_pid)
        cur_pid = new_pid

    def test_openvpn_site2site_bind_vrf(self):
        interface = 'vtun40'
        port = '3040'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '192.0.40.1'])
        self.cli_set(path + ['remote-address', '172.16.40.1'])
        self.cli_set(path + ['remote-host', '198.51.100.40'])
        self.cli_set(path + ['local-port', port])
        self.cli_set(path + ['remote-port', port])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])

        self.cli_set(path + ['bind-vrf', 'missing'])
        with self.assertRaisesRegex(ConfigSessionError, 'VRF "missing" does not exist'):
            self.cli_commit()

        self.cli_set(path + ['bind-vrf', vrf_name])
        self.cli_set(path + ['openvpn-option', '--bind-dev eth0'])
        with self.assertRaisesRegex(ConfigSessionError, 'openvpn-option bind-dev'):
            self.cli_commit()

        self.cli_delete(path + ['openvpn-option'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn(f'bind-dev {vrf_name}', config)

        # only the transport socket is in the VRF, not the tunnel interface
        socket = f'%{vrf_name}:{port}'
        self.assertIn(socket, wait_for_socket(port, socket))
        self.assertIsNone(get_vrf(interface))

        # both can be in the same VRF
        self.cli_set(path + ['vrf', vrf_name])
        self.cli_commit()
        self.assertEqual(get_vrf(interface), vrf_name)
        self.assertIn(socket, wait_for_socket(port, socket))
        self.cli_delete(path + ['vrf'])

        # changing bind-vrf restarts OpenVPN
        pid = self.main_pid(interface)
        self.cli_delete(path + ['bind-vrf'])
        self.cli_commit()
        self.assertRestarted(interface, pid)
        self.assertServiceRunning(interface)
        self.cli_set(path + ['bind-vrf', vrf_name])
        self.cli_commit()

        self.cli_delete(['vrf', 'name', vrf_name])
        with self.assertRaisesRegex(ConfigSessionError, f'bind-vrf of {interface}'):
            self.cli_commit()
        self.cli_discard()

        # local-host is an address in the VRF
        local_host = '198.51.100.140'
        dummy = ['interfaces', 'dummy', 'dum40']
        self.cli_set(dummy + ['address', f'{local_host}/32'])
        self.cli_set(dummy + ['vrf', vrf_name])
        self.addCleanup(self.cli_commit)
        self.addCleanup(self.cli_delete, dummy)
        self.cli_set(path + ['local-host', local_host])
        tmp = read_file('/proc/sys/net/ipv4/ip_nonlocal_bind')
        self.addCleanup(
            cmdl, ['sudo', 'sysctl', '-w', f'net.ipv4.ip_nonlocal_bind={tmp}']
        )
        cmdl(['sudo', 'sysctl', '-w', 'net.ipv4.ip_nonlocal_bind=0'])
        self.cli_commit()

        self.assertEqual(read_file('/proc/sys/net/ipv4/ip_nonlocal_bind'), '0')
        socket = f'{local_host}%{vrf_name}:{port}'
        self.assertIn(socket, wait_for_socket(port, socket))

    def test_openvpn_site2site_bind_vrf_dco(self):
        interface = 'vtun41'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-address', '192.0.41.1'])
        self.cli_set(path + ['remote-address', '172.16.41.1'])
        self.cli_set(path + ['remote-host', '198.51.100.41'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'role', 'active'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes256gcm'])
        self.cli_set(path + ['offload', 'dco'])
        self.cli_set(path + ['bind-vrf', vrf_name])

        with self.assertRaisesRegex(
            ConfigSessionError, r'DCO over UDP\s+is\s+incompatible'
        ):
            self.cli_commit()

        self.cli_set(path + ['protocol', 'tcp-passive'])
        self.cli_set(path + ['tls', 'role', 'passive'])
        self.cli_commit()

    def test_openvpn_site2site_interfaces_tun(self):
        # Create two OpenVPN site-to-site interfaces

        num_range = range(30, 35)
        port = ''
        local_address = ''
        remote_address = ''
        encryption_cipher = 'aes256'

        for ii in num_range:
            interface = f'vtun{ii}'
            local_address = f'192.0.{ii}.1'
            local_address_subnet = '255.255.255.252'
            remote_address = f'172.16.{ii}.1'
            path = base_path + [interface]
            port = str(3000 + ii)

            self.cli_set(path + ['local-address', local_address])

            # even numbers use tun type, odd numbers use tap type
            if ii % 2 == 0:
                self.cli_set(path + ['device-type', 'tun'])
            else:
                self.cli_set(path + ['device-type', 'tap'])
                self.cli_set(path + ['local-address', local_address, 'subnet-mask', local_address_subnet])

            self.cli_set(path + ['mode', 'site-to-site'])
            self.cli_set(path + ['local-port', port])
            self.cli_set(path + ['remote-port', port])
            self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
            self.cli_set(path + ['remote-address', remote_address])
            self.cli_set(path + ['encryption', 'cipher', encryption_cipher])
            self.cli_set(path + ['vrf', vrf_name])

        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            local_address = f'192.0.{ii}.1'
            remote_address = f'172.16.{ii}.1'
            port = str(3000 + ii)

            config_file = f'/run/openvpn/{interface}.conf'
            config = read_file(config_file)

            # even numbers use tun type, odd numbers use tap type
            if ii % 2 == 0:
                self.assertIn(f'dev-type tun', config)
                self.assertIn(f'ifconfig {local_address} {remote_address}', config)
            else:
                self.assertIn(f'dev-type tap', config)
                self.assertIn(f'ifconfig {local_address} {local_address_subnet}', config)

            self.assertIn(f'dev {interface}', config)
            self.assertIn(f'secret /run/openvpn/{interface}_shared.key', config)
            self.assertIn(f'lport {port}', config)
            self.assertIn(f'rport {port}', config)


            self.assertTrue(process_named_running(PROCESS_NAME))
            self.assertEqual(get_vrf(interface), vrf_name)
            self.assertIn(interface, interfaces())

            # must survive OpenVPN restarts
            tmp = get_interface_config(interface)
            self.assertTrue(tmp['linkinfo']['info_data']['persist'])


        # check that no interface remained after deleting them
        self.cli_delete(base_path)
        self.cli_commit()

        for ii in num_range:
            interface = f'vtun{ii}'
            self.assertNotIn(interface, interfaces())


    def test_openvpn_site2site_ip_version(self):
        # Test the site-to-site mode behavior combined with each IP protocol version

        encryption_cipher = 'aes256'

        interface = 'vtun30'
        local_address = '192.0.30.1'
        local_address_subnet = '255.255.255.252'
        remote_address = '172.16.30.1'
        path = base_path + [interface]
        port = '3030'

        self.cli_set(path + ['local-address', local_address])
        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['local-port', port])
        self.cli_set(path + ['remote-port', port])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['remote-address', remote_address])
        self.cli_set(path + ['encryption', 'cipher', encryption_cipher])

        self.cli_commit()

        config_file = f'/run/openvpn/{interface}.conf'
        config = read_file(config_file)

        self.assertIn(f'dev-type tun', config)
        self.assertIn(f'ifconfig {local_address} {remote_address}', config)
        self.assertIn(f'proto udp', config)
        self.assertIn(f'dev {interface}', config)
        self.assertIn(f'secret /run/openvpn/{interface}_shared.key', config)
        self.assertIn(f'lport {port}', config)
        self.assertIn(f'rport {port}', config)

        # IPv4 only: server uses udp4 protocol
        self.cli_set(path + ['ip-version', 'ipv4'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp4', config)

        # IPv6 only: server uses udp6 protocol + bind ipv6only
        self.cli_set(path + ['ip-version', 'ipv6'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'proto udp6', config)
        self.assertIn(f'bind ipv6only', config)

        # IPv6 dual-stack: not allowed in site-to-site mode
        self.cli_set(path + ['ip-version', 'dual-stack'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_path)
        self.cli_commit()

    def test_openvpn_site2site_keepalive_off(self):
        # site-to-site renders the keepalive as "ping"/"ping-restart" rather
        # than the "keepalive" helper, so a zero interval has to leave both
        # out: "ping 0" arms nothing while the "ping-restart" left behind
        # keeps tearing an idle tunnel down
        interface = 'vtun5002'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'site-to-site'])
        # not the dummy interface address setUpClass configures, which
        # OpenVPN would be assigning to the tunnel a second time
        self.cli_set(path + ['local-address', '10.0.20.1'])
        self.cli_set(path + ['remote-address', '10.0.20.2'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])
        self.cli_set(path + ['encryption', 'cipher', 'aes256'])
        self.cli_commit()

        # no keep-alive configured: default interval, 60 seconds timeout
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping 10', config.splitlines())
        self.assertIn('ping-restart 60', config.splitlines())

        self.cli_set(path + ['keep-alive', 'interval', '0'])
        self.cli_commit()

        # match on the directive, not on the text: "ping" is too short to
        # look for anywhere in the file
        config = read_file(f'/run/openvpn/{interface}.conf')
        directives = [line.split()[0] for line in config.splitlines() if line.strip()]
        self.assertNotIn('ping', directives)
        self.assertNotIn('ping-restart', directives)
        self.assertServiceRunning(interface)

        # without a failure-count the timeout is 60 seconds, rounded up to
        # whole intervals
        self.cli_set(path + ['keep-alive', 'interval', '10'])
        self.cli_commit()
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping-restart 60', config.splitlines())

        self.cli_set(path + ['keep-alive', 'interval', '7'])
        self.cli_commit()
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping-restart 63', config.splitlines())

        # but never less than two intervals
        self.cli_set(path + ['keep-alive', 'interval', '120'])
        self.cli_commit()
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping-restart 240', config.splitlines())

        # an enabled keepalive renders both, and the timeout is the interval
        # times the number of failures it tolerates
        self.cli_set(path + ['keep-alive', 'interval', '10'])
        self.cli_set(path + ['keep-alive', 'failure-count', '60'])
        self.cli_commit()

        # exact lines, not a substring of the file: "ping 10" would otherwise
        # be satisfied by a rendered "ping 100"
        config = read_file(f'/run/openvpn/{interface}.conf')
        lines = config.splitlines()
        self.assertIn('ping 10', lines)
        self.assertIn('ping-restart 600', lines)
        self.assertServiceRunning(interface)

        # check validate() - OpenVPN caps ping-restart at 24 hours, and
        # nothing doubles the value here the way it does for the server
        self.cli_set(path + ['keep-alive', 'interval', '600'])
        self.cli_set(path + ['keep-alive', 'failure-count', '145'])
        with self.assertRaisesRegex(ConfigSessionError, r'cannot\s+exceed\s+86400'):
            self.cli_commit()

        # 600 * 144 is exactly 24 hours, which OpenVPN still accepts
        self.cli_set(path + ['keep-alive', 'failure-count', '144'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping-restart 86400', config.splitlines())
        self.assertServiceRunning(interface)

        # a failure-count below 2 is deliberately allowed here, unlike the
        # server: it renders "ping-restart 10", a working "restart after one
        # missed ping"
        self.cli_set(path + ['keep-alive', 'interval', '10'])
        self.cli_set(path + ['keep-alive', 'failure-count', '1'])
        self.cli_commit()

        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('ping-restart 10', config.splitlines())

        self.cli_delete(base_path)
        self.cli_commit()

    def test_site2site_data_ciphers_fallback(self):
        vtun_if = 'vtun2010'
        path = ['interfaces', 'openvpn', vtun_if]

        # Configure a minimal site-to-site tunnel with data-ciphers-fallback
        self.cli_set(path + ['mode', 'site-to-site'])
        self.cli_set(path + ['encryption', 'data-ciphers-fallback', 'aes192'])
        self.cli_set(path + ['local-address', '10.0.1.1'])
        self.cli_set(path + ['remote-address', '10.0.1.2'])
        self.cli_set(path + ['shared-secret-key', 'ovpn_test'])

        self.cli_commit()

        config_file = f'/run/openvpn/{vtun_if}.conf'
        config = read_file(config_file)

        # Validate correct OpenVPN configuration rendering
        self.assertIn(f'dev {vtun_if}', config)
        self.assertIn('data-ciphers-fallback AES-192-CBC', config)

        # Ensure no other directives are rendered
        self.assertNotIn('cipher ', config)
        self.assertNotIn('data-ciphers ', config)

    def test_openvpn_server_server_bridge(self):
        # Create OpenVPN server interface using bridge.
        # Validate configuration afterwards.
        br_if = 'br0'
        vtun_if = 'vtun5010'
        auth_hash = 'sha256'
        path = base_path + [vtun_if]
        start_subnet = "192.168.0.100"
        stop_subnet = "192.168.0.200"
        mask_subnet = "255.255.255.0"
        gw_subnet = "192.168.0.1"

        self.cli_set(['interfaces', 'bridge', br_if, 'member', 'interface', vtun_if])
        self.cli_set(path + ['encryption', 'data-ciphers', 'aes192'])
        self.cli_set(path + ['hash', auth_hash])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['server', 'bridge', 'gateway', gw_subnet])
        self.cli_set(path + ['server', 'bridge', 'start', start_subnet])
        self.cli_set(path + ['server', 'bridge', 'stop', stop_subnet])
        self.cli_set(path + ['server', 'bridge', 'subnet-mask', mask_subnet])
        self.cli_set(path + ['keep-alive', 'failure-count', '5'])
        self.cli_set(path + ['keep-alive', 'interval', '5'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(path + ['device-type', 'tap'])
        self.cli_commit()

        config_file = f'/run/openvpn/{vtun_if}.conf'
        config = read_file(config_file)
        self.assertIn(f'dev {vtun_if}', config)
        self.assertIn(f'dev-type tap', config)
        self.assertIn('topology subnet', config)
        self.assertIn(f'proto udp', config) # default protocol
        self.assertIn(f'auth {auth_hash}', config)
        self.assertIn(f'data-ciphers AES-192-CBC', config)
        self.assertIn(f'mode server', config)
        self.assertIn(f'server-bridge {gw_subnet} {mask_subnet} {start_subnet} {stop_subnet}', config)
        self.assertIn(f'keepalive 5 25', config)

        # TLS options
        self.assertIn(f'ca /run/openvpn/{vtun_if}_ca.pem', config)
        self.assertIn(f'cert /run/openvpn/{vtun_if}_cert.pem', config)
        self.assertIn(f'key /run/openvpn/{vtun_if}_cert.key', config)
        self.assertIn(f'dh /run/openvpn/{vtun_if}_dh.pem', config)

        # check that no interface remained after deleting them
        self.cli_delete(['interfaces', 'bridge', br_if, 'member', 'interface', vtun_if])
        self.cli_delete(base_path)
        self.cli_commit()

    def test_openvpn_server_keepalive_limit(self):
        # The CLI ranges still allow a keepalive timeout beyond what OpenVPN
        # accepts once the limit lands
        interface = 'vtun5000'
        path = base_path + [interface]

        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['local-port', '2000'])
        self.cli_set(path + ['server', 'subnet', '192.0.2.0/24'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])

        # check validate() - OpenVPN needs both parameters positive and the
        # timeout at least twice the interval
        self.cli_set(path + ['keep-alive', 'failure-count', '1'])
        with self.assertRaisesRegex(ConfigSessionError, r'at\s+least\s+2'):
            self.cli_commit()

        # check validate() - interval * failure-count exceeds 12 hours
        self.cli_set(path + ['keep-alive', 'interval', '600'])
        self.cli_set(path + ['keep-alive', 'failure-count', '1000'])
        with self.assertRaisesRegex(ConfigSessionError, r'cannot\s+exceed\s+43200'):
            self.cli_commit()

        # 600 * 73 is only just over, so the constant is pinned from both sides
        self.cli_set(path + ['keep-alive', 'failure-count', '73'])
        with self.assertRaisesRegex(ConfigSessionError, r'cannot\s+exceed\s+43200'):
            self.cli_commit()

        # 600 * 72 is exactly 12 hours, which OpenVPN still accepts
        self.cli_set(path + ['keep-alive', 'failure-count', '72'])
        self.cli_commit()

        # a config the daemon refuses still commits, so check it came up
        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertIn('keepalive 600 43200', config)

        # "interval 0" turns keepalive off, which OpenVPN 2.7.6 no longer
        # spells "keepalive 0 0", so the directive has to stay out of the
        # file - the failure-count still commits whatever it says
        self.cli_set(path + ['keep-alive', 'interval', '0'])
        self.cli_set(path + ['keep-alive', 'failure-count', '1'])
        self.cli_commit()

        self.assertTrue(is_systemd_service_running(f'openvpn@{interface}.service'))
        config = read_file(f'/run/openvpn/{interface}.conf')
        self.assertNotIn('keepalive', config)

    def test_openvpn_server_reject_unconfigured_clients(self):
        # T8998: reject-unconfigured-clients without server client entries
        # must emit both client-config-dir and ccd-exclusive
        interface = 'vtun5020'
        path = base_path + [interface]
        subnet = '10.20.30.0/24'

        self.cli_set(path + ['device-type', 'tun'])
        self.cli_set(path + ['mode', 'server'])
        self.cli_set(path + ['keep-alive', 'failure-count', '5'])
        self.cli_set(path + ['keep-alive', 'interval', '5'])
        self.cli_set(path + ['tls', 'ca-certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'certificate', 'ovpn_test'])
        self.cli_set(path + ['tls', 'dh-params', 'ovpn_test'])
        self.cli_set(path + ['server', 'subnet', subnet])
        self.cli_set(path + ['server', 'reject-unconfigured-clients'])

        self.cli_commit()

        config_file = f'/run/openvpn/{interface}.conf'
        config = read_file(config_file)

        self.assertIn(f'client-config-dir /run/openvpn/ccd/{interface}', config)
        self.assertIn('ccd-exclusive', config)

        self.assertTrue(process_named_running(PROCESS_NAME))
        self.assertIn(interface, interfaces())

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
