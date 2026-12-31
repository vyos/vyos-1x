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

import sys

from copy import deepcopy
from vyos.config import Config
from vyos.configdep import set_dependents
from vyos.configdep import call_dependents
from vyos.defaults import systemd_services
from vyos import ConfigError
from vyos.utils.process import call

from vyos import airbag
airbag.enable()

default_config_data = {
    'name': 'UTC'
}

def get_config(config=None):
    tz = deepcopy(default_config_data)
    if config:
        conf = config
    else:
        conf = Config()
    if conf.exists('system time-zone'):
        tz['name'] = conf.return_value('system time-zone')

    # nft converts hour matches with the offset of the time-zone in use
    if conf.exists('firewall'):
        set_dependents('firewall', conf)
    if conf.exists('policy route') or conf.exists('policy route6'):
        set_dependents('policy_route', conf)

    return tz

def verify(tz):
    pass

def generate(tz):
    pass

def apply(tz):
    call('/usr/bin/timedatectl set-timezone {}'.format(tz['name']))
    systemd_service = systemd_services['syslog']
    call(f'systemctl try-restart {systemd_service}')

    call_dependents()

if __name__ == '__main__':
    try:
        c = get_config()
        verify(c)
        generate(c)
        apply(c)
    except ConfigError as e:
        print(e)
        sys.exit(1)
