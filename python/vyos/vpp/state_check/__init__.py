#
# Copyright (C) VyOS Inc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

"""Compare the desired state (configuration) with the real state.

Each kind of object has its own Checker. A checker only reads; it never
changes anything. Adding a new kind of check means adding one module with a
Checker and listing it in _checkers() - the runner and 'show vpp status'
stay as they are.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Mismatch:
    """One difference between the configuration and the real state

    Examples:
        Mismatch(kind='interface', name='eth1.100', expected='up',
                 actual='down', reason='VPP admin state differs from configuration')
        Mismatch(kind='interface', name='vppbond0', expected='present',
                 actual='missing', reason='LCP pair not found')
    """

    kind: str  # e.g. 'interface'
    name: str  # what differs, e.g. interface 'eth1.100' or checker 'interfaces'
    expected: str
    actual: str
    reason: str

    def __str__(self) -> str:
        # The commit error shows it, e.g. 'eth1.100: VPP admin state differs
        # from configuration (expected: up, actual: down)'
        return (
            f'{self.name}: {self.reason} '
            f'(expected: {self.expected}, actual: {self.actual})'
        )


class Checker:
    """Base class: compare one kind of object with the configuration"""

    name = 'base'

    def check(self, config, vpp) -> list[Mismatch]:
        """Compare the configuration with the real state

        Args:
            config (Config): Config instance
            vpp (VPPControl): connected VPP API

        Returns:
            list[Mismatch]: mismatches found
        """
        raise NotImplementedError


def _checkers() -> tuple[type[Checker], ...]:
    """List the checkers run_checks() runs, in this order

    Returns:
        tuple[type[Checker], ...]: checker classes
    """
    # Not at the top of the file: the checker modules import Checker from
    # here, so a top-level import would be circular
    # pylint: disable=import-outside-toplevel
    from vyos.vpp.state_check.interfaces import InterfaceChecker
    from vyos.vpp.state_check.dpdk import DpdkChecker
    from vyos.vpp.state_check.hyperv import HypervVfChecker

    return (InterfaceChecker, DpdkChecker, HypervVfChecker)


def run_checks(config, vpp, checker=None) -> list[Mismatch]:
    """Run checkers and collect their mismatches

    A checker that raises is reported as a mismatch of its own, so one broken
    checker never hides the results of the others.

    Runs the whole configuration, for 'show vpp status'. Configuration
    scripts call a checker's compare() instead, for only what they applied.

    Args:
        config (Config): Config instance
        vpp (VPPControl): connected VPP API
        checker (type[Checker], optional): Checker class to run, e.g.
            InterfaceChecker. Defaults to None: all of _checkers()

    Returns:
        list[Mismatch]: mismatches found
    """
    result: list[Mismatch] = []
    checkers = [checker] if checker else _checkers()
    for cls in checkers:
        try:
            result.extend(cls().check(config, vpp))
        except Exception as e:  # pylint: disable=broad-exception-caught
            result.append(
                Mismatch('checker', cls.name, 'ok', 'error', f'check failed: {e}')
            )
    return result
