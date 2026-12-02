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

from vyos.vpp import status

# Only after a crash, when OnFailure= of vpp.service starts the handler. After
# a failed apply its reason is already stored. systemd 252 sets MONITOR_* also
# when the handler is started otherwise, with the result of the last stop
result = os.environ.get('MONITOR_SERVICE_RESULT', 'success')
if result != 'success':
    exit_status = os.environ.get('MONITOR_EXIT_STATUS')
    reason = f'VPP stopped unexpectedly: {result}'
    if exit_status:
        reason += f' ({exit_status})'
    status.log.error(reason)
    status.set_failure('vpp', reason, crash=True)
