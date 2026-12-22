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
import unittest
import jinja2
import secrets
import string
import paramiko
import shutil

from base_vyostest_shim import VyOSUnitTestSHIM

from gzip import GzipFile
from subprocess import Popen
from subprocess import PIPE

from vyos.configsession import ConfigSessionError
from vyos.configquery import ConfigTreeQuery
from vyos.utils.auth import DEFAULT_PASSWORD
from vyos.utils.auth import get_current_user
from vyos.utils.auth import get_local_passwd_entries
from vyos.utils.cpu import cpu_arch
from vyos.utils.process import cmdl
from vyos.utils.file import read_file
from vyos.utils.file import write_file
from vyos.template import inc_ip
from vyos.template import is_ipv6
from vyos.xml_ref import default_value

base_path = ['system', 'login']
users = ['vyos1', 'vyos-roxx123', 'VyOS-123_super.Nice']
weak_passwd_user = ['test_user', 'passWord1']

ssh_test_command = '/opt/vyatta/bin/vyatta-op-cmd-wrapper show version'

ssh_pubkey = """
AAAAB3NzaC1yc2EAAAADAQABAAABgQD0NuhUOEtMIKnUVFIHoFatqX/c4mjerXyF
TlXYfVt6Ls2NZZsUSwHbnhK4BKDrPvVZMW/LycjQPzWW6TGtk6UbZP1WqdviQ9hP
jsEeKJSTKciMSvQpjBWyEQQPXSKYQC7ryQQilZDqnJgzqwzejKEe+nhhOdBvjuZc
uukxjT69E0UmWAwLxzvfiurwiQaC7tG+PwqvtfHOPL3i6yRO2C5ORpFarx8PeGDS
IfIXJCr3LoUbLHeuE7T2KaOKQcX0UsWJ4CoCapRLpTVYPDB32BYfgq7cW1Sal1re
EGH2PzuXBklinTBgCHA87lHjpwDIAqdmvMj7SXIW9LxazLtP+e37sexE7xEs0cpN
l68txdDbY2P2Kbz5mqGFfCvBYKv9V2clM5vyWNy/Xp5TsCis89nn83KJmgFS7sMx
pHJz8umqkxy3hfw0K7BRFtjWd63sbOP8Q/SDV7LPaIfIxenA9zv2rY7y+AIqTmSr
TTSb0X1zPGxPIRFy5GoGtO9Mm5h4OZk=
"""

tac_image = 'docker.io/vyos/tacacs_plus:alpine-slim'
tac_image_path = '/usr/share/vyos/tacplus-alpine.tar'
TAC_PLUS_TMPL_SRC = """
id = spawnd {
    debug redirect = /dev/stdout
    listen = { port = 49 }
    spawn = {
        instances min = 1
        instances max = 10
    }
    background = no
}

id = tac_plus {
    debug = ALL
    log = stdout {
        destination = /dev/stdout
    }
    authorization log group = yes
    authentication log = stdout
    authorization log = stdout
    accounting log = stdout

    host = smoketest {
        address = {{ source_address }}/32
        enable = clear enable
        key = {{ tacacs_secret }}
    }

    group = admin {
        default service = permit
        enable = permit
        service = shell {
            default command = permit
            default attribute = permit
            set priv-lvl = 15
        }
    }

    user = {{ username }} {
        password = clear {{ password }}
        member = admin
    }
}

"""

radius_image = 'docker.io/vyos/radius_server:latest'
radius_image_path = '/usr/share/vyos/radius-latest.tar'
RADIUS_CLIENTS_TMPL_SRC = """
client SMOKETEST {
    secret = {{ radius_key }}
    nastype = other
    ipaddr = {{ source_address }}
}

"""
RADIUS_USERS_TMPL_SRC = """
# User configuration
{{ username }}  Cleartext-Password := "{{ password }}"
    Service-Type = NAS-Prompt-User,
    Cisco-AVPair = "shell:priv-lvl=15"

"""

class TestSystemLogin(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestSystemLogin, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration which will break this test
        cls.cli_delete(cls, base_path + ['radius'])
        cls.cli_delete(cls, base_path + ['tacacs'])

        # Load images for smoketest provided in vyos-1x-smoketest
        if not os.path.exists(tac_image_path):
            cls.fail(cls, f'{tac_image} image not available')
        cmdl(['podman', 'load', '-i', tac_image_path], sudo=True)

        if not os.path.exists(radius_image_path):
            cls.fail(cls, f'{radius_image} image not available')
        cmdl(['podman', 'load', '-i', radius_image_path], sudo=True)

        cls.ssh_test_command_result = cls.op_mode(cls, ['show', 'version'])

        # Dynamically start SSH service if it's not running
        config = ConfigTreeQuery()
        cls.is_sshd_pre_test = config.exists(['service', 'sshd'])
        if not cls.is_sshd_pre_test:
            # Start SSH service
            cls.cli_set(cls, ['service', 'ssh'])

    @classmethod
    def tearDownClass(cls):
        # Stop SSH service - if it was not running before starting the test
        if not cls.is_sshd_pre_test:
            cls.cli_set(cls, ['service', 'ssh'])
            cls.cli_commit(cls)

        super(TestSystemLogin, cls).tearDownClass()

        # Cleanup container images
        cmdl(['podman', 'image', 'rm', '-f', tac_image], sudo=True)
        cmdl(['podman', 'image', 'rm', '-f', radius_image], sudo=True)

    def tearDown(self):
        # Delete individual users from configuration
        for user in users:
            self.cli_delete(base_path + ['user', user])

        self.cli_delete(base_path + ['radius'])
        self.cli_delete(base_path + ['tacacs'])

        self.cli_commit()

        # After deletion, a user is not allowed to remain in /etc/passwd
        usernames = [x.pw_name for x in get_local_passwd_entries()]
        for user in users:
            self.assertNotIn(user, usernames)
        # always forward to base class
        super().tearDown()

    def test_add_linux_system_user(self):
        # We are not allowed to re-use a username already taken by the Linux
        # base system
        system_user = 'backup'
        self.cli_set(base_path + ['user', system_user, 'authentication', 'plaintext-password', system_user])

        # check validate() - cannot add username which exists on the Debian
        # base system (UID < 1000)
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_path + ['user', system_user])

    def test_system_login_user(self):
        for user in users:
            name = f'VyOS Roxx {user}'
            passwd = f'{user}-pSWd-t3st'
            home_dir = f'/tmp/smoketest/{user}'

            self.cli_set(base_path + ['user', user, 'authentication', 'plaintext-password', passwd])
            self.cli_set(base_path + ['user', user, 'full-name', name])
            self.cli_set(base_path + ['user', user, 'home-directory', home_dir])

        self.cli_commit()

        for user in users:
            passwd = f'{user}-pSWd-t3st'
            tmp = ['su','-', user]
            proc = Popen(tmp, stdin=PIPE, stdout=PIPE, stderr=PIPE)
            tmp = f'{passwd}\nuname -a'
            proc.stdin.write(tmp.encode())
            proc.stdin.flush()
            (stdout, stderr) = proc.communicate()

            # stdout is something like this:
            # b'Linux vyos 6.6.66-vyos 6.6.66-vyos #1 SMP Mon Dec 30 19:05:15 UTC 2024 x86_64 GNU/Linux\n'
            self.assertTrue(len(stdout) > 40)

        locked_user = users[0]
        # disable the first user in list
        self.cli_set(base_path + ['user', locked_user, 'disable'])
        self.cli_commit()
        # check if account is locked
        tmp = cmdl(['passwd', '-S', locked_user], sudo=True)
        self.assertIn(f'{locked_user} L ', tmp)

        # unlock account
        self.cli_delete(base_path + ['user', locked_user, 'disable'])
        self.cli_commit()
        # check if account is unlocked
        tmp = cmdl(['passwd', '-S', locked_user], sudo=True)
        self.assertIn(f'{locked_user} P ', tmp)

    def test_system_login_show_users(self):
        show_users = '/usr/libexec/vyos/op_mode/show_users.py'
        test_user = users[0]
        # Debian system account with a '*' password
        system_user = 'daemon'

        self.cli_set(base_path + ['user', test_user, 'authentication',
                                  'plaintext-password', f'{test_user}-pSWd-t3st'])
        self.cli_commit()
        # Accounts without a lastlog record are not listed
        cmdl(['lastlog', '--set', '--user', test_user], sudo=True)

        if os.geteuid() != 0:
            # /etc/shadow is only readable by root - must refuse to run
            cmdl([show_users, 'all'], expect=[1])

        def users_shown(filter_type=None) -> dict:
            args = [show_users] + ([filter_type] if filter_type else [])
            out = cmdl(args, sudo=True)
            # Username, Type, Locked are the first three columns
            return {line.split()[0]: line.split()[1:3] for line in out.splitlines()[2:]}

        tmp = users_shown('all')
        self.assertEqual(tmp[test_user], ['vyos', 'False'])
        self.assertEqual(tmp[system_user], ['other', 'True'])

        tmp = users_shown()
        self.assertIn(test_user, tmp)
        self.assertNotIn(system_user, tmp)

        tmp = users_shown('locked')
        self.assertNotIn(test_user, tmp)
        self.assertIn(system_user, tmp)

        tmp = users_shown('vyos')
        self.assertIn(test_user, tmp)
        self.assertNotIn(system_user, tmp)

        tmp = users_shown('other')
        self.assertNotIn(test_user, tmp)
        self.assertIn(system_user, tmp)

        # A disabled CLI user must be reported as locked
        self.cli_set(base_path + ['user', test_user, 'disable'])
        self.cli_commit()

        tmp = users_shown('all')
        self.assertEqual(tmp[test_user], ['vyos', 'True'])
        self.assertNotIn(test_user, users_shown())
        self.assertIn(test_user, users_shown('locked'))

        # tearDown() removes the user, do not leave its record for a reused UID
        cmdl(['lastlog', '--clear', '--user', test_user], sudo=True)

    def test_system_login_weak_password_warning(self):
        username = weak_passwd_user[0]
        self.cli_set(base_path + [
            'user', username, 'authentication',
            'plaintext-password', weak_passwd_user[1]
        ])

        out = self.cli_commit().strip()
        self.assertIn(f'WARNING: User "{username}" - The password complexity is too low', out)

        self.cli_set(base_path + [
            'user', username, 'authentication',
            'plaintext-password', DEFAULT_PASSWORD])

        out = self.cli_commit().strip()
        self.assertIn(f'WARNING: Default password used for user "{username}"', out)

        self.cli_delete(base_path + ['user', weak_passwd_user[0]])

    def test_system_login_change_password(self):
        # T9744: a user logged in via SSH changes their own password from
        # their own config session. With overlayfs config sessions the commit
        # failed with a PermissionError while removing the plaintext node.
        username = users[0]
        auth_path = base_path + ['user', username, 'authentication']
        password = f'{username}-pSWd-t3st'

        self.cli_set(auth_path + ['plaintext-password', password])
        self.cli_commit()
        old_hash = ConfigTreeQuery().value(auth_path + ['encrypted-password'])

        new_password = f'{username}-n3w-pSWd-t3st'
        script = f'/tmp/smoketest-change-password-{os.getpid()}'
        write_file(script, '#!/bin/vbash\n'
                   'source /opt/vyatta/etc/functions/script-template\n'
                   'configure\n'
                   f'set {" ".join(auth_path)} plaintext-password {new_password}\n'
                   'commit\n'
                   'exit\n', mode=0o644)
        try:
            out, err = self.ssh_send_cmd(f'/bin/vbash {script}', username, password)
        finally:
            os.remove(script)

        self.assertNotIn('Commit failed', out + err)
        self.assertNotIn('Traceback', out + err)

        # The plaintext password must not be committed, its hash must be
        config = ConfigTreeQuery()
        self.assertFalse(config.exists(auth_path + ['plaintext-password']))
        new_hash = config.value(auth_path + ['encrypted-password'])
        self.assertNotEqual(new_hash, old_hash)
        shadow = cmdl(['getent', 'shadow', username], sudo=True)
        self.assertEqual(shadow.split(':')[1], new_hash)

        # Only the new password lets the user log in
        out, err = self.ssh_send_cmd(ssh_test_command, username, new_password)
        self.assertFalse(err)
        self.assertEqual(out, self.ssh_test_command_result)
        with self.assertRaises(paramiko.AuthenticationException):
            self.ssh_send_cmd(ssh_test_command, username, password)

    def test_system_login_otp(self):
        otp_user = 'otp-test_user'
        otp_password = 'SuperTestPassword'
        otp_key = '76A3ZS6HFHBTOK2H4NDHTIVFPQ'

        self.cli_set(base_path + ['user', otp_user, 'authentication', 'plaintext-password', otp_password])
        self.cli_set(base_path + ['user', otp_user, 'authentication', 'otp', 'key', otp_key])

        self.cli_commit()

        # Check if OTP key was written properly
        tmp = cmdl(['head', '-1', f'/home/{otp_user}/.google_authenticator'], sudo=True)
        self.assertIn(otp_key, tmp)

        self.cli_delete(base_path + ['user', otp_user])

    def test_system_user_ssh_key(self):
        ssh_user = 'ssh-test_user'
        public_keys = 'vyos_test@domain-foo.com'
        type = 'ssh-rsa'

        self.cli_set(base_path + ['user', ssh_user, 'authentication', 'public-keys', public_keys, 'key', ssh_pubkey.replace('\n','')])

        # check validate() - missing type for public-key
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(base_path + ['user', ssh_user, 'authentication', 'public-keys', public_keys, 'type', type])

        self.cli_commit()

        # Check that SSH key was written properly
        tmp = cmdl(['cat', f'/home/{ssh_user}/.ssh/authorized_keys'], sudo=True)
        key = f'{type} ' + ssh_pubkey.replace('\n','')
        self.assertIn(key, tmp)

        self.cli_delete(base_path + ['user', ssh_user])

    def _verify_kernel_options(self, options: list):
        kernel_config = GzipFile('/proc/config.gz').read().decode('UTF-8')
        for option in options:
            self.assertIn(f'{option}=y', kernel_config)

    def test_radius_kernel_features(self):
        # T2886: RADIUS requires some Kernel options to be present
        # Check for statically compiled options common to all architectures
        self._verify_kernel_options(['CONFIG_AUDIT', 'CONFIG_AUDITSYSCALL'])

    # The Kernel provides the audit subsystem either as an architecture
    # specific (CONFIG_AUDIT_ARCH) or as a generic implementation
    # (CONFIG_AUDIT_GENERIC) - "config AUDIT_GENERIC" in lib/Kconfig depends
    # on "!AUDIT_ARCH", thus we must test for the proper one per architecture.
    @cpu_arch('amd64')
    def test_radius_kernel_features_amd64(self):
        # T2886: x86 implements its own audit code
        self._verify_kernel_options(['CONFIG_AUDIT_ARCH'])

    @cpu_arch('arm64')
    def test_radius_kernel_features_arm64(self):
        # T2886: arm64 has no CONFIG_AUDIT_ARCH and uses the generic
        # implementation instead
        self._verify_kernel_options(['CONFIG_AUDIT_GENERIC',
                                     'CONFIG_AUDIT_ARCH_COMPAT_GENERIC'])

    def test_system_login_radius_ipv4(self):
        radius_servers = ['100.64.0.4', '100.64.0.5']
        radius_source = '100.64.0.1'
        self._system_login_radius_test_helper(radius_servers, radius_source)

    def test_system_login_radius_ipv6(self):
        radius_servers = ['2001:db8::4', '2001:db8::5']
        radius_source = '2001:db8::1'
        self._system_login_radius_test_helper(radius_servers, radius_source)

    def _system_login_radius_test_helper(self, radius_servers: list, radius_source: str):
        # Verify generated RADIUS configuration files
        radius_key = ''.join(secrets.choice(string.ascii_letters + string.digits) for i in range(10))

        default_port = default_value(base_path + ['radius', 'server', radius_servers[0], 'port'])
        default_timeout = default_value(base_path + ['radius', 'server', radius_servers[0], 'timeout'])

        dummy_if = 'dum12760'

        # Load container image for FreeRADIUS server
        radius_config = '/tmp/smoketest-radius-server'
        radius_container_path = ['container', 'name', 'radius-1']

        # Generate random string with 10 digits
        username = 'radius-admin'
        password = ''.join(secrets.choice(string.ascii_letters + string.digits) for i in range(10))
        radius_source_mask = '32'
        if is_ipv6(radius_source):
            radius_source_mask = '128'
        radius_test_user = {
            'username' : username,
            'password' : password,
            'radius_key' : radius_key,
            'source_address' : f'{radius_source}/{radius_source_mask}'
        }

        tmpl = jinja2.Template(RADIUS_CLIENTS_TMPL_SRC)
        write_file(f'{radius_config}/clients.cfg', tmpl.render(radius_test_user))

        tmpl = jinja2.Template(RADIUS_USERS_TMPL_SRC)
        write_file(f'{radius_config}/users', tmpl.render(radius_test_user))

        # Start tac_plus container
        self.cli_set(radius_container_path + ['allow-host-networks'])
        self.cli_set(radius_container_path + ['image', radius_image])
        self.cli_set(radius_container_path + ['volume', 'clients', 'destination', '/etc/raddb/clients.conf'])
        self.cli_set(radius_container_path + ['volume', 'clients', 'mode', 'ro'])
        self.cli_set(radius_container_path + ['volume', 'clients', 'source', f'{radius_config}/clients.cfg'])
        self.cli_set(radius_container_path + ['volume', 'users', 'destination', '/etc/raddb/users'])
        self.cli_set(radius_container_path + ['volume', 'users', 'mode', 'ro'])
        self.cli_set(radius_container_path + ['volume', 'users', 'source', f'{radius_config}/users'])

        # Start container
        self.cli_commit()

        # Deinfine RADIUS servers
        for radius_server in radius_servers:
            # Use this system as "remote" RADIUS server
            dummy_address_mask = '32'
            if is_ipv6(radius_server):
                dummy_address_mask = '128'
            self.cli_set(['interfaces', 'dummy', dummy_if, 'address', f'{radius_server}/{dummy_address_mask}'])
            self.cli_set(base_path + ['radius', 'server', radius_server, 'key', radius_key])

        # Define RADIUS traffic source address
        self.cli_set(['interfaces', 'dummy', dummy_if, 'address', f'{radius_source}/{radius_source_mask}'])
        self.cli_set(base_path + ['radius', 'source-address', radius_source])
        self.cli_set(base_path + ['radius', 'source-address', inc_ip(radius_source, 1)])

        # check validate() - Only one IPv4 source-address supported
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(base_path + ['radius', 'source-address', inc_ip(radius_source, 1)])

        self.cli_commit()

        # this file must be read with higher permissions
        pam_radius_auth_conf = cmdl(['cat', '/etc/pam_radius_auth.conf'], sudo=True)

        for radius_server in radius_servers:
            if is_ipv6(radius_server):
                # it is essential to escape the [] brackets when searching with a regex
                radius_server = rf'\[{radius_server}\]'
            tmp = re.findall(rf'\n?{radius_server}:{default_port}\s+{radius_key}\s+{default_timeout}\s+{radius_source}', pam_radius_auth_conf)
            self.assertTrue(tmp)

        # required, static options
        self.assertIn('priv-lvl 15', pam_radius_auth_conf)
        self.assertIn('mapped_priv_user radius_priv_user', pam_radius_auth_conf)

        # PAM
        pam_common_account = read_file('/etc/pam.d/common-account')
        self.assertIn('pam_radius_auth.so', pam_common_account)

        pam_common_auth = read_file('/etc/pam.d/common-auth')
        self.assertIn('pam_radius_auth.so', pam_common_auth)

        pam_common_session = read_file('/etc/pam.d/common-session')
        self.assertIn('pam_radius_auth.so', pam_common_session)

        pam_common_session_noninteractive = read_file('/etc/pam.d/common-session-noninteractive')
        self.assertIn('pam_radius_auth.so', pam_common_session_noninteractive)

        # NSS
        nsswitch_conf = read_file('/etc/nsswitch.conf')
        tmp = re.findall(r'passwd:\s+mapuid\s+files\s+mapname', nsswitch_conf)
        self.assertTrue(tmp)

        tmp = re.findall(r'group:\s+mapname\s+files', nsswitch_conf)
        self.assertTrue(tmp)

        # Login with proper credentials
        out, err = self.ssh_send_cmd(ssh_test_command, username, password)
        # verify login
        self.assertFalse(err)
        self.assertEqual(out, self.ssh_test_command_result)

        # Login with invalid credentials
        with self.assertRaises(paramiko.ssh_exception.AuthenticationException):
            _, _ = self.ssh_send_cmd(ssh_test_command, username, f'{password}1')

        # Remove RADIUS configuration
        self.cli_delete(base_path + ['radius'])
        # Remove RADIUS container
        self.cli_delete(radius_container_path)
        # Remove dummy interface
        self.cli_delete(['interfaces', 'dummy', dummy_if])
        self.cli_commit()

        # Remove rendered tac_plus daemon configuration
        shutil.rmtree(radius_config)

    def test_system_login_max_login_session(self):
        max_logins = '2'
        timeout = '600'

        self.cli_set(base_path + ['max-login-session', max_logins])

        # 'max-login-session' must be only with 'timeout' option
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(base_path + ['timeout', timeout])

        self.cli_commit()

        security_limits = read_file('/etc/security/limits.d/10-vyos.conf')
        self.assertIn(f'* - maxsyslogins {max_logins}', security_limits)

        self.cli_delete(base_path + ['timeout'])
        self.cli_delete(base_path + ['max-login-session'])

    def test_system_login_tacacs(self):
        tacacs_secret = ''.join(secrets.choice(string.ascii_letters + string.digits) for i in range(10))
        tacacs_servers = ['100.64.0.11', '100.64.0.12']
        source_address = '100.64.0.1'
        dummy_if = 'dum12759'

        # Load container image for lac_plus daemon
        tac_plus_config = '/tmp/smoketest-tacacs-server'
        tac_container_path = ['container', 'name', 'tacacs-1']

        # Generate random string with 10 digits
        username = 'tactest'
        password = ''.join(secrets.choice(string.ascii_letters + string.digits) for i in range(10))
        tac_test_user = {
            'username' : username,
            'password' : password,
            'tacacs_secret' : tacacs_secret,
            'source_address' : source_address,
        }

        tmpl = jinja2.Template(TAC_PLUS_TMPL_SRC)
        write_file(f'{tac_plus_config}/tac_plus.cfg', tmpl.render(tac_test_user))

        # Start tac_plus container
        self.cli_set(tac_container_path + ['allow-host-networks'])
        self.cli_set(tac_container_path + ['image', tac_image])
        self.cli_set(tac_container_path + ['volume', 'config', 'destination', '/etc/tac_plus'])
        self.cli_set(tac_container_path + ['volume', 'config', 'mode', 'ro'])
        self.cli_set(tac_container_path + ['volume', 'config', 'source', tac_plus_config])

        # Start container
        self.cli_commit()

        # Define TACACS traffic source address
        self.cli_set(['interfaces', 'dummy', dummy_if, 'address', f'{source_address}/32'])
        self.cli_set(base_path + ['tacacs', 'source-address', source_address])

        # Define TACACS servers
        for server in tacacs_servers:
            # Use this system as "remote" TACACS server
            self.cli_set(['interfaces', 'dummy', dummy_if, 'address', f'{server}/32'])
            self.cli_set(base_path + ['tacacs', 'server', server, 'key', tacacs_secret])

        self.cli_commit()

        # NSS
        nsswitch_conf = read_file('/etc/nsswitch.conf')
        tmp = re.findall(r'passwd:\s+tacplus\s+files', nsswitch_conf)
        self.assertTrue(tmp)

        tmp = re.findall(r'group:\s+tacplus\s+files', nsswitch_conf)
        self.assertTrue(tmp)

        # PAM TACACS configuration
        pam_tacacs_conf = read_file('/etc/tacplus_servers')
        # NSS TACACS configuration
        nss_tacacs_conf = read_file('/etc/tacplus_nss.conf')
        # Users have individual home directories
        self.assertIn('user_homedir=1', pam_tacacs_conf)

        # specify services
        self.assertIn('service=shell', pam_tacacs_conf)
        self.assertIn('protocol=ssh', pam_tacacs_conf)

        # Verify configured TACACS source address
        self.assertIn(f'source_ip={source_address}', pam_tacacs_conf)
        self.assertIn(f'source_ip={source_address}', nss_tacacs_conf)

        # Verify configured TACACS servers
        for server in tacacs_servers:
            self.assertIn(f'secret={tacacs_secret}', pam_tacacs_conf)
            self.assertIn(f'server={server}', pam_tacacs_conf)

            self.assertIn(f'secret={tacacs_secret}', nss_tacacs_conf)
            self.assertIn(f'server={server}', nss_tacacs_conf)

        # Login with proper credentials
        out, err = self.ssh_send_cmd(ssh_test_command, username, password)
        # verify login
        self.assertFalse(err)
        self.assertEqual(out, self.ssh_test_command_result)

        # Login with invalid credentials
        with self.assertRaises(paramiko.ssh_exception.AuthenticationException):
            _, _ = self.ssh_send_cmd(ssh_test_command, username, f'{password}1')

        # Remove TACACS configuration
        self.cli_delete(base_path + ['tacacs'])
        # Remove tac_plus container
        self.cli_delete(tac_container_path)
        # Remove dummy interface
        self.cli_delete(['interfaces', 'dummy', dummy_if])
        self.cli_commit()

        # Remove rendered tac_plus daemon configuration
        shutil.rmtree(tac_plus_config)

    def test_system_login_tacacs_disabled_server(self):
        # A disabled TACACS server must not be rendered into the PAM and NSS
        # configuration files
        tacacs_secret = 'VyOSsecretVyOS'
        server_enabled = '100.64.0.21'
        server_disabled = '100.64.0.22'

        for server in [server_enabled, server_disabled]:
            self.cli_set(base_path + ['tacacs', 'server', server, 'key', tacacs_secret])
        self.cli_set(base_path + ['tacacs', 'server', server_disabled, 'disable'])

        self.cli_commit()

        for config_file in ['/etc/tacplus_servers', '/etc/tacplus_nss.conf']:
            config = read_file(config_file)
            self.assertIn(f'server={server_enabled}:', config)
            self.assertNotIn(f'server={server_disabled}:', config)

        self.cli_delete(base_path + ['tacacs'])
        self.cli_commit()

    def test_system_login_tacacs_no_server(self):
        # TACACS configured without any server must raise ConfigError and
        # not crash verify() with an AttributeError
        self.cli_set(base_path + ['tacacs', 'vrf', 'x'])
        with self.assertRaisesRegex(ConfigSessionError, 'No TACACS server defined'):
            self.cli_commit()

    def test_delete_current_user(self):
        current_user = get_current_user()

        # We are not allowed to delete the current user
        self.cli_delete(base_path + ['user', current_user])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

    def test_pam_nologin(self):
        # Testcase for T7443, test if we can login with a non-privileged user
        # when there are only 5 minutes left until the system reboots
        username = users[0]
        password = f'{username}-pSWd-t3st'

        self.cli_set(base_path + ['user', username, 'authentication', 'plaintext-password', password])
        self.cli_commit()

        # Login with proper credentials
        out, err = self.ssh_send_cmd(ssh_test_command, username, password)
        # verify login
        self.assertFalse(err)
        self.assertEqual(out, self.ssh_test_command_result)

        # Request system reboot in 5 minutes - this will activate pam_nologin.so
        # and prevent any login - but we have this disabled, so we must be able
        # to login to the router
        self.op_mode(['reboot', 'in', '4'])

        # verify login
        # Login with proper credentials - after reboot is pending
        out, err = self.ssh_send_cmd(ssh_test_command, username, password)
        self.assertFalse(err)
        self.assertEqual(out, self.ssh_test_command_result)

        # Cancel pending reboot - we do want to proceed with the remaining tests
        self.op_mode(['reboot', 'cancel'])

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
