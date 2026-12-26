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
# along with this program. If not, see <http://www.gnu.org/licenses/>.

import unittest
from pathlib import Path
from unittest.mock import patch

from helper import prepare_module

ROOT = Path(__file__).resolve().parents[2]
op = prepare_module(str(ROOT / 'src/op_mode/dns_filtering.py'), 'dns_filtering_op')

CONFIG = op.dns_filtering.normalize_filtering({
    'list': {'example-feed': {'url': 'https://example.org/rpz'}},
    'block_domain': ['example.com'],
})


def control(get_all, policy_hits):
    def output(argv, timeout=30, max_output=1024 * 1024):
        if argv[-1] == 'get-all':
            return get_all
        if argv[-2:] == ['get', 'policy-hits']:
            if isinstance(policy_hits, Exception):
                raise policy_hits
            return policy_hits
        raise AssertionError(f'unexpected control command {argv}')
    return output


class DNSFilteringOpModeTests(unittest.TestCase):
    def statistics(self, policy_hits, raw):
        with (patch.object(op.dns_filtering, '_read_snapshot', return_value=(CONFIG, 'f' * 32)),
              patch.object(op.dns_filtering, '_process_epoch', return_value='epoch'),
              patch.object(op.dns_filtering, 'socket_output',
                           side_effect=control(b'questions\t14\npolicy-result-nxdomain\t8\n'
                                               b'policy-result-noaction\t2\n', policy_hits))):
            return op.show_statistics(raw=raw)

    def test_statistics_report_the_native_policy_match_total(self):
        # get-all omits the labelled policy-hits counter; only "get policy-hits" has it.
        output = self.statistics(b'10\n', raw=True)
        self.assertEqual((output['queries'], output['block_policy_evaluations'],
                          output['policy_matches']), (14, 8, 10))
        self.assertNotIn('per_list_policy_hits', output)
        text = self.statistics(b'10\n', raw=False)
        self.assertRegex(text, r'Policy matches \(block and allow\)\s+10')
        self.assertNotIn('unavailable', text)

    def test_statistics_mark_a_missing_policy_match_counter_unavailable(self):
        for reply in (b'UNKNOWN\n', op.dns_filtering.FilteringError('rec_control failed')):
            with self.subTest(reply=reply):
                self.assertIsNone(self.statistics(reply, raw=True)['policy_matches'])
                self.assertRegex(self.statistics(reply, raw=False),
                                 r'Policy matches \(block and allow\)\s+unavailable')

    def test_list_detail_prints_the_last_error_as_text(self):
        record = {'name': 'example-feed', 'state': 'inactive',
                  'last_error': {'code': 'FeedHTTPError', 'message': 'Feed server returned HTTP 404',
                                 'at': 1797183393}}
        with patch.object(op, '_list_records', return_value=[record]):
            text = op.show_list('example-feed')
            raw = op.show_list('example-feed', raw=True)
        self.assertIn('Feed server returned HTTP 404 (FeedHTTPError, 2026-12-13T17:36:33Z)', text)
        self.assertNotIn("{'code'", text)
        self.assertEqual(raw['last_error']['code'], 'FeedHTTPError')

    def test_status_reports_configured_interval_in_hours(self):
        record = {'name': 'example-feed', 'update_interval_hours': 8}
        with patch.object(op, '_list_records', return_value=[record]):
            raw = op.show_list('example-feed', raw=True)
            text = op.show_list('example-feed')
        self.assertEqual(raw['update_interval_hours'], 8)
        self.assertIn('update interval hours', text)


if __name__ == '__main__':
    unittest.main()
