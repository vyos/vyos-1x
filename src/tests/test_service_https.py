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
from unittest.mock import patch

from helper import prepare_module

https = prepare_module(
    os.path.join(os.path.dirname(__file__), '../conf_mode/service_https.py'),
    'service_https',
)


class TestHttpsCertificateChain(unittest.TestCase):
    @patch.object(https, 'render')
    @patch.object(https, 'write_file')
    @patch.object(https, 'wrap_private_key', side_effect=lambda key: key)
    @patch.object(https, 'encode_certificate', side_effect=lambda cert: cert)
    @patch.object(https, 'load_certificate', side_effect=lambda pem: pem)
    @patch.object(https, 'find_chain')
    def test_ca_without_certificate_is_ignored(self, find_chain, *_):
        find_chain.side_effect = lambda cert, cas: [cert, *sorted(cas)]
        config = {
            'certificates': {'certificate': 'SERVER'},
            'pki': {
                'certificate': {
                    'SERVER': {'certificate': 'server-pem', 'private': {'key': 'key'}}
                },
                # a CA that only holds a CRL, and an unrelated CA with a certificate
                'ca': {
                    'CRL_ONLY': {'crl': 'crl-pem'},
                    'ROOT': {'certificate': 'ca-pem'},
                },
            },
        }
        https.generate(config)
        find_chain.assert_called_once_with('server-pem', {'ca-pem'})


if __name__ == '__main__':
    unittest.main()
