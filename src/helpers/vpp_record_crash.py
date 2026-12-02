#!/usr/bin/env python3
#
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

# Record why VPP stopped before the failure handler adds its configuration
# back. Called by vpp-failure-handler.service.

import os

from vyos.utils.process import cmdl
from vyos.vpp import status


def vpp_was_running() -> bool:
    """Check if vpp.service became active after its last start

    OnFailure= also fires when VPP fails to start, e.g. in a commit, which
    records its own reason. Such a start never sets the active timestamp.
    """
    try:
        out = cmdl(
            [
                'systemctl',
                'show',
                '--property=ActiveEnterTimestampMonotonic',
                '--property=InactiveExitTimestampMonotonic',
                'vpp.service',
            ]
        )
        values = dict(line.split('=', 1) for line in out.splitlines())
        return int(values['ActiveEnterTimestampMonotonic']) > int(
            values['InactiveExitTimestampMonotonic']
        )
    except (OSError, KeyError, ValueError):
        # Better a crash reported once too often than not at all
        return True


# Only after a crash, when OnFailure= of vpp.service starts the handler. After
# a failed apply its reason is already stored. systemd 252 sets MONITOR_* also
# when the handler is started otherwise, with the result of the last stop
result = os.environ.get('MONITOR_SERVICE_RESULT', 'success')
if result != 'success' and vpp_was_running():
    exit_status = os.environ.get('MONITOR_EXIT_STATUS')
    reason = f'VPP stopped unexpectedly: {result}'
    if exit_status:
        reason += f' ({exit_status})'
    status.log.error(reason)
    status.set_failure('vpp', reason, crash=True)
