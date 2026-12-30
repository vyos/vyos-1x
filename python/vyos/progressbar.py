# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library.  If not, see <http://www.gnu.org/licenses/>.

import math
import os
import signal
import subprocess
import time

from vyos.utils.io import is_dumb_terminal
from vyos.utils.io import print_error

# Minimum interval between two redraws of the progressbar (seconds).
# Progress callbacks fire for every received chunk (HTTP/FTP/SFTP),
# i.e. tens of thousands of times per image download. Redrawing on each of
# them floods the TTY (and the SSH session behind it) with writes and burns
# CPU that is otherwise needed for packet forwarding.
REDRAW_INTERVAL = 0.1

class Progressbar:
    def __init__(self, step=None):
        self.total = 0.0
        self.step = step
        self.col = 20
        # Last rendered state, used to skip redundant redraws.
        self._last_state = None
        self._last_draw = 0.0
        # Most recent (done, total) that was throttled and not yet drawn.
        self._pending = None
        self._finished = False
        # Silently ignore all calls if terminal capabilities are lacking.
        # This will also prevent the output from littering Ansible logs,
        # as `ansible.netcommon.network_cli' coaxes the terminal into believing
        # it is interactive.
        self._dumb = is_dumb_terminal()
    def __enter__(self):
        if not self._dumb:
            # Recalculate terminal width with every window resize.
            signal.signal(signal.SIGWINCH, lambda signum, frame: self._update_cols())
            # Disable line wrapping to prevent the staircase effect.
            subprocess.run(['tput', 'rmam'], check=False)
            self._update_cols()
            # Print an empty progressbar with entry.
            self.progress(0, 1)
        return self
    def __exit__(self, exc_type, kexc_val, exc_tb):
        if not self._dumb:
            # Draw the last throttled state so the bar doesn't freeze short of
            # its real value, then terminate the line so it isn't overwritten.
            if not self._finished:
                if self._pending:
                    self._draw(*self._pending)
                print_error()
            # Revert to the default SIGWINCH handler (ie nothing).
            signal.signal(signal.SIGWINCH, signal.SIG_DFL)
            # Reenable line wrapping.
            subprocess.run(['tput', 'smam'], check=False)
    def _update_cols(self):
        # `os.get_terminal_size()' is fast enough for our purposes.
        try:
            self.col = max(os.get_terminal_size().columns - 15, 20)
        except OSError:
            self.col = 20
        # Force a redraw with the new width on the next update.
        self._last_state = None
    def increment(self):
        """
        Stateful progressbar taking the step fraction at init and no input at
        callback (for FTP)
        """
        if self.step:
            if self.total < 1.0:
                self.total += self.step
            if self.total >= 1.0:
                self.total = 1.0
                # Ignore superfluous calls caused by fuzzy FTP size calculations.
                self.step = None
            self.progress(self.total, 1.0)
    def progress(self, done, total):
        """
        Stateless progressbar taking no input at init and current progress with
        final size at callback (for SSH)
        """
        if self._dumb or not total or done > total:
            return
        if done == total:
            self._draw(done, total)
            # Print a newline to make sure the full progressbar doesn't get overwritten by the next line.
            print_error()
            self._finished = True
            return
        length = math.ceil(self.col * done / total)
        percentage = math.ceil(100 * done / total)
        # Nothing visible changed - don't touch the terminal at all.
        if (self.col, length, percentage) == self._last_state:
            self._pending = None
            return
        # Throttle intermediate redraws (the first one always goes through).
        if (
            self._last_state is not None
            and time.monotonic() - self._last_draw < REDRAW_INTERVAL
        ):
            self._pending = (done, total)
            return
        self._draw(done, total)

    def _draw(self, done, total):
        length = math.ceil(self.col * done / total)
        percentage = math.ceil(100 * done / total)
        self._last_state = (self.col, length, percentage)
        self._last_draw = time.monotonic()
        self._pending = None
        # Carriage return at the end will make sure the line will get overwritten.
        print_error(
            f'[{length * "#"}{(self.col - length) * "_"}] {str(percentage).rjust(3)}%',
            end='\r',
        )
