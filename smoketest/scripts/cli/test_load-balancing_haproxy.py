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
import re
import textwrap
import unittest

from contextlib import contextmanager
from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.ifconfig import Interface
from vyos.template import get_default_port
from vyos.utils.process import call
from vyos.utils.process import cmdl
from vyos.utils.process import process_named_running
from vyos.utils.process import rc_cmd
from vyos.utils.file import read_file
from vyos.utils.misc import wait_for
from vyos.utils.network import check_port_availability
from vyos.utils.network import is_addr_assigned
from vyos.utils.network import is_ipv6_link_local
from vyos.utils.system import sysctl_read

PROCESS_NAME = 'haproxy'
HAPROXY_CONF = '/run/haproxy/haproxy.cfg'
base_path = ['load-balancing', 'haproxy']
proxy_interface = 'eth1'

haproxy_service_name = 'https_front'
haproxy_service_port = '4433'
haproxy_backend_name = 'bk-01'


@contextmanager
def allocate_port(port, address, vrf=None):
    """Keep TCP address:port busy with nc while the block runs"""
    vrf_exec = f'ip vrf exec {vrf} ' if vrf else ''
    call(f'sudo {vrf_exec}nc -lk -s {address} -p {port} &')
    try:
        yield
    finally:
        call('sudo pkill nc')


valid_ca_cert = """
MIIDnTCCAoWgAwIBAgIUewSDtLiZbhg1YEslMnqRl1shoPcwDQYJKoZIhvcNAQEL
BQAwVzELMAkGA1UEBhMCR0IxEzARBgNVBAgMClNvbWUtU3RhdGUxEjAQBgNVBAcM
CVNvbWUtQ2l0eTENMAsGA1UECgwEVnlPUzEQMA4GA1UEAwwHdnlvcy5pbzAeFw0y
NDA0MDEwNTQ3MzJaFw0yOTAzMzEwNTQ3MzJaMFcxCzAJBgNVBAYTAkdCMRMwEQYD
VQQIDApTb21lLVN0YXRlMRIwEAYDVQQHDAlTb21lLUNpdHkxDTALBgNVBAoMBFZ5
T1MxEDAOBgNVBAMMB3Z5b3MuaW8wggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEK
AoIBAQC/D6W27rfpdPIf16JHs8fx/7VehyCk8m03dPAQqv6wQiHF5xhXaFZER1+c
nf7oExp9zi/4HJ/KRbcc1loVArXtV0zwAUftBmUeezGVfxhCHKhP89GnV4NB97jj
klHFSxjEoT/0YvJQ1IV/3Cos1T5O8x14WIi31l7WQGYAyWxUXiP8QxGVmF3odEJo
O3e7Ew9HFkamvuL6Z6c4uAVMM7uYXme7q0OM49Wu7C9hj39ZKbjG5FFKZTj+zDKg
SbOiQaFk3blOky/e3ifNjZelGtussYPOMBkUirLvrSGGy7s3lm8Yp5PH5+UkVQB2
rZyxRdZTC9kh+dShR1s/qcPnDw7lAgMBAAGjYTBfMA8GA1UdEwEB/wQFMAMBAf8w
DgYDVR0PAQH/BAQDAgGGMB0GA1UdJQQWMBQGCCsGAQUFBwMCBggrBgEFBQcDATAd
BgNVHQ4EFgQU/HE2UPn8JQB/9EL52GquPxZqr5MwDQYJKoZIhvcNAQELBQADggEB
AIkMmqyoMqidTa3lvUPJNl4H+Ef/yPQkTkrsOd3WL8DQysyUdMLdQozr3K1bH5XB
wRxoXX211nu4WhN18LsFJRCuHBSxmaNkBGFyl+JNvhPUSI6j0somNMCS75KJ0ZDx
2HZsXmmJFF902VQxCR7vCIrFDrKDYq1e7GQbFS8t46FlpqivQMQWNPt18Bthj/1Y
lO2GKRWFCX8VlOW7FtDQ6B3oC1oAGHBBGogAx7/0gh9DnYBKT14V/kuWW3RNABZJ
ewHO1C6icQdnjtaREDyTP4oyL+uyAfXrFfbpti2hc00f8oYPQZYxj1yxl4UAdNij
mS6YqH/WRioGMe3tBVeSdoo=
"""

valid_ca_private_key = """
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC/D6W27rfpdPIf
16JHs8fx/7VehyCk8m03dPAQqv6wQiHF5xhXaFZER1+cnf7oExp9zi/4HJ/KRbcc
1loVArXtV0zwAUftBmUeezGVfxhCHKhP89GnV4NB97jjklHFSxjEoT/0YvJQ1IV/
3Cos1T5O8x14WIi31l7WQGYAyWxUXiP8QxGVmF3odEJoO3e7Ew9HFkamvuL6Z6c4
uAVMM7uYXme7q0OM49Wu7C9hj39ZKbjG5FFKZTj+zDKgSbOiQaFk3blOky/e3ifN
jZelGtussYPOMBkUirLvrSGGy7s3lm8Yp5PH5+UkVQB2rZyxRdZTC9kh+dShR1s/
qcPnDw7lAgMBAAECggEAGm+j0kf9koPn7Jf9kEZD6CwlgEraLXiNvBqmDOhcDS9Z
VPTA3XdGWHQ3uofx+VKLW9TntkDfqzEyQP83v6h8W7a0opDKzvUPkMQi/Dh1ttAY
SdfGrozhUINiRbq9LbtSVgKpwrreJGkDf8mK3GE1Gd9xuHEnmahDvwlyE7HLF3Eh
2xJDSAPx3OxcjR5hW7vbojhVCyCfuYTlZB86f0Sb8SqxZMt/y2zKmbzoTqpUBWbg
lBnE7GJoNR07DWjxvEP8r6kQMh670I01SUR42CSK8X8asHhhZHUcggsNno+BBc6K
sy4HzDIYIay6oy0atcVzKsGrlNCveeAiSEcw7x2yAQKBgQDsXz2FbhXYV5Vbt4wU
5EWOa7if/+FG+TcVezOF3xlNBgykjXHQaYTYHrJq0qsEFrNT3ZGm9ezY4LdF3BTt
5z/+i8QlCCw/nr3N7JZx6U5+OJl1j3NLFoFx3+DXo31pgJJEQCHHwdCkF5IuOcZ/
b3nXkRZ80BVv7XD6F9bMHEwLYQKBgQDO7THcRDbsE6/+7VsTDf0P/JENba3DBBu1
gjb1ItL5FHJwMgnkUadRZRo0QKye848ugribed39qSoJfNaBJrAT5T8S/9q+lXft
vXUckcBO1CKNaP9gqF5fPIdNHf64GbmCiiHjOTE3rwJjkxJPpzLXyvgBO4aLeesK
ThBdW+iWBQKBgD3crz08knsMcQqP/xl4pLuhdbBqR4tLrh7xH4rp2LVP3/8xBZiG
BT6Kyicq+5cWWdiZJIWN127rYQvnjZK18wmriqomeW4tHX/Ha5hkdyaRqZga8xGz
0iz7at0E7M2v2JgEMNMW5oQLpzZx6IFxq3G/hyMjUnj4q5jIpG7G+SABAoGBAKgT
8Ika+4WcpDssrup2VVTT8Tp4GUkroBo6D8vkInvhiObrLi+/x2mM9tD0q4JdEbNU
yQC454EwFA4q0c2MED/I2QfkvNhLbmO0nVi8ZvlgxEQawjzP5f/zmW8haxI9Cvsm
mkoH3Zt+UzFwd9ItXFX97p6JrErEmA8Bw7chfXXFAoGACWR/c+s7hnX6gzyah3N1
Db0xAaS6M9fzogcg2OM1i/6OCOcp4Sh1fmPG7tN45CCnFkhgVoRkSSA5MJAe2I/r
xFm72VX7567T+4qIFua2iDxIBA/Z4zmj+RYfhHGPYZjdSjprKJxY6QOv5aoluBvE
mlLy1Hmcry+ukWZtWezZfGY=
"""

valid_cert = """
MIIDsTCCApmgAwIBAgIUDKOfYIwwtjww0vAMvJnXnGLhL+0wDQYJKoZIhvcNAQEL
BQAwVzELMAkGA1UEBhMCR0IxEzARBgNVBAgMClNvbWUtU3RhdGUxEjAQBgNVBAcM
CVNvbWUtQ2l0eTENMAsGA1UECgwEVnlPUzEQMA4GA1UEAwwHdnlvcy5pbzAeFw0y
NDA0MDEwNTQ5NTdaFw0yNTA0MDEwNTQ5NTdaMFcxCzAJBgNVBAYTAkdCMRMwEQYD
VQQIDApTb21lLVN0YXRlMRIwEAYDVQQHDAlTb21lLUNpdHkxDTALBgNVBAoMBFZ5
T1MxEDAOBgNVBAMMB3Z5b3MuaW8wggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEK
AoIBAQCHtW25Umt6rqm2gfzqAZg1/VsqefZwAqIUAm2T3VwHQZ/2tNdr8ROWASii
W5PToC7N8StMwFl2YoIof+MXGMO00toTTJePZOJKjF9U9hL3kuYuY1+yng4fl+E0
96xVobb2KY4lMZ2rVwmpB7jkNO2LWxbJ6vHKcwMOhlx/8NEKIoVmkBT1Zkgy5dgn
PgTtJcdVIU75XhQWqBmAUsMmACuZfqSYJbAv3hHz5V+Ejt0dI6mlGM7TXsCC9tKM
64paIKZooFm78IsxJ26jHpZ8eh+SDBz0VBydBFWXm8VhOJ8NlZ1opAh3AWxFZDGt
49uOsy82VmUcHPyoZ8DKYkBFHfSpAgMBAAGjdTBzMAwGA1UdEwEB/wQCMAAwDgYD
VR0PAQH/BAQDAgeAMBMGA1UdJQQMMAoGCCsGAQUFBwMBMB0GA1UdDgQWBBTeTcgM
pRxAMjVBirjzo2QUu5H5fzAfBgNVHSMEGDAWgBT8cTZQ+fwlAH/0QvnYaq4/Fmqv
kzANBgkqhkiG9w0BAQsFAAOCAQEAi4dBcH7TIYwWRW6bWRubMA7ztonV4EYb15Zf
9yNafMWAEEBOii/DFo+j/ky9oInl7ZHw7gTIyXfLEarX/bM6fHOgiyj4zp3u6RnH
5qlBypu/YCnyPjE/GvV05m2rrXnxZ4rCtcoO4u/HyGbV+jGnCmjShKICKyu1FdMd
eeZRrLKPO/yghadGH34WVQnrbaorwlbi+NjB6fxmZQx5HE/SyK/9sb6WCpLMGHoy
MpdQo3lV1ewtL3ElIWDq6mO030Mo5pwpjIU+8yHHNBVzg6mlGVgQPAp0gbUei9aP
CJ8SLmMEi3NDk0E/sPgVC17e6bf2bx2nRuXROZekG2dd90Iu8g==
"""

valid_cert_private_key = """
MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQCHtW25Umt6rqm2
gfzqAZg1/VsqefZwAqIUAm2T3VwHQZ/2tNdr8ROWASiiW5PToC7N8StMwFl2YoIo
f+MXGMO00toTTJePZOJKjF9U9hL3kuYuY1+yng4fl+E096xVobb2KY4lMZ2rVwmp
B7jkNO2LWxbJ6vHKcwMOhlx/8NEKIoVmkBT1Zkgy5dgnPgTtJcdVIU75XhQWqBmA
UsMmACuZfqSYJbAv3hHz5V+Ejt0dI6mlGM7TXsCC9tKM64paIKZooFm78IsxJ26j
HpZ8eh+SDBz0VBydBFWXm8VhOJ8NlZ1opAh3AWxFZDGt49uOsy82VmUcHPyoZ8DK
YkBFHfSpAgMBAAECggEABofhw0W/ACEMcAjmpNTFkFCUXPGQXWDVD7EzuIZSNdOv
yOm4Rbys6H6/B7wwO6KVagoBf1Cw5Xh1YtFPuoZxsZ+liMD6eLc+SB/j/RTYAhPO
0bvsyK3gSF8w4nGKWLce9M74ZRwThkG6qGijmlDdPyP3r2kn8GoTQzVOWYZbavk/
H3uE6PsZSWjOY+Mnm3vEmeItPYKGZ5+IP+YiTqZ4NCggBwH7csnR3/kbwY5Ns7jl
3Av+EAdIeUwDNeMfLTzN7GphJR7gL6YQIhGKxE+W0GHXL2FubnnrFx8G75HFh1ay
GkJXEqY5Lbd+7VPS0KcQdwhMSSoJsY5GUORUqrU80QKBgQC/0wJSu+Gfe7dONIby
mnGRppSRIQVRjCjbVIN+Y2h1Kp3aK0qDpV7KFLCiUUtz9rWHR/NB4cDaIW543T55
/jXUMD2j3EqtbtlsVQfDLQV7DyDrMmBAs4REHmyZmWTzHjCDUO79ahdOlZs34Alz
wfpX3L3WVYGIAJKZtsUZ8FbrGQKBgQC1HFgVZ1PqP9/pW50RMh06BbQrhWPGiWgH
Rn5bFthLkp3uqr9bReBq9tu3sqJuAhFudH68wup+Z+fTcHAcNg2Rs+Q+IKnULdB/
UQHYoPjeWOvHAuOmgn9iD9OD7GCIv8fZmLit09vAsOWq+NKNBKCknGM70CDrvAlQ
lOAUa34YEQKBgQC5i8GThWiYe3Kzktt1jy6LVDYgq3AZkRl0Diui9UT1EGPfxEAv
VqZ5kcnJOBlj8h9k25PRBi0k0XGqN1dXaS1oMcFt3ofdenuU7iqz/7htcBTHa9Lu
wrYNreAeMuISyADlBEQnm5cvzEZ3pZ1++wLMOhjmWY8Rnnwvczrz/CYXAQKBgH+t
vcNJFvWblkUzWuWWiNgw0TWlUhPTJs2KOuYIku+kK0bohQLZnj6KTZeRjcU0HAnc
gsScPShkJCEBsWeSC7reMVhDOrbknYpEF6MayJgn5ABm3wqyEQ+WzKzCZcPCQCf8
7KVPKCsOCrufsv/LdVzXC3ZNYggOhhqS+e4rYbehAoGBAIsq252o3vgrunzS5FZx
IONA2FvYrxVbDn5aF8WfNSdKFy3CAlt0P+Fm8gYbrKylIfMXpL8Oqc9RJou5onZP
ZXLrtgVJR9W020qTurO2f91qfU8646n11hR9ObBB1IYbagOU0Pw1Nrq/FRp/u2tx
7i7xFz2WEiQeSCPaKYOiqM3t
"""


def parse_haproxy_config() -> dict:
    config_str = read_file(HAPROXY_CONF)
    section_pattern = re.compile(r'^(global|defaults|frontend\s+\S+|backend\s+\S+)', re.MULTILINE)
    sections = {}

    matches = list(section_pattern.finditer(config_str))

    for i, match in enumerate(matches):
        section_name = match.group(1).strip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(config_str)
        section_body = config_str[start:end]
        dedented_body = textwrap.dedent(section_body).strip()
        sections[section_name] = dedented_body

    return sections
class TestLoadBalancingReverseProxy(VyOSUnitTestSHIM.TestCase):
    def tearDown(self):
        # Check for running process
        self.assertTrue(process_named_running(PROCESS_NAME))

        self.cli_delete(['interfaces', 'ethernet', proxy_interface, 'address'])
        self.cli_delete(base_path)
        self.cli_delete(['pki'])
        self.cli_commit()

        # Process must be terminated after deleting the config
        self.assertFalse(process_named_running(PROCESS_NAME))

        # always forward to base class
        super().tearDown()

    def base_config(self):
        self.cli_set(base_path + ['service', haproxy_service_name, 'mode', 'http'])
        self.cli_set(base_path + ['service', haproxy_service_name, 'port', haproxy_service_port])
        self.cli_set(base_path + ['service', haproxy_service_name, 'backend', haproxy_backend_name])

        self.cli_set(base_path + ['backend', haproxy_backend_name, 'mode', 'http'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'server', haproxy_backend_name, 'address', '192.0.2.11'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'server', haproxy_backend_name, 'port', '9090'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'server', haproxy_backend_name, 'send-proxy'])

        self.cli_set(base_path + ['global-parameters', 'max-connections', '1000'])

    def configure_pki(self):

        # Valid CA
        self.cli_set(['pki', 'ca', 'smoketest', 'certificate', valid_ca_cert.replace('\n','')])
        self.cli_set(['pki', 'ca', 'smoketest', 'private', 'key', valid_ca_private_key.replace('\n','')])

        # Valid cert
        self.cli_set(['pki', 'certificate', 'smoketest', 'certificate', valid_cert.replace('\n','')])
        self.cli_set(['pki', 'certificate', 'smoketest', 'private', 'key', valid_cert_private_key.replace('\n','')])

    def test_reverse_proxy_domain(self):
        domains_bk_first = ['n1.example.com', 'n2.example.com', 'n3.example.com']
        domain_bk_second = 'n5.example.com'
        frontend = 'vyos_smoketest'
        front_port = '4433'
        bk_server_first = '192.0.2.11'
        bk_server_second = '192.0.2.12'
        bk_first_name = 'vyosbk-01'
        bk_second_name = 'vyosbk-02'
        bk_server_port = '9090'
        mode = 'http'
        rule_ten = '10'
        rule_twenty = '20'
        rule_thirty = '30'
        rule_forty = '40'
        send_proxy = 'send-proxy'
        max_connections = '1000'

        back_base = base_path + ['backend']

        self.cli_set(base_path + ['service', frontend, 'mode', mode])
        self.cli_set(base_path + ['service', frontend, 'port', front_port])
        for domain in domains_bk_first:
            self.cli_set(base_path + ['service', frontend, 'rule', rule_ten, 'domain-name', domain])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_ten, 'set', 'backend', bk_first_name])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_twenty, 'domain-name', domain_bk_second])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_twenty, 'set', 'backend', bk_second_name])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_thirty, 'url-path', 'end', '/test'])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_thirty, 'set', 'backend', bk_second_name])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_forty, 'domain-name', domain_bk_second])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_forty, 'set', 'backend', bk_second_name])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_forty, 'wildcard-domain'])

        self.cli_set(back_base + [bk_first_name, 'mode', mode])
        self.cli_set(back_base + [bk_first_name, 'server', bk_first_name, 'address', bk_server_first])
        self.cli_set(back_base + [bk_first_name, 'server', bk_first_name, 'port', bk_server_port])
        self.cli_set(back_base + [bk_first_name, 'server', bk_first_name, send_proxy])

        self.cli_set(back_base + [bk_second_name, 'mode', mode])
        self.cli_set(back_base + [bk_second_name, 'server', bk_second_name, 'address', bk_server_second])
        self.cli_set(back_base + [bk_second_name, 'server', bk_second_name, 'port', bk_server_port])
        self.cli_set(back_base + [bk_second_name, 'server', bk_second_name, 'backup'])

        self.cli_set(base_path + ['global-parameters', 'max-connections', max_connections])

        # commit changes
        self.cli_commit()

        config = read_file(HAPROXY_CONF)

        # Global
        self.assertIn(f'maxconn {max_connections}', config)

        # Frontend
        self.assertIn(f'frontend {frontend}', config)
        self.assertIn(f'bind [::]:{front_port} v4v6', config)
        self.assertIn(f'mode {mode}', config)
        for domain in domains_bk_first:
            self.assertIn(f'acl {rule_ten} hdr(host) -i {domain}', config)
        self.assertIn(f'use_backend {bk_first_name} if {rule_ten}', config)
        self.assertIn(f'acl {rule_twenty} hdr(host) -i {domain_bk_second}', config)
        self.assertIn(f'use_backend {bk_second_name} if {rule_twenty}', config)
        self.assertIn(f'acl {rule_thirty} path -i -m end /test', config)
        self.assertIn(f'use_backend {bk_second_name} if {rule_thirty}', config)
        self.assertIn(f'acl {rule_forty} hdr(host) -i -m end .{domain_bk_second}', config)
        self.assertIn(f'use_backend {bk_second_name} if {rule_forty}', config)

        # Backend
        self.assertIn(f'backend {bk_first_name}', config)
        self.assertIn(f'balance roundrobin', config)
        self.assertIn(f'option forwardfor', config)
        self.assertIn('http-request add-header X-Forwarded-Proto https if { ssl_fc }', config)
        self.assertIn(f'mode {mode}', config)
        self.assertIn(f'server {bk_first_name} {bk_server_first}:{bk_server_port} send-proxy', config)

        self.assertIn(f'backend {bk_second_name}', config)
        self.assertIn(f'mode {mode}', config)
        self.assertIn(f'server {bk_second_name} {bk_server_second}:{bk_server_port}', config)
        self.assertIn(f'server {bk_second_name} {bk_server_second}:{bk_server_port} backup', config)

    def test_reverse_proxy_cert_not_exists(self):
        self.base_config()
        self.cli_set(base_path + ['service', haproxy_service_name, 'ssl', 'certificate', 'cert'])

        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()
        # self.assertIn('\nCertificates does not exist in PKI\n', str(e.exception))

        self.cli_delete(base_path)
        self.configure_pki()

        self.base_config()
        self.cli_set(base_path + ['service', haproxy_service_name, 'ssl', 'certificate', 'cert'])

        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()
        # self.assertIn('\nCertificate "cert" does not exist\n', str(e.exception))

        self.cli_delete(base_path + ['service', haproxy_service_name, 'ssl', 'certificate', 'cert'])
        self.cli_set(base_path + ['service', haproxy_service_name, 'ssl', 'certificate', 'smoketest'])
        self.cli_commit()

    def test_reverse_proxy_ca_not_exists(self):
        self.base_config()
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'ca-test'])

        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()
        # self.assertIn('\nCA certificates does not exist in PKI\n', str(e.exception))

        self.cli_delete(base_path)
        self.configure_pki()

        self.base_config()
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'ca-test'])

        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()
        # self.assertIn('\nCA certificate "ca-test" does not exist\n', str(e.exception))

        self.cli_delete(base_path + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'ca-test'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'smoketest'])
        self.cli_commit()

    def test_reverse_proxy_backend_ssl_no_verify(self):
        # Setup base
        self.configure_pki()
        self.base_config()

        # Set no-verify option
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'no-verify'])
        self.cli_commit()

        # Test no-verify option
        config = read_file(HAPROXY_CONF)
        self.assertIn(f'server {haproxy_backend_name} 192.0.2.11:9090 send-proxy ssl verify none', config)

        # Test setting ca-certificate alongside no-verify option fails, to test config validation
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'smoketest'])
        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()

    def test_reverse_proxy_backend_websocket(self):
        t_tunnel = '3600'
        opt_server_close = 'http-server-close'

        # Setup base
        self.configure_pki()
        self.base_config()

        # Set minimal backend websocket configuration
        self.cli_set(base_path + ['backend', haproxy_backend_name, opt_server_close])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'timeout', 'tunnel', t_tunnel])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'no-verify'])

        self.cli_commit()

        # Ensure 'http-server-close' is not used in tcp mode, to test config validation
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'mode', 'tcp'])
        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()

        config = read_file(HAPROXY_CONF)
        self.assertIn(f'option {opt_server_close}', config)
        self.assertIn(f'timeout tunnel {t_tunnel}s', config)
        self.assertIn('option forwardfor', config)
        self.assertIn(' http-request set-header X-Forwarded-Port %[dst_port]', config)
        self.assertIn('http-request add-header X-Forwarded-Proto https if { ssl_fc }', config)
        self.assertIn(f'server {haproxy_backend_name} 192.0.2.11:9090 send-proxy ssl verify none', config)

    def test_reverse_proxy_backend_ssl_checks_only(self):
        # Setup base
        self.configure_pki()
        self.base_config()

        # TCP passthrough, the intended use case
        self.cli_set(base_path + ['service', haproxy_service_name, 'mode', 'tcp'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'mode', 'tcp'])

        # checks-only alone is inert: requires no-verify or ca-certificate
        self.cli_set(
            base_path + ['backend', haproxy_backend_name, 'ssl', 'checks-only']
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # checks-only requires at least one server with check enabled
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'ssl', 'no-verify'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            base_path
            + ['backend', haproxy_backend_name, 'server', haproxy_backend_name, 'check']
        )
        self.cli_commit()

        # Health check uses TLS, forwarded traffic is untouched (no bare ssl keyword)
        config = read_file(HAPROXY_CONF)
        self.assertIn(
            f'server {haproxy_backend_name} 192.0.2.11:9090 check send-proxy check-ssl verify none',
            config,
        )

        # Same with certificate verification against a CA
        self.cli_delete(
            base_path + ['backend', haproxy_backend_name, 'ssl', 'no-verify']
        )
        self.cli_set(
            base_path
            + ['backend', haproxy_backend_name, 'ssl', 'ca-certificate', 'smoketest']
        )
        self.cli_commit()

        config = read_file(HAPROXY_CONF)
        self.assertIn(
            f'server {haproxy_backend_name} 192.0.2.11:9090 check send-proxy check-ssl ca-file /run/haproxy/smoketest.pem',
            config,
        )

    def test_reverse_proxy_backend_http_check(self):
        # Setup base
        self.base_config()

        # Set http-check
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'http-check', 'method', 'get'])
        self.cli_commit()

        # Test http-check
        config = read_file(HAPROXY_CONF)
        self.assertIn('option httpchk', config)
        self.assertIn('http-check send meth GET', config)

        # Set http-check with uri and status
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'http-check', 'uri', '/health'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'http-check', 'expect', 'status', '200'])
        self.cli_commit()

        # Test http-check with uri and status
        config = read_file(HAPROXY_CONF)
        self.assertIn('option httpchk', config)
        self.assertIn('http-check send meth GET uri /health', config)
        self.assertIn('http-check expect status 200', config)

        # Set http-check with string
        self.cli_delete(base_path + ['backend', haproxy_backend_name, 'http-check', 'expect', 'status', '200'])
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'http-check', 'expect', 'string', 'success'])
        self.cli_commit()

        # Test http-check with string
        config = read_file(HAPROXY_CONF)
        self.assertIn('option httpchk', config)
        self.assertIn('http-check send meth GET uri /health', config)
        self.assertIn('http-check expect string success', config)

        # Test configuring both http-check & health-check fails validation script
        self.cli_set(base_path + ['backend', haproxy_backend_name, 'health-check', 'ldap'])
        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()

    def assert_alpn_negotiated(self, protocol):
        """Offer h2 and http/1.1 to the frontend, wait until it picks protocol"""
        # Bounded by timeout(1), a hung handshake is killed and retried
        command = (
            f'timeout 5 openssl s_client -connect 127.0.0.1:{haproxy_service_port} '
            '-alpn h2,http/1.1 </dev/null'
        )
        self.assertTrue(
            wait_for(
                lambda: f'ALPN protocol: {protocol}\n' in rc_cmd(command)[1],
                interval=0.5,
                timeout=10,
            ),
            f'ALPN protocol "{protocol}" not negotiated',
        )

    def test_reverse_proxy_alpn(self):
        front_path = base_path + ['service', haproxy_service_name]
        back_path = base_path + ['backend', haproxy_backend_name]

        self.configure_pki()
        self.base_config()
        self.cli_set(front_path + ['ssl', 'certificate', 'smoketest'])
        self.cli_commit()

        # HTTP/1.1 only by default, HAProxy would offer h2 otherwise
        config = parse_haproxy_config()
        self.assertIn(
            f'bind [::]:{haproxy_service_port} v4v6 ssl crt /run/haproxy/smoketest.pem alpn http/1.1',
            config[f'frontend {haproxy_service_name}'],
        )
        self.assertNotIn('alpn', config[f'backend {haproxy_backend_name}'])
        self.assert_alpn_negotiated('http/1.1')

        # A set value replaces the default, so both must be set
        self.cli_set(front_path + ['alpn', 'http1.1'])
        self.cli_set(front_path + ['alpn', 'http2'])
        self.cli_commit()
        config = parse_haproxy_config()
        self.assertIn(
            'ssl crt /run/haproxy/smoketest.pem alpn h2,http/1.1',
            config[f'frontend {haproxy_service_name}'],
        )
        self.assert_alpn_negotiated('h2')

        # HTTP/2 only
        self.cli_delete(front_path + ['alpn', 'http1.1'])
        self.cli_commit()
        config = parse_haproxy_config()
        self.assertIn(
            'ssl crt /run/haproxy/smoketest.pem alpn h2',
            config[f'frontend {haproxy_service_name}'],
        )
        self.assertNotIn('http/1.1', config[f'frontend {haproxy_service_name}'])
        self.assert_alpn_negotiated('h2')

        # Without TLS, HTTP/2 only means cleartext h2
        self.cli_delete(front_path + ['ssl'])
        self.cli_commit()
        config = parse_haproxy_config()
        # Empty ssl options leave extra spaces on the bind line
        self.assertRegex(
            config[f'frontend {haproxy_service_name}'],
            rf'bind \[::\]:{haproxy_service_port} v4v6\s+proto h2\b',
        )

        # Both protocols: HAProxy detects cleartext HTTP/2 on its own
        self.cli_set(front_path + ['alpn', 'http1.1'])
        self.cli_commit()
        config = parse_haproxy_config()
        self.assertNotIn('proto', config[f'frontend {haproxy_service_name}'])

        # HTTP/1.1 only must not upgrade to cleartext HTTP/2
        self.cli_delete(front_path + ['alpn', 'http2'])
        self.cli_commit()
        config = parse_haproxy_config()
        # Empty ssl options leave extra spaces on the bind line
        self.assertRegex(
            config[f'frontend {haproxy_service_name}'],
            rf'bind \[::\]:{haproxy_service_port} v4v6\s+proto h1\b',
        )
        self.cli_set(front_path + ['alpn', 'http2'])
        self.cli_delete(front_path + ['alpn', 'http1.1'])

        # Backend over TLS negotiates the protocol with ALPN
        self.cli_set(back_path + ['ssl', 'no-verify'])
        self.cli_set(back_path + ['alpn', 'http1.1'])
        self.cli_set(back_path + ['alpn', 'http2'])
        self.cli_commit()
        config = parse_haproxy_config()
        self.assertIn(
            f'server {haproxy_backend_name} 192.0.2.11:9090 send-proxy ssl verify none alpn h2,http/1.1',
            config[f'backend {haproxy_backend_name}'],
        )

        # Without TLS, both protocols cannot be negotiated
        self.cli_delete(back_path + ['ssl'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(back_path + ['alpn', 'http1.1'])
        self.cli_commit()
        config = parse_haproxy_config()
        self.assertIn(
            f'server {haproxy_backend_name} 192.0.2.11:9090 send-proxy proto h2',
            config[f'backend {haproxy_backend_name}'],
        )

        # HTTP/2 requires http mode
        self.cli_set(back_path + ['mode', 'tcp'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(back_path + ['mode', 'http'])
        self.cli_set(front_path + ['mode', 'tcp'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(front_path + ['mode', 'http'])
        self.cli_commit()

    def test_reverse_proxy_tcp_mode(self):
        frontend = 'tcp_8443'
        mode = 'tcp'
        front_port = '8433'
        tcp_request_delay = "5000"
        rule_thirty = '30'
        domain_bk = 'n6.example.com'
        ssl_opt = "req-ssl-sni"
        bk_name = 'bk-03'
        bk_server = '192.0.2.11'
        bk_server_port = '9090'

        back_base = base_path + ['backend']

        self.cli_set(base_path + ['service', frontend, 'mode', mode])
        self.cli_set(base_path + ['service', frontend, 'port', front_port])
        self.cli_set(base_path + ['service', frontend, 'tcp-request', 'inspect-delay', tcp_request_delay])

        self.cli_set(base_path + ['service', frontend, 'rule', rule_thirty, 'domain-name', domain_bk])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_thirty, 'ssl', ssl_opt])
        self.cli_set(base_path + ['service', frontend, 'rule', rule_thirty, 'set', 'backend', bk_name])

        self.cli_set(back_base + [bk_name, 'mode', mode])
        self.cli_set(back_base + [bk_name, 'server', bk_name, 'address', bk_server])
        self.cli_set(back_base + [bk_name, 'server', bk_name, 'port', bk_server_port])

        # commit changes
        self.cli_commit()

        config = read_file(HAPROXY_CONF)

        # Frontend
        self.assertIn(f'frontend {frontend}', config)
        self.assertIn(f'bind [::]:{front_port} v4v6', config)
        self.assertIn(f'mode {mode}', config)

        self.assertIn(f'tcp-request inspect-delay {tcp_request_delay}', config)
        self.assertIn(f"tcp-request content accept if {{ req_ssl_hello_type 1 }}", config)
        self.assertIn(f'acl {rule_thirty} req_ssl_sni -i {domain_bk}', config)
        self.assertIn(f'use_backend {bk_name} if {rule_thirty}', config)

        # Backend
        self.assertIn(f'backend {bk_name}', config)
        self.assertIn(f'balance roundrobin', config)
        self.assertIn(f'mode {mode}', config)
        self.assertIn(f'server {bk_name} {bk_server}:{bk_server_port}', config)

    def test_reverse_proxy_http_response_headers(self):
        # Setup base
        self.configure_pki()
        self.base_config()

        # Set example headers in both frontend and backend
        self.cli_set(base_path + ['service', haproxy_service_name, 'http-response-headers', 'Cache-Control', 'value', 'max-age=604800'])
        self.cli_set(base_path + ['backend', haproxy_backend_name,  'http-response-headers', 'Proxy-Backend-ID', 'value', haproxy_backend_name])
        self.cli_commit()

        # Test headers are present in generated configuration file
        config = read_file(HAPROXY_CONF)
        self.assertIn('http-response set-header Cache-Control \'max-age=604800\'', config)
        self.assertIn(f'http-response set-header Proxy-Backend-ID \'{haproxy_backend_name}\'', config)

        # Test setting alongside modes other than http is blocked by validation conditions
        self.cli_set(base_path + ['service', haproxy_service_name, 'mode', 'tcp'])
        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()

    def test_reverse_proxy_tcp_health_checks(self):
        # Setup PKI
        self.configure_pki()

        # Define variables
        frontend = 'fe_ldaps'
        mode = 'tcp'
        health_check = 'ldap'
        front_port = '636'
        bk_name = 'bk_ldap'
        bk_servers = ['192.0.2.11', '192.0.2.12']
        bk_server_port = '389'

        # Configure frontend
        self.cli_set(base_path + ['service', frontend, 'mode', mode])
        self.cli_set(base_path + ['service', frontend, 'port', front_port])
        self.cli_set(base_path + ['service', frontend, 'ssl', 'certificate', 'smoketest'])

        # Configure backend
        self.cli_set(base_path + ['backend', bk_name, 'mode', mode])
        self.cli_set(base_path + ['backend', bk_name, 'health-check', health_check])
        for index, bk_server in enumerate(bk_servers):
            self.cli_set(base_path + ['backend', bk_name, 'server', f'srv-{index}', 'address', bk_server])
            self.cli_set(base_path + ['backend', bk_name, 'server', f'srv-{index}', 'port', bk_server_port])

        # Commit & read config
        self.cli_commit()
        config = read_file(HAPROXY_CONF)

        # Validate Frontend
        self.assertIn(f'frontend {frontend}', config)
        self.assertIn(f'bind [::]:{front_port} v4v6 ssl crt /run/haproxy/smoketest.pem', config)
        self.assertIn(f'mode {mode}', config)
        self.assertIn(f'backend {bk_name}', config)

        # Validate Backend
        self.assertIn(f'backend {bk_name}', config)
        self.assertIn(f'option {health_check}-check', config)
        self.assertIn(f'mode {mode}', config)
        for index, bk_server in enumerate(bk_servers):
            self.assertIn(f'server srv-{index} {bk_server}:{bk_server_port}', config)

        # Validate SMTP option renders correctly
        self.cli_set(base_path + ['backend', bk_name, 'health-check', 'smtp'])
        self.cli_commit()
        config = read_file(HAPROXY_CONF)
        self.assertIn(f'option smtpchk', config)

    def test_reverse_proxy_tcp_health_checks_custom_port(self):
        # Define variables
        service = 'my-tcp-api'
        mode = 'tcp'
        front_port = '9000'
        backend = 'bk-01'
        balance = 'round-robin'
        servers = [
            ('srv01', '192.0.2.11', '9001', '9011'),
            ('srv02', '192.0.2.12', '9002', None),
            ('srv03', '192.0.2.13', '9003', '9013'),
        ]

        # Configure frontend
        self.cli_set(base_path + ['service', service, 'backend', backend])
        self.cli_set(base_path + ['service', service, 'mode', mode])
        self.cli_set(base_path + ['service', service, 'port', front_port])

        # Configure backend
        self.cli_set(base_path + ['backend', backend, 'balance', balance])
        self.cli_set(base_path + ['backend', backend, 'mode', mode])

        # Configure backend servers
        for name, addr, port, check_port in servers:
            base_server_path = base_path + ['backend', backend, 'server', name]
            self.cli_set(base_server_path + ['address', addr])
            self.cli_set(base_server_path + ['port', port])

            if check_port:
                self.cli_set(base_server_path + ['check', 'port', check_port])
            else:
                self.cli_set(base_server_path + ['check'])

        # Commit and read config
        self.cli_commit()
        config = read_file(HAPROXY_CONF)
        config_lines = [line.strip() for line in config.splitlines()]

        # Validate Frontend
        self.assertIn(f'frontend {service}', config)
        self.assertIn(f'bind [::]:{front_port} v4v6', config)
        self.assertIn(f'mode {mode}', config)
        self.assertIn(f'default_backend {backend}', config)

        # Validate Backend
        self.assertIn(f'backend {backend}', config)
        self.assertIn('balance roundrobin', config)
        self.assertIn(f'mode {mode}', config)

        # Validate backend servers
        for name, addr, port, check_port in servers:
            with self.subTest(name=name):
                expected_line = f'server {name} {addr}:{port}'
                if check_port:
                    expected_line += f' check port {check_port}'
                else:
                    expected_line += f' check'

                self.assertIn(expected_line, config_lines)

    def test_reverse_proxy_logging(self):
        # Setup base
        self.base_config()
        self.cli_commit()

        # Ensure default logging configuration is present
        config = read_file(HAPROXY_CONF)

        # Test global-parameters logging options
        self.cli_set(base_path + ['global-parameters', 'logging', 'facility', 'local1', 'level', 'err'])
        self.cli_set(base_path + ['global-parameters', 'logging', 'facility', 'local2', 'level', 'warning'])
        self.cli_commit()

        # Test global logging parameters are generated in configuration file
        config = read_file(HAPROXY_CONF)
        self.assertIn('log /dev/log local1 err', config)
        self.assertIn('log /dev/log local2 warning', config)

        # Test backend logging options
        backend_path = base_path + ['backend', haproxy_backend_name]
        self.cli_set(backend_path + ['logging', 'facility', 'local3', 'level', 'debug'])
        self.cli_set(backend_path + ['logging', 'facility', 'local4', 'level', 'info'])
        self.cli_commit()

        # Test backend logging parameters are generated in configuration file
        config = read_file(HAPROXY_CONF)
        self.assertIn('log /dev/log local3 debug', config)
        self.assertIn('log /dev/log local4 info', config)

        # Test service logging options
        service_path = base_path + ['service', haproxy_service_name]
        self.cli_set(service_path + ['logging', 'facility', 'local5', 'level', 'notice'])
        self.cli_set(service_path + ['logging', 'facility', 'local6', 'level', 'crit'])
        self.cli_commit()

        # Test service logging parameters are generated in configuration file
        config = read_file(HAPROXY_CONF)
        self.assertIn('log /dev/log local5 notice', config)
        self.assertIn('log /dev/log local6 crit', config)

    def test_reverse_proxy_http_compression(self):
        # Setup base
        self.configure_pki()
        self.base_config()

        # Configure compression in frontend
        http_comp_path = base_path + ['service', haproxy_service_name, 'http-compression']
        self.cli_set(http_comp_path + ['algorithm', 'gzip'])
        self.cli_set(http_comp_path + ['mime-type', 'text/html'])
        self.cli_set(http_comp_path + ['mime-type', 'text/javascript'])
        self.cli_set(http_comp_path + ['mime-type', 'text/plain'])
        self.cli_commit()

        # Test compression is present in generated configuration file
        config = read_file(HAPROXY_CONF)
        self.assertIn('filter compression', config)
        self.assertIn('compression algo gzip', config)
        self.assertIn('compression type text/html text/javascript text/plain', config)

        # Test setting compression without specifying any mime-types fails verification
        self.cli_delete(base_path + ['service', haproxy_service_name, 'http-compression', 'mime-type'])
        with self.assertRaises(ConfigSessionError) as e:
            self.cli_commit()

    def test_reverse_proxy_timeout(self):
        t_default_check = '5'
        t_default_client = '50'
        t_default_connect = '10'
        t_default_server ='50'
        t_check = '4'
        t_client = '300'
        t_connect = '12'
        t_server ='120'
        t_tunnel ='600'
        t_front_client = '600'

        self.base_config()
        self.cli_commit()
        # Check default timeout options
        config_entries = (
            f'timeout check {t_default_check}s',
            f'timeout connect {t_default_connect}s',
            f'timeout client {t_default_client}s',
            f'timeout server {t_default_server}s',
        )
        # Check default timeout options
        config = read_file(HAPROXY_CONF)
        for config_entry in config_entries:
            self.assertIn(config_entry, config)

        # "timeout tunnel" overrides the client and server timeouts of idle TCP
        # connections, it must not be set unless configured
        self.assertNotIn('timeout tunnel', config)

        # Set custom timeout options
        self.cli_set(base_path + ['timeout', 'check', t_check])
        self.cli_set(base_path + ['timeout', 'client', t_client])
        self.cli_set(base_path + ['timeout', 'connect', t_connect])
        self.cli_set(base_path + ['timeout', 'server', t_server])
        self.cli_set(base_path + ['timeout', 'tunnel', t_tunnel])
        self.cli_set(base_path + ['service', haproxy_service_name, 'timeout', 'client', t_front_client])

        self.cli_commit()

        # Check custom timeout options
        config_entries = (
            f'timeout check {t_check}s',
            f'timeout connect {t_connect}s',
            f'timeout client {t_client}s',
            f'timeout server {t_server}s',
            f'timeout tunnel {t_tunnel}s',
            f'timeout client {t_front_client}s',
        )

        # Check configured options
        config = read_file(HAPROXY_CONF)
        for config_entry in config_entries:
            self.assertIn(config_entry, config)

    def test_reverse_proxy_http_redirect(self):
        self.base_config()
        self.cli_set(base_path + ['service', haproxy_service_name, 'redirect-http-to-https'])

        self.cli_commit()

        config = parse_haproxy_config()
        frontend_name = f'frontend {haproxy_service_name}-http'
        self.assertIn(frontend_name, config.keys())
        self.assertIn('mode http', config[frontend_name])
        self.assertIn('bind [::]:80 v4v6', config[frontend_name])
        self.assertIn('acl acme_acl path_beg /.well-known/acme-challenge/', config[frontend_name])
        self.assertIn('use_backend buildin_acme_certbot if acme_acl', config[frontend_name])
        self.assertIn('redirect scheme https code 301 if !acme_acl', config[frontend_name])

        backend_name = 'backend buildin_acme_certbot'
        self.assertIn(backend_name, config.keys())
        port = get_default_port('certbot_haproxy')
        self.assertIn(f'server localhost 127.0.0.1:{port}', config[backend_name])

    def test_reverse_proxy_listen_address_no_port_conflict(self):
        # HAProxy port conflict check must consider listen-address (T7928)

        frontend = 'svc-1'
        backend = 'bk-1'
        shared_port = '993'
        addr_listen = '::1'  # HAProxy listen-address
        addr_busy = '127.0.0.1'  # IP address kept busy by nc (different from the first)

        with allocate_port(shared_port, address=addr_busy):
            # nc runs in the background - make sure it holds the port
            self.assert_port_availability(False, address=addr_busy, port=shared_port)

            backend_path = base_path + ['backend', backend]
            self.cli_set(backend_path + ['mode', 'tcp'])
            self.cli_set(backend_path + ['server', 'srv-m', 'address', '192.0.2.14'])
            self.cli_set(backend_path + ['server', 'srv-m', 'port', shared_port])

            # Configure HAProxy frontend with listen-address
            service_path = base_path + ['service', frontend]
            self.cli_set(service_path + ['mode', 'tcp'])
            self.cli_set(service_path + ['port', shared_port])
            self.cli_set(service_path + ['listen-address', addr_listen])
            self.cli_set(service_path + ['backend', backend])

            # Must commit without raising "TCP port N is used by another service"
            self.cli_commit()

            # Commit with raising "TCP port N is used by another service"
            self.cli_set(service_path + ['listen-address', addr_busy])
            with self.assertRaises(ConfigSessionError) as e:
                self.cli_commit()

        self.assertTrue(process_named_running(PROCESS_NAME))
        config = read_file(HAPROXY_CONF)

        # The busy address must NOT appear as a HAProxy bind
        self.assertNotIn(f'bind {addr_busy}:{shared_port}', config)
        self.assertIn(f'bind [{addr_listen}]:{shared_port}', config)

    def assert_port_availability(
        self, expected, address=None, port=haproxy_service_port, vrf=None
    ):
        """Assert availability of a port, the service port by default.

        A commit returns once systemd reports the unit active - the workers
        binding and releasing the listen sockets follow a moment later, so
        poll instead of sampling once."""

        result, last = self.wait_for_result(
            lambda: check_port_availability(
                address=address, port=int(port), protocol='tcp', vrf=vrf
            ),
            expected,
            pause=0.5,
            timeout=10,
        )

        self.assertTrue(
            result,
            f'port {port} on address "{address or "any"}" '
            f'is available={last}, expected available={expected}',
        )

    def test_reverse_proxy_listen_address_lifecycle(self):
        """T8977: adding then removing a listen-address must revert haproxy to wildcard."""

        # Use loopback so no real NIC is required
        addr_v4 = '127.0.0.1'
        addr_v6 = '::1'
        svc_laddr_base = base_path + ['service', haproxy_service_name, 'listen-address']

        # Pre-test before service binds
        # Check port availability without address (default to 'any'), must yield true
        self.assert_port_availability(True)

        # Start without a specific listen-address (listen on 'any')
        self.base_config()
        self.cli_commit()

        # Check port availability without address (default to 'any'), must yield false
        self.assert_port_availability(False)

        # Set a addr_v4 listen-address
        self.cli_set(svc_laddr_base + [addr_v4])
        self.cli_commit()

        # Check port availability without address (default to 'any'), must yield false
        self.assert_port_availability(False)
        # Check port availability on addr_v4, must yield false
        self.assert_port_availability(False, address=addr_v4)
        # Check port availability on addr_v6, must yield true
        self.assert_port_availability(True, address=addr_v6)

        # Set a addr_v6 listen-address
        self.cli_delete(svc_laddr_base)
        self.cli_set(svc_laddr_base + [addr_v6])
        self.cli_commit()

        # Check port availability without address (default to 'any'), must yield false
        self.assert_port_availability(False)
        # Check port availability on addr_v4, must yield true
        self.assert_port_availability(True, address=addr_v4)
        # Check port availability on addr_v6, must yield false
        self.assert_port_availability(False, address=addr_v6)

        # Remove the specific listen-address
        self.cli_delete(svc_laddr_base)
        self.cli_commit()
        # HAProxy reloads - wait until the old worker released addr_v6
        self.assertTrue(
            wait_for(
                lambda: f'[{addr_v6}]:{haproxy_service_port} '
                not in cmdl(['ss', '-Hltn', f'sport = :{haproxy_service_port}']),
                interval=0.5,
                timeout=10,
            )
        )

        # Check port availability without address (default to 'any'), must yield false
        self.assert_port_availability(False)
        # Check port availability on addr_v4, must yield false - only the
        # wildcard listener covers it, not one left on addr_v6
        self.assert_port_availability(False, address=addr_v4)
        # Check port availability on addr_v6, must yield false - the
        # wildcard listener is dual-stack, not IPv4 only
        self.assert_port_availability(False, address=addr_v6)

    def test_reverse_proxy_listen_address_not_assigned(self):
        # HAProxy fails its whole configuration when it cannot bind one
        # listen-address - refuse an address that is not present (e.g. a VRRP
        # address on the backup router without ip_nonlocal_bind)
        addr_listen = '192.0.2.15'  # not assigned to any interface
        listen_path = base_path + ['service', haproxy_service_name, 'listen-address']
        vrrp_path = ['high-availability', 'vrrp', 'group', 'haproxy-smoke']
        vrf = 'haproxy-smoke'
        vrf_other = 'haproxy-other'
        vif = '443'

        # With ip_nonlocal_bind=1 the address is allowed - switch it off
        nonlocal_bind = sysctl_read(['net', 'ipv4', 'ip_nonlocal_bind'])
        self.addCleanup(
            lambda: self.assertEqual(
                call(f'sudo sysctl -wq net.ipv4.ip_nonlocal_bind={nonlocal_bind}'), 0
            )
        )
        self.assertEqual(call('sudo sysctl -wq net.ipv4.ip_nonlocal_bind=0'), 0)

        # A wildcard address is on no interface, but needs none. It also
        # replaces HAProxy's own listener on a specific address.
        # Commit should pass
        self.base_config()
        self.cli_set(listen_path + ['127.0.0.1'])
        self.cli_commit()
        self.cli_delete(listen_path)
        self.cli_set(listen_path + ['0.0.0.0'])
        self.cli_commit()
        config = read_file(HAPROXY_CONF)
        self.assertIn(f'bind 0.0.0.0:{haproxy_service_port}', config)
        # HAProxy really listens on the wildcard, not only on 127.0.0.1
        # psutil needs root to see HAProxy's sockets - "ss" does not
        self.assertTrue(
            wait_for(
                lambda: f'0.0.0.0:{haproxy_service_port} '
                in cmdl(['ss', '-Hltn', f'sport = :{haproxy_service_port}']),
                interval=0.5,
                timeout=10,
            )
        )

        # The IPv4 wildcard does not cover IPv6 - another service on [::1]
        # blocks HAProxy there
        # Commit should fail
        with allocate_port(haproxy_service_port, address='::1'):
            self.assert_port_availability(False, address='::1')
            self.cli_set(listen_path + ['::1'])
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
        self.cli_delete(listen_path)

        # The address does not exist - commit must fail
        self.cli_set(listen_path + [addr_listen])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # Remove VRRP and the VRFs also when this test fails, later tests
        # must not inherit them. HAProxy goes too, it refers to both.
        def remove_vrrp_vrf():
            self.cli_delete(base_path)
            self.cli_delete(['high-availability'])
            self.cli_delete(['interfaces', 'ethernet', proxy_interface, 'vif', vif])
            self.cli_delete(['vrf', 'name', vrf])
            self.cli_delete(['vrf', 'name', vrf_other])
            self.cli_commit()

        self.addCleanup(remove_vrrp_vrf)

        # Make the address a VRRP virtual address - keepalived adds it later
        # (on boot, or when this router becomes master)
        # Commit should pass
        self.cli_set(vrrp_path + ['interface', proxy_interface])
        self.cli_set(vrrp_path + ['vrid', '43'])
        self.cli_set(vrrp_path + ['address', f'{addr_listen}/24'])
        self.cli_commit()

        # Stop keepalived, so the virtual address is surely not assigned,
        # like on boot or on a backup router
        # Commit should pass
        self.assertEqual(call('sudo systemctl stop keepalived'), 0)
        self.assertTrue(
            wait_for(lambda: not is_addr_assigned(addr_listen), interval=0.2, timeout=5)
        )
        self.cli_set(
            base_path + ['service', haproxy_service_name, 'description', 'vip-test']
        )
        self.cli_commit()
        # Accepted means rendered - the bind must not be dropped
        config = read_file(HAPROXY_CONF)
        self.assertIn(f'bind {addr_listen}:{haproxy_service_port}', config)

        # Another service holds the port on any address, HAProxy cannot bind
        # it once the virtual address is added
        # Commit should fail
        busy_port = '2299'
        with allocate_port(busy_port, address='0.0.0.0'):
            self.assert_port_availability(False, port=busy_port)
            self.cli_set(
                base_path + ['service', haproxy_service_name, 'port', busy_port]
            )
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()

        # Another service holds the port only on another address, it does
        # not block the virtual address
        # Commit should pass
        with allocate_port(busy_port, address='127.0.0.1'):
            self.assert_port_availability(False, address='127.0.0.1', port=busy_port)
            self.cli_commit()

        # HAProxy runs in a VRF, the virtual address is added in the default
        # VRF - HAProxy cannot bind it there
        # Commit should fail
        self.cli_set(['vrf', 'name', vrf, 'table', '4433'])
        self.cli_set(['vrf', 'name', vrf_other, 'table', '4434'])
        self.cli_commit()
        self.cli_set(base_path + ['vrf', vrf])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(base_path + ['vrf'])

        # Move HAProxy into the VRF and the virtual address to a VLAN in it,
        # and stop keepalived again after its restart
        self.cli_set(['interfaces', 'ethernet', proxy_interface, 'vif', vif, 'vrf', vrf])
        self.cli_set(vrrp_path + ['interface', f'{proxy_interface}.{vif}'])
        self.cli_set(base_path + ['vrf', vrf])
        self.cli_commit()
        self.assertEqual(call('sudo systemctl stop keepalived'), 0)
        self.assertTrue(
            wait_for(
                lambda: not is_addr_assigned(addr_listen, include_vrf=True),
                interval=0.2,
                timeout=5,
            )
        )

        # HAProxy runs in a VRF, another service holds the port on any address
        # in another VRF - it does not block the virtual address
        # Commit should pass
        with allocate_port(busy_port, address='0.0.0.0', vrf=vrf_other):
            self.assert_port_availability(False, port=busy_port, vrf=vrf_other)
            self.cli_set(
                base_path + ['service', haproxy_service_name, 'description', 'vip-vrf-other']
            )
            self.cli_commit()

        # The same service in the HAProxy VRF blocks it
        # Commit should fail
        with allocate_port(busy_port, address='0.0.0.0', vrf=vrf):
            self.assert_port_availability(False, port=busy_port, vrf=vrf)
            self.cli_set(
                base_path + ['service', haproxy_service_name, 'description', 'vip-vrf']
            )
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
        self.cli_delete(base_path + ['vrf'])
        self.cli_set(
            base_path + ['service', haproxy_service_name, 'port', haproxy_service_port]
        )
        call('sudo systemctl start keepalived')

        # tearDown() expects HAProxy running - listen on any address
        self.cli_delete(listen_path)
        self.cli_delete(['high-availability'])
        self.cli_delete(['interfaces', 'ethernet', proxy_interface, 'vif', vif])
        self.cli_commit()

    def test_reverse_proxy_listen_address_vrf(self):
        # Moving a running HAProxy into a VRF must accept a listen-address of
        # that VRF and restart HAProxy in it - a reload stays in the old VRF
        vrf = 'haproxy-smoke'
        dummy = 'dum4433'
        addr_listen = '192.0.2.1'

        # Remove the VRF also when this test fails, it would break the
        # remaining tests. HAProxy goes too, a VRF in use cannot be removed.
        def remove_vrf():
            self.cli_delete(base_path)
            self.cli_delete(['interfaces', 'dummy', dummy])
            self.cli_delete(['vrf', 'name', vrf])
            self.cli_commit()

        self.addCleanup(remove_vrf)

        # The listen-address exists only inside the VRF
        self.cli_set(['vrf', 'name', vrf, 'table', '4433'])
        self.cli_set(['interfaces', 'dummy', dummy, 'vrf', vrf])
        self.cli_set(['interfaces', 'dummy', dummy, 'address', f'{addr_listen}/32'])

        # HAProxy runs outside the VRF first
        self.base_config()
        self.cli_commit()
        self.assertTrue(process_named_running(PROCESS_NAME))

        # Move HAProxy into the VRF and listen on its address - the address
        # must be found in the VRF, and HAProxy must be restarted there
        self.cli_set(base_path + ['vrf', vrf])
        self.cli_set(
            base_path + ['service', haproxy_service_name, 'listen-address', addr_listen]
        )
        self.cli_commit()

        config = read_file(HAPROXY_CONF)
        self.assertIn(f'bind {addr_listen}:{haproxy_service_port}', config)
        # HAProxy holds the port inside the VRF
        self.assert_port_availability(False, address=addr_listen, vrf=vrf)

    def test_reverse_proxy_vrf_default(self):
        # "vrf default" is the default routing table, not a VRF device
        self.base_config()
        self.cli_set(base_path + ['vrf', 'default'])
        self.cli_commit()

        # HAProxy runs and holds the port on any address
        self.assert_port_availability(False)

    def test_reverse_proxy_listen_address_link_local(self):
        # HAProxy cannot parse "fe80::1%eth0" - it is bound with the
        # "interface" option instead. Without the interface it is refused.
        dummy = 'dum4434'

        # The dummy interface gets a link-local address automatically
        self.cli_set(['interfaces', 'dummy', dummy])
        self.cli_commit()

        # Find the link-local address of the dummy interface
        link_local = [
            addr.split('/')[0]
            for addr in Interface(dummy).get_addr_v6()
            if is_ipv6_link_local(addr)
        ]
        self.assertTrue(link_local, f'No IPv6 link-local address on {dummy}')
        listen_path = base_path + ['service', haproxy_service_name, 'listen-address']

        # Link-local address without interface - commit must fail
        self.base_config()
        self.cli_set(listen_path + [link_local[0]])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # A prefix length is refused, with and without interface
        self.cli_delete(listen_path)
        self.cli_set(listen_path + [f'{link_local[0]}/64%{dummy}'])
        with self.assertRaisesRegex(ConfigSessionError, r'without\s+a\s+prefix\s+length'):
            self.cli_commit()
        self.cli_delete(listen_path)
        self.cli_set(listen_path + [f'{link_local[0]}/64'])
        with self.assertRaisesRegex(ConfigSessionError, r'without\s+a\s+prefix\s+length'):
            self.cli_commit()

        # A shell command after "%" must be refused and never run
        inject_file = '/tmp/haproxy-smoke-inject'
        self.cli_delete(listen_path)
        self.cli_set(listen_path + [f'{link_local[0]}%lo;touch${{IFS}}{inject_file}'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.assertFalse(os.path.exists(inject_file))

        # Link-local address with interface - commit must pass
        self.cli_delete(listen_path)
        self.cli_set(listen_path + [f'{link_local[0]}%{dummy}'])
        self.cli_commit()

        # HAProxy gets the address and interface separately and holds the port
        config = read_file(HAPROXY_CONF)
        self.assertIn(
            f'bind [{link_local[0]}]:{haproxy_service_port} interface {dummy}', config
        )
        self.assert_port_availability(False, address=f'{link_local[0]}%{dummy}')

        # Clean up: remove the listen-address and the dummy interface it uses
        self.cli_delete(listen_path)
        self.cli_delete(['interfaces', 'dummy', dummy])
        self.cli_commit()

    def test_reverse_proxy_listen_address_ipv6_new(self):
        # A new IPv6 address cannot be used for about a second (duplicate
        # address detection). Adding it together with the listen-address, as
        # on boot, must still commit.
        addr_listen = '2001:db8::15'
        # The same address, not written in canonical form
        addr_listen_spelling = '2001:DB8:0::15'

        self.cli_set(
            ['interfaces', 'ethernet', proxy_interface, 'address', f'{addr_listen}/64']
        )
        self.base_config()
        self.cli_set(
            base_path
            + ['service', haproxy_service_name, 'listen-address', addr_listen_spelling]
        )
        self.cli_commit()

        # HAProxy holds the port on the new address
        self.assert_port_availability(False, address=addr_listen)


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
