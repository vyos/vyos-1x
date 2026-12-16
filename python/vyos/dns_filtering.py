# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library. If not, see <http://www.gnu.org/licenses/>.

import fcntl
import hashlib
import http.client
import importlib
from importlib.metadata import distribution
import ipaddress
import json
import logging
import os
import re
import selectors
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

MAX_LISTS = 8
MAX_RULES_PER_LIST = 600_000
MAX_TOTAL_DOWNLOAD_BYTES = 64 * 1024 * 1024
MAX_TOTAL_DOWNLOAD_MIB = MAX_TOTAL_DOWNLOAD_BYTES // (1024 * 1024)
MAX_ZONE_BYTES = 64 * 1024 * 1024
MAX_DUMP_BYTES = 96 * 1024 * 1024
MAX_HELPER_MEMORY = 176 * 1024 * 1024
MAX_LOCAL_RULES = 4_096
MAX_URL_LENGTH = 2_048
MAX_LINES = 2_000_000
MAX_LINE_LENGTH = 16_384
MAX_RECORD_LENGTH = 32_768
FETCH_TOTAL_TIMEOUT = 60
FETCH_CONNECT_TIMEOUT = 10
FETCH_READ_TIMEOUT = 10
ACTIVATION_TIMEOUT = 120
LOCK_TIMEOUT = 30
STORE_DIR = Path('/config/dns-filtering')
RUNTIME_DIR = Path('/run/vyos/dns-filtering')
LUA_INCLUDE = RUNTIME_DIR / 'recursor.conf.lua'
LOCK_FILE = RUNTIME_DIR / 'publication.lock'
RECURSOR_LOCK_FILE = RUNTIME_DIR / 'recursor.lock'
APPLY_BARRIER_LOCK_FILE = RUNTIME_DIR / 'apply-barrier.lock'
DESIRED_CONFIG = RUNTIME_DIR / 'desired.json'
BARRIER_FILE = RUNTIME_DIR / 'apply-barrier.json'
MANIFEST_VERSION = 1
DESIRED_CONFIG_VERSION = 1
MAX_STATE_BYTES = 256 * 1024
MAX_DESIRED_BYTES = 2 * 1024 * 1024
_EMPTY_LUA = b'-- Managed by VyOS DNS filtering; do not edit.\n'
_SAFE_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,31}\Z')
_OBJECT = re.compile(r'[0-9a-f]{64}\.rpz\Z')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')
_DNS_LABEL = re.compile(r'[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\Z')
_URI_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@/%-]*\Z")
_URI_QUERY = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@/%?-]*\Z")
_APEX_PREFIX = 'rpz-vyos-'
_APEX_DIGEST_LENGTH = 24
_MAX_POLICY_NAME = 253 - 1 - len(_APEX_PREFIX) - _APEX_DIGEST_LENGTH
_RPZ_SUFFIXES = {'rpz-client-ip', 'rpz-ip', 'rpz-nsdname', 'rpz-nsip'}
_IPV6_GLOBAL = ipaddress.IPv6Network('2000::/3')
_IPV6_SPECIAL = tuple(map(ipaddress.IPv6Network, ('2001::/23', '2002::/16', '3fff::/20')))
_RETRY_DELAYS = (60, 120, 240, 480, 960, 1800)


class FilteringError(ValueError):
    """A configuration, feed, or activation error safe to show to an operator."""


class OversizedStateError(FilteringError):
    """A persisted state file exceeds its read limit."""


class ConfigurationChangedError(FilteringError):
    """Desired configuration changed while an update was in progress."""


class CorruptManifestError(FilteringError):
    """The durable cache metadata cannot be used."""


class IncludeRestoreError(FilteringError):
    """The policy include may hold an unverified candidate."""


class FeedHTTPError(FilteringError):
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f'Feed server returned HTTP {status}')


def _domain(value, allow_wildcard=True, max_length=_MAX_POLICY_NAME):
    if not isinstance(value, str) or not value.isascii():
        raise FilteringError('Domain names must use ASCII DNS labels')
    name = (value[:-1] if value.endswith('.') else value).lower()
    wildcard = name.startswith('*.') and allow_wildcard
    labels = name[2:].split('.') if wildcard else name.split('.')
    if any(not _DNS_LABEL.fullmatch(item) for item in labels):
        raise FilteringError(f'Invalid DNS domain: {value!r}')
    canonical = ('*.' if wildcard else '') + '.'.join(labels)
    if len(canonical) > max_length:
        raise FilteringError(f'DNS domain is too long: {value!r}')
    return canonical


def _policy_domain(value):
    name = _domain(value)
    if name.rsplit('.', 1)[-1] in _RPZ_SUFFIXES:
        raise FilteringError('RPZ meta policy triggers are not supported')
    return name


@lru_cache(maxsize=None)
def _dns_module(name):
    package_directory = str(distribution('dnspython').locate_file(''))
    if package_directory in sys.path:
        sys.path.remove(package_directory)
    sys.path.insert(0, package_directory)
    loaded_package = sys.modules.get('dns')
    if loaded_package is not None and not hasattr(loaded_package, '__path__'):
        del sys.modules['dns']
    return importlib.import_module(f'dns.{name}')


def normalize_filtering(config, enforce_aggregate_limit=True):
    if not isinstance(config, dict):
        raise FilteringError('DNS filtering configuration must be a mapping')
    lists = config.get('list', {})
    if not isinstance(lists, dict) or len(lists) > MAX_LISTS:
        raise FilteringError(f'At most {MAX_LISTS} DNS filtering lists are supported')
    result = {'list': {}, 'allow_domain': [], 'block_domain': []}
    for name, value in lists.items():
        if not isinstance(name, str) or not _SAFE_ID.fullmatch(name):
            raise FilteringError(f'Invalid DNS filtering list name: {name!r}')
        if name in ('allow', 'block', 'vyos-allow', 'vyos-block'):
            raise FilteringError(f'DNS filtering list name is reserved: {name}')
        if not isinstance(value, dict):
            raise FilteringError(f'Invalid configuration for DNS filtering list {name}')
        url = normalize_url(value.get('url'))
        try:
            interval = int(value.get('update_interval', value.get('update-interval', 8)))
            max_size = int(value.get('max_size', value.get('max-size', 8)))
        except (TypeError, ValueError) as error:
            raise FilteringError(f'Invalid refresh interval or max-size for {name}') from error
        if not 1 <= interval <= 168:
            raise FilteringError(f'Update interval for {name} must be 1..168 hours')
        if not 1 <= max_size <= 32:
            raise FilteringError(f'Max-size for {name} must be 1..32 MiB')
        result['list'][name] = {
            'url': url, 'update_interval': interval, 'max_size': max_size,
            'disable': 'disable' in value and value['disable'] is not False,
        }
        if '_pre_migration_max_size' in value:
            previous_limit = value['_pre_migration_max_size']
            if type(previous_limit) is not int or not max_size < previous_limit <= 32:
                raise FilteringError(f'Invalid pre-migration max-size for {name}')
            result['list'][name]['_pre_migration_max_size'] = previous_limit
    if (enforce_aggregate_limit
            and sum(settings['max_size'] for settings in result['list'].values())
            > MAX_TOTAL_DOWNLOAD_MIB):
        raise FilteringError(
            f'Configured DNS filtering list limits exceed the aggregate download limit '
            f'of {MAX_TOTAL_DOWNLOAD_MIB} MiB')
    for key in ('allow_domain', 'block_domain'):
        values = config.get(key, config.get(key.replace('_', '-'), []))
        if values is None:
            values = []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (tuple, list)):
            raise FilteringError(f'{key.replace("_", "-")} must be a list')
        result[key] = sorted({_policy_domain(item) for item in values})
    if len(set(result['allow_domain']) | set(result['block_domain'])) > MAX_LOCAL_RULES:
        raise FilteringError(f'At most {MAX_LOCAL_RULES} local policy entries are supported')
    return result


def normalize_url(value):
    if not isinstance(value, str) or len(value) > MAX_URL_LENGTH or not value.isascii():
        raise FilteringError('List URL must be an ASCII HTTPS URL of at most 2048 bytes')
    if _CONTROL.search(value) or any(char.isspace() for char in value):
        raise FilteringError('List URL contains whitespace or control characters')
    try:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise FilteringError('List URL has an invalid authority') from error
    if (parsed.scheme.lower() != 'https' or not host or parsed.username is not None
            or parsed.password is not None or '#' in value or port not in (None, 443)
            or parsed.netloc.lower() not in (host, f'{host}:443')):
        raise FilteringError('List URL must be a direct HTTPS hostname URL without credentials or fragment')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FilteringError('List URL must use a hostname, not an IP address')
    if len(host) > 253 or any(not _DNS_LABEL.fullmatch(label) for label in host.split('.')):
        raise FilteringError('List URL has an invalid hostname')
    if (not _URI_PATH.fullmatch(parsed.path) or not _URI_QUERY.fullmatch(parsed.query)
            or re.search(r'%(?![0-9A-Fa-f]{2})', parsed.path + '?' + parsed.query)):
        raise FilteringError('List URL has an invalid path or query')
    return urllib.parse.urlunsplit(('https', host, parsed.path, parsed.query, ''))


def _strip_comment(line):
    return line.split(';', 1)[0].rstrip()


def _absolute_name(owner, origin):
    if owner == '@':
        return origin
    wildcard = owner.startswith('*.')
    relative = owner[2:] if wildcard else owner
    if relative.endswith('.'):
        absolute = relative[:-1].lower()
    else:
        absolute = f'{relative}.{origin}' if origin else relative
    canonical = _domain(('*.' if wildcard else '') + absolute, max_length=253)
    if origin and canonical != origin and not canonical.endswith('.' + origin):
        raise FilteringError('RPZ owner is outside its zone')
    return canonical


@lru_cache(maxsize=256)
def _zone_ttl(value):
    dns_exception = _dns_module('exception')
    dns_ttl = _dns_module('ttl')
    if len(value) > 32:
        raise FilteringError('RPZ contains an invalid TTL')
    try:
        return dns_ttl.from_text(value)
    except (getattr(dns_exception, 'DNSException'), ValueError) as error:
        raise FilteringError('RPZ contains an invalid TTL') from error


def _apex_record(record_type, fields, origin):
    dns_exception = _dns_module('exception')
    dns_name = _dns_module('name')
    dns_rdata = _dns_module('rdata')
    dns_rdataclass = _dns_module('rdataclass')
    count = 7 if record_type == 'SOA' else 1
    if len(fields) != count or any(not re.fullmatch(r'[a-zA-Z0-9_.-]+', field)
                                   for field in fields):
        raise FilteringError(f'RPZ contains an invalid apex {record_type} record')
    if record_type == 'SOA':
        if not re.fullmatch(r'[0-9]{1,10}', fields[2]) or int(fields[2]) > 0xffffffff:
            raise FilteringError('RPZ SOA serial must be an unsigned 32-bit integer')
        for field in fields[3:]:
            _zone_ttl(field)
    try:
        apex = dns_name.from_text(origin + '.')
        return dns_rdata.from_text(dns_rdataclass.IN, record_type, ' '.join(fields),
                                   origin=apex, relativize=False)
    except (getattr(dns_exception, 'DNSException'), ValueError) as error:
        raise FilteringError(f'RPZ contains an invalid apex {record_type} record') from error


def _validate_cname_target(target, origin):
    dns_exception = _dns_module('exception')
    dns_name = _dns_module('name')
    dns_rdata = _dns_module('rdata')
    dns_rdataclass = _dns_module('rdataclass')
    try:
        apex = dns_name.from_text(f'{origin}.')
        dns_rdata.from_text(dns_rdataclass.IN, 'CNAME', target, origin=apex,
                            relativize=False)
    except (getattr(dns_exception, 'DNSException'), ValueError) as error:
        raise FilteringError('RPZ contains an invalid CNAME target') from error


def parse_rpz(stream, max_size=32 * 1024 * 1024):
    """Parse the deliberately narrow DNS master-file RPZ subset in T9806."""
    origin = None
    previous_owner = None
    serial = None
    have_ns = False
    rules = set()
    lines = 0
    size = 0
    logical = ''
    parens = 0
    skipped_records = 0
    while raw := stream.readline(MAX_LINE_LENGTH + 1):
        lines += 1
        if lines > MAX_LINES:
            raise FilteringError('RPZ exceeds the maximum line count')
        wire = raw if isinstance(raw, bytes) else raw.encode('utf-8')
        size += len(wire)
        if size > max_size:
            raise FilteringError('RPZ exceeds the configured download size')
        try:
            line = wire.decode('utf-8').removesuffix('\n').removesuffix('\r')
        except UnicodeDecodeError as error:
            raise FilteringError('RPZ must be valid UTF-8 text with ASCII records') from error
        if len(wire) > MAX_LINE_LENGTH or _CONTROL.search(line):
            raise FilteringError('RPZ contains an overlong line or a control character')
        line = _strip_comment(line)
        if not line.isascii():
            raise FilteringError('RPZ master-file records must contain ASCII data')
        if not line.strip():
            continue
        for char in line:
            if char == '(':
                parens += 1
            elif char == ')':
                parens -= 1
                if parens < 0:
                    raise FilteringError('RPZ has unbalanced parentheses')
        logical = (logical + ' ' + line.strip()) if logical else line
        logical = logical.replace('(', ' ').replace(')', ' ')
        if len(logical) > MAX_RECORD_LENGTH:
            raise FilteringError('RPZ contains an overlong logical record')
        if parens:
            continue
        omitted_owner = logical[:1].isspace()
        text, logical = logical.strip(), ''
        fields = text.split()
        if not fields or len(fields) > 11:
            raise FilteringError('RPZ contains an invalid record')
        if fields[0].upper() == '$TTL':
            if len(fields) != 2:
                raise FilteringError('RPZ has an invalid $TTL directive')
            _zone_ttl(fields[1])
            continue
        if fields[0].upper() == '$ORIGIN':
            if len(fields) != 2 or origin is not None or serial is not None:
                raise FilteringError('RPZ may contain one $ORIGIN before its records')
            origin = _domain(fields[1], allow_wildcard=False, max_length=253)
            continue
        if fields[0].startswith('$'):
            raise FilteringError('Unsupported RPZ directive')

        if omitted_owner:
            if previous_owner is None:
                raise FilteringError('RPZ record has an omitted or invalid owner')
            owner = previous_owner
        else:
            owner = fields.pop(0)
            previous_owner = owner
        if origin is None:
            origin = ''
        try:
            absolute = _absolute_name(owner, origin)
        except FilteringError as error:
            if len(owner) > _MAX_POLICY_NAME and not origin:
                raise FilteringError('RPZ policy owner is too long') from error
            raise FilteringError('RPZ has an invalid or out-of-zone owner') from error
        if absolute == origin:
            owner_name = '@'
        else:
            owner_name = absolute[:-len(origin) - 1] if origin else absolute
        if not fields:
            raise FilteringError('RPZ contains a record without a type')
        seen_class = seen_ttl = False
        while fields:
            if not seen_class and fields[0].upper() == 'IN':
                seen_class = True
            elif not seen_ttl and fields[0][0].isdigit():
                _zone_ttl(fields[0])
                seen_ttl = True
            else:
                break
            fields.pop(0)
        if not fields:
            raise FilteringError('RPZ contains a record without a type')
        record_type = fields.pop(0).upper()
        if record_type == 'SOA':
            if serial is not None or owner_name != '@':
                raise FilteringError('RPZ must contain exactly one complete SOA record')
            serial = _apex_record(record_type, fields, origin).serial
        elif record_type == 'NS':
            if owner_name != '@':
                raise FilteringError('RPZ must have a single-name apex NS record')
            _apex_record(record_type, fields, origin)
            have_ns = True
        elif record_type == 'CNAME':
            if len(fields) != 1:
                raise FilteringError('RPZ contains an invalid CNAME record')
            if owner_name == '@':
                raise FilteringError('RPZ meta policy triggers are not supported')
            _validate_cname_target(fields[0], origin)
            if fields[0] != '.':
                skipped_records += 1
                continue
            if owner_name.rsplit('.', 1)[-1] in _RPZ_SUFFIXES:
                skipped_records += 1
                continue
            if len(owner_name) > _MAX_POLICY_NAME:
                raise FilteringError('RPZ policy owner is too long')
            rules.add(owner_name)
            if len(rules) > MAX_RULES_PER_LIST:
                raise FilteringError('RPZ exceeds the per-list rule limit')
        else:
            raise FilteringError('Unsupported RPZ record type or class')
    if logical or parens:
        raise FilteringError('RPZ ends with an incomplete logical record')
    if origin is None or serial is None or not have_ns or not rules:
        raise FilteringError('RPZ requires an SOA, an apex NS, and at least one policy record')
    return {'origin': origin, 'serial': serial, 'rules': sorted(rules),
            'rule_count': len(rules), 'skipped_records': skipped_records}


def parse_rpz_bytes(data, max_size=32 * 1024 * 1024):
    return parse_rpz(BytesIO(data), max_size)


def canonical_zone(parsed, zone_name, action='block'):
    if not _SAFE_ID.fullmatch(zone_name) or action not in ('block', 'allow'):
        raise FilteringError('Invalid generated RPZ identity or action')
    digest = hashlib.sha256(f'{zone_name}\n{action}\n'.encode('ascii'))
    for index, owner in enumerate(parsed['rules']):
        if index:
            digest.update(b'\n')
        digest.update(owner.encode('ascii'))
    identity = digest.hexdigest()
    apex = f'{_APEX_PREFIX}{identity[:_APEX_DIGEST_LENGTH]}.'
    serial = int(identity[:8], 16) or 1
    header = (f'$TTL 60\n$ORIGIN {apex}\n'
              f'@ 60 IN SOA localhost. root.localhost. {serial} 3600 600 86400 60\n'
              '@ 60 IN NS localhost.\n').encode('ascii')
    suffix = b' 60 IN CNAME rpz-passthru.\n' if action == 'allow' else b' 60 IN CNAME .\n'
    with BytesIO() as output:
        output.write(header)
        size = len(header)
        for owner in parsed['rules']:
            size += len(owner) + len(suffix)
            if size > MAX_ZONE_BYTES:
                raise FilteringError('Generated DNS filtering zone exceeds the artifact size limit')
            output.write(owner.encode('ascii'))
            output.write(suffix)
        return apex, output.getvalue()


def local_zone(values, zone_name, action):
    normalized = sorted({_policy_domain(item) for item in values})
    parsed = {'serial': 1, 'rules': normalized}
    return canonical_zone(parsed, zone_name, action)


def _policy_name(name):
    return name if name in ('vyos-allow', 'vyos-block') else f'vyos-{name}'


def _safe_error_text(value, limit=300):
    text = re.sub(r'https?://\S+', '[URL]', str(value))
    text = re.sub(r'[\x00-\x1f\x7f]+', ' ', text)
    return text[:limit]


def render_lua(managed_zones):
    lines = ['-- Managed by VyOS DNS filtering; do not edit.']
    for zone in managed_zones:
        name, path, count, action = zone
        if count <= 0:
            continue
        options = [f'policyName="{_policy_name(name)}"',
                   f'zoneSizeHint={int(count)}']
        if action == 'block':
            options.extend(('extendedErrorCode=15',
                            f'extendedErrorExtra="Blocked by {_policy_name(name)}"'))
        lines.append(f'rpzFile("{path}", {{{", ".join(options)}}})')
    return '\n'.join(lines) + '\n'


def _is_public_address(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address not in _IPV6_GLOBAL or any(address in net for net in _IPV6_SPECIAL):
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, context, deadline):
        super().__init__(host, port, timeout=FETCH_CONNECT_TIMEOUT, context=context)
        self.deadline = deadline

    def connect(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError('Feed download deadline exceeded')
        answers = socket.getaddrinfo(f'{self.host}.', self.port, type=socket.SOCK_STREAM)
        if not answers or any(not _is_public_address(item[4][0]) for item in answers):
            raise FilteringError('Feed hostname resolves to a non-public IP address')
        last_error = None
        connect_deadline = min(self.deadline, time.monotonic() + FETCH_CONNECT_TIMEOUT)
        for family, socktype, proto, _, sockaddr in answers:
            remaining = connect_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Feed download deadline exceeded')
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(remaining)
                sock.connect(sockaddr)
                remaining = connect_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Feed connection deadline exceeded')
                sock.settimeout(remaining)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                self.sock.settimeout(FETCH_READ_TIMEOUT)
                return
            except OSError as error:
                sock.close()
                last_error = error
        if isinstance(last_error, ssl.SSLCertVerificationError):
            raise last_error
        raise OSError('Unable to connect to the validated feed host') from last_error


def _validator(value):
    if (isinstance(value, str) and len(value) <= 1024 and value.isascii()
            and not _CONTROL.search(value) and '\t' not in value):
        return value
    return None


def _retry_after(value, now=None):
    if not value or len(value) > 128:
        return None
    if re.fullmatch(r'[0-9]{1,10}', value):
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, int(date.timestamp() - (time.time() if now is None else now)))
    except (TypeError, ValueError, OverflowError):
        return None


def fetch_url(url, max_bytes, etag=None, last_modified=None, sink=None):
    """Fetch one uncompressed HTTPS response without redirects or proxy use."""
    url = normalize_url(url)
    parsed = urllib.parse.urlsplit(url)
    deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
    context = ssl.create_default_context()
    connection = _PinnedHTTPSConnection(parsed.hostname, 443, context, deadline)
    path = parsed.path + (f'?{parsed.query}' if parsed.query else '')
    headers = {'Host': parsed.hostname, 'Accept-Encoding': 'identity',
               'Connection': 'close', 'User-Agent': 'VyOS-DNS-Filtering/1'}
    if _validator(etag):
        headers['If-None-Match'] = etag
    if _validator(last_modified):
        headers['If-Modified-Since'] = last_modified
    try:
        connection.request('GET', path, headers=headers)
        response = connection.getresponse()
        if response.status == 304:
            return {'status': 304, 'body': b'', 'download_bytes': 0}
        if response.status != 200:
            retry = (_retry_after(response.getheader('Retry-After'))
                     if response.status in (429, 503) else None)
            raise FeedHTTPError(response.status, retry)
        length = response.getheader('Content-Length')
        if length is not None and (not re.fullmatch(r'[0-9]{1,10}', length)
                                   or int(length) > max_bytes):
            raise FilteringError('Feed Content-Length exceeds the configured download limit')
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise FilteringError('Compressed feed responses are not supported')
        framing = response.getheader('Transfer-Encoding')
        if framing is not None and (framing.lower() != 'chunked' or length is not None):
            raise FilteringError('Feed response has unsupported or ambiguous framing')
        body = bytearray() if sink is None else None
        digest = hashlib.sha256()
        size = 0
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError('Feed download deadline exceeded')
            chunk = response.read(min(65_536, max_bytes + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise FilteringError('Feed exceeds the configured download limit')
            digest.update(chunk)
            if sink is None:
                body.extend(chunk)
            else:
                sink.write(chunk)
        if length is not None and size != int(length):
            raise FilteringError('Feed response ended before Content-Length bytes arrived')
        return {'status': 200, 'body': bytes(body) if body is not None else None,
                'download_bytes': size, 'body_sha256': digest.hexdigest(),
                'etag': _validator(response.getheader('ETag')),
                'last_modified': _validator(response.getheader('Last-Modified'))}
    finally:
        connection.close()


def _fetch_and_parse(url, max_bytes, etag, last_modified, fetch, timeout):
    if fetch is not fetch_url:
        result = fetch(url, max_bytes, etag, last_modified)
        body = result['body']
        parsed = parse_rpz_bytes(body, max_bytes) if result['status'] == 200 else None
        return {**result, 'download_bytes': len(body),
                'body_sha256': hashlib.sha256(body).hexdigest()}, parsed

    with tempfile.TemporaryFile() as output:
        try:
            subprocess.run(
                [sys.executable, '-m', 'vyos.dns_filtering'],
                input=json.dumps([url, max_bytes, etag, last_modified]).encode('ascii'),
                stdout=output, stderr=subprocess.DEVNULL, cwd='/',
                timeout=timeout, check=True, user='nobody', group='nogroup',
                extra_groups=[], umask=0o077,
            )
        except subprocess.TimeoutExpired as error:
            raise FilteringError('Feed download and parsing deadline exceeded') from error
        except (OSError, subprocess.CalledProcessError) as error:
            raise FilteringError('Unprivileged DNS feed helper failed') from error
        if output.tell() > MAX_ZONE_BYTES:
            raise FilteringError('Unprivileged DNS feed helper exceeded its output limit')
        output.seek(0)
        try:
            response = json.load(output)
        except (RecursionError, ValueError) as error:
            raise FilteringError('Unprivileged DNS feed helper returned invalid data') from error
    if not isinstance(response, dict):
        raise FilteringError('Unprivileged DNS feed helper returned invalid data')
    if 'http_error' in response and type(response['http_error']) is int:
        raise FeedHTTPError(response['http_error'], response.get('retry_after'))
    if isinstance(response.get('error'), str):
        raise FilteringError(response['error'])
    result = response.get('result')
    if not isinstance(result, dict) or result.get('status') not in (200, 304):
        raise FilteringError('Unprivileged DNS feed helper returned invalid data')
    return result, response.get('parsed')


def _feed_helper():
    import resource

    if os.geteuid() == 0 or os.getegid() == 0:
        raise FilteringError('Refusing to run the DNS feed helper with root privileges')
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_ZONE_BYTES, MAX_ZONE_BYTES))
    resource.setrlimit(resource.RLIMIT_AS, (MAX_HELPER_MEMORY, MAX_HELPER_MEMORY))
    try:
        url, limit, etag, last_modified = json.loads(sys.stdin.buffer.read(16_384))
        with tempfile.TemporaryFile() as body:
            result = fetch_url(url, limit, etag, last_modified, sink=body)
            body.seek(0)
            parsed = parse_rpz(body, limit) if result['status'] == 200 else None
        result.pop('body')
    except FeedHTTPError as error:
        json.dump({'http_error': error.status, 'retry_after': error.retry_after}, sys.stdout)
    except FilteringError as error:
        json.dump({'error': str(error)}, sys.stdout)
    except ssl.SSLCertVerificationError:
        json.dump({'error': 'Feed server TLS certificate did not verify'}, sys.stdout)
    except (OSError, http.client.HTTPException):
        json.dump({'error': 'Feed transport did not complete'}, sys.stdout)
    else:
        json.dump({'result': result, 'parsed': parsed}, sys.stdout)


@contextmanager
def _directory_fd(path, create=False, mode=0o700):
    path = Path(path)
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink():
        raise FilteringError(f'Refusing to use a symlink directory: {path}')
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise FilteringError(f'DNS filtering directory has unsafe ownership or permissions: {path}')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def recursor_reload_lock(timeout=LOCK_TIMEOUT):
    """Serialize changes to the live Recursor configuration."""
    fd = _lock_file(RECURSOR_LOCK_FILE)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise FilteringError('Timed out waiting for a DNS resolver reload') from error
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _check_file(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or info.st_nlink != 1):
        raise FilteringError('DNS filtering state file has unsafe ownership or permissions')


def _read_file(path, limit=MAX_STATE_BYTES):
    path = Path(path)
    with _directory_fd(path.parent) as directory:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            _check_file(info)
            if info.st_size > limit:
                raise OversizedStateError('DNS filtering state file is oversized')
            data = source.read(limit + 1)
            if len(data) > limit:
                raise OversizedStateError('DNS filtering state file is oversized')
            return data


def _optional_file(path, limit=MAX_STATE_BYTES):
    try:
        return _read_file(path, limit)
    except FileNotFoundError:
        return None


def _atomic_write(path, data, mode=0o600):
    path = Path(path)
    temporary = f'.{path.name}.{uuid4().hex}.tmp'
    with _directory_fd(path.parent, create=True) as directory:
        try:
            _check_file(os.stat(path.name, dir_fd=directory, follow_symlinks=False))
        except FileNotFoundError:
            pass
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     mode, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fchmod(output.fileno(), mode)
                os.fsync(output.fileno())
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def _write_include(path, data, previous):
    """Write a policy include, restoring the previous one if the write fails late."""
    try:
        _atomic_write(path, data, 0o644)
    except (FilteringError, OSError) as error:
        try:
            _restore_file(path, previous, 0o644)
        except (FilteringError, OSError) as restore_error:
            raise IncludeRestoreError(
                'DNS filtering policy include could not be restored: '
                f'{_safe_error_text(restore_error)}') from error
        raise


def _write_json(path, data):
    _atomic_write(path, (json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n').encode())


def _empty_manifest():
    return {'version': MANIFEST_VERSION, 'lists': {}, 'pending': {}}


def _load_manifest(path=STORE_DIR / 'manifest.json'):
    try:
        return _decode_manifest(_optional_file(path))
    except OversizedStateError as error:
        raise CorruptManifestError('DNS filtering manifest is oversized') from error


def _decode_manifest(raw):
    if raw is None:
        return _empty_manifest()
    try:
        data = json.loads(raw)
    except (RecursionError, ValueError) as error:
        raise CorruptManifestError('DNS filtering manifest is unreadable') from error
    if (not isinstance(data, dict) or data.get('version') != MANIFEST_VERSION
            or not isinstance(data.get('lists'), dict)
            or not isinstance(data.get('pending', {}), dict)):
        raise CorruptManifestError('DNS filtering manifest has an unsupported format')
    data.setdefault('pending', {})
    for section in ('lists', 'pending'):
        for name, entry in list(data[section].items()):
            if (not _SAFE_ID.fullmatch(name) or not isinstance(entry, dict)
                    or ('object' in entry and (not isinstance(entry['object'], str)
                                               or not _OBJECT.fullmatch(entry['object'])))
                    or any(type(entry[key]) is not int or entry[key] < 0
                           for key in ('rule_count', 'download_bytes', 'last_attempt_at',
                                       'zone_bytes', 'consecutive_failures', 'activation_attempt_at',
                                       'activation_failures') if key in entry)
                    or (entry.get('last_error') is not None
                        and not isinstance(entry['last_error'], dict))):
                logging.warning('DNS filtering: ignoring malformed cache entry')
                data[section].pop(name)
    return data


def _prune_zones(directory, retained):
    try:
        with _directory_fd(directory) as fd:
            for name in os.listdir(fd):
                if ((_OBJECT.fullmatch(name) and name not in retained)
                        or re.fullmatch(r'\.[0-9a-f]{64}\.rpz\.[0-9a-f]{32}\.tmp', name)):
                    os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        return


def _prune_store(store, manifest):
    retained = {entry.get('object') for section in ('lists', 'pending')
                for entry in manifest[section].values()}
    _prune_zones(Path(store) / 'objects', retained)


def _lock_file(path):
    with _directory_fd(path.parent, create=True, mode=0o755) as directory:
        fd = os.open(path.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        try:
            _check_file(os.fstat(fd))
        except FilteringError:
            os.close(fd)
            raise
        return fd


@contextmanager
def publication_lock(timeout=LOCK_TIMEOUT):
    fd = _lock_file(LOCK_FILE)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise FilteringError('Timed out waiting for a DNS filtering publication') from error
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


@contextmanager
def _apply_barrier_lock(timeout=ACTIVATION_TIMEOUT + LOCK_TIMEOUT):
    fd = _lock_file(APPLY_BARRIER_LOCK_FILE)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise FilteringError('Timed out waiting for a DNS configuration apply') from error
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _process_start_time(pid):
    with open(f'/proc/{pid}/stat', encoding='ascii') as status:
        raw = status.read()
    fields = raw[raw.rfind(')') + 2:].split()
    if len(fields) <= 19:
        raise ValueError('Invalid process status')
    return fields[19]


def _boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()


def _parse_apply_barrier(raw):
    try:
        barrier = json.loads(raw)
        pid = barrier['pid']
        start_time = barrier['start_time']
        boot_id = barrier['boot_id']
        token = barrier['token']
        if (type(pid) is not int or not isinstance(start_time, str)
                or not isinstance(boot_id, str) or not isinstance(token, str)):
            raise ValueError
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise FilteringError('DNS filtering apply barrier is corrupt') from error
    return barrier


def _read_apply_barrier():
    raw = _optional_file(BARRIER_FILE)
    if raw is None:
        return None
    fd = _lock_file(APPLY_BARRIER_LOCK_FILE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _parse_apply_barrier(raw)
        BARRIER_FILE.unlink(missing_ok=True)
        return None
    finally:
        os.close(fd)


def apply_in_progress():
    return _read_apply_barrier() is not None


@contextmanager
def apply_barrier():
    """Prevent worker publication while conf-mode and hostsd apply DNS changes."""
    pid = os.getpid()
    start_time = _process_start_time(pid)
    token = uuid4().hex
    with _apply_barrier_lock():
        # Drain a worker reload before publishing the barrier. Both reload
        # admission and barrier entry take the resolver lock before publication.
        with recursor_reload_lock(timeout=ACTIVATION_TIMEOUT + LOCK_TIMEOUT):
            with publication_lock():
                BARRIER_FILE.unlink(missing_ok=True)
                _write_json(BARRIER_FILE, {
                    'pid': pid, 'start_time': start_time, 'boot_id': _boot_id(),
                    'token': token,
                })
        try:
            yield
        finally:
            with publication_lock():
                raw = _optional_file(BARRIER_FILE)
                if raw is not None and _parse_apply_barrier(raw)['token'] == token:
                    BARRIER_FILE.unlink(missing_ok=True)


def _require_current(desired_path, expected_config, generation):
    barrier = _read_apply_barrier()
    if barrier and barrier['pid'] != os.getpid():
        raise ConfigurationChangedError('DNS configuration apply is in progress')
    if (desired_path is not None
            and _read_snapshot(desired_path) != (expected_config, generation)):
        raise ConfigurationChangedError('DNS filtering configuration changed during feed download')


def _attempt_metadata(now):
    return {'last_attempt_at': int(time.time() if now is None else now),
            'attempt_monotonic': int(time.monotonic()), 'attempt_boot_id': _boot_id()}


def _store_feed(name, config, result, parsed, store, desired_path, generation, now):
    settings = config['list'][name]
    zone_apex, zone = canonical_zone(parsed, name)
    digest = hashlib.sha256(zone).hexdigest()
    object_name = f'{digest}.rpz'
    store = Path(store)
    with publication_lock():
        _require_current(desired_path, config, generation)
        manifest = _load_manifest(store / 'manifest.json')
        _prune_ineligible(manifest, config, generation)
        download_bytes = result['download_bytes']
        remaining = {**manifest['lists'], **manifest['pending']}
        remaining.pop(name, None)
        if download_bytes + sum(entry.get('download_bytes', 0)
                                for entry in remaining.values()) > MAX_TOTAL_DOWNLOAD_BYTES:
            raise FilteringError('DNS filtering feeds exceed the aggregate download size limit')
        _prune_store(store, manifest)
        previous = manifest['lists'].get(name, {})
        attempt = _attempt_metadata(now)
        artifact = store / 'objects' / object_name
        unchanged = (previous.get('url_hash') == _url_hash(settings)
                     and previous.get('object') == object_name
                     and previous.get('process_epoch') is not None
                     and previous['process_epoch'] == _process_epoch())
        if unchanged:
            try:
                unchanged = _accepted_artifact(store, previous) == zone
            except (OSError, FilteringError):
                unchanged = False
        if not unchanged:
            _atomic_write(artifact, zone, 0o640)
        section = 'lists' if unchanged else 'pending'
        manifest[section][name] = {
            **(previous if unchanged else {}),
            'url_hash': _url_hash(settings),
            'object': object_name,
            'sha256': digest,
            'body_sha256': result['body_sha256'],
            'origin': parsed['origin'],
            'zone_apex': zone_apex,
            'serial': parsed['serial'],
            'rule_count': parsed['rule_count'],
            'download_bytes': download_bytes,
            'zone_bytes': len(zone),
            'etag': _validator(result.get('etag')),
            'last_modified': _validator(result.get('last_modified')),
            **attempt,
            'last_success_at': attempt['last_attempt_at'],
            'loaded_at': previous.get('loaded_at'),
            'last_error': None,
            'consecutive_failures': 0,
            'retry_after': None,
            'generation': generation,
        }
        _write_json(store / 'manifest.json', manifest)
    return not unchanged


def _accepted_artifact(store, entry):
    digest = entry.get('sha256')
    if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or entry.get('object') != f'{digest}.rpz'
            or not 0 < entry.get('rule_count', 0) <= MAX_RULES_PER_LIST):
        raise FilteringError('Accepted zone metadata is invalid')
    data = _read_file(Path(store) / 'objects' / entry['object'], MAX_ZONE_BYTES)
    if len(data) != entry.get('zone_bytes') or hashlib.sha256(data).hexdigest() != digest:
        raise FilteringError('Accepted zone failed its integrity check')
    return data


def _url_hash(settings):
    return hashlib.sha256(settings['url'].encode('ascii')).hexdigest()


def _eligible(entry, settings, *, pending=False):
    max_size = settings['max_size']
    if not pending:
        max_size = settings.get('_pre_migration_max_size', max_size)
    return (entry.get('url_hash') == _url_hash(settings)
            and 0 < entry.get('download_bytes', 0) <= max_size * 1024 * 1024)


def _managed_zones(config, manifest, runtime=RUNTIME_DIR, store=STORE_DIR,
                   include_pending=False, publish=True):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True, mode=0o755)
    zones = []
    for label, key, action in (
        ('vyos-allow', 'allow_domain', 'allow'),
        ('vyos-block', 'block_domain', 'block'),
    ):
        values = config.get(key, [])
        if not values:
            continue
        _, data = local_zone(values, label, action)
        filename = f'{hashlib.sha256(data).hexdigest()}.rpz'
        _atomic_write(runtime / filename, data, 0o644)
        zones.append((label, str(runtime / filename), len(values), action))
    for name, settings in sorted(config.get('list', {}).items()):
        if settings.get('disable'):
            continue
        pending = include_pending and name in manifest['pending']
        entry = manifest['pending' if pending else 'lists'].get(name, {})
        if not entry.get('object') or not _eligible(entry, settings, pending=pending):
            continue
        try:
            data = _accepted_artifact(store, entry)
        except (OSError, FilteringError) as error:
            if pending:
                raise FilteringError(f'Pending zone for {name} cannot be activated') from error
            message = 'Cached policy is unavailable or failed validation'
            logging.warning('DNS filtering %s: %s', name, message)
            manifest['lists'][name] = {
                'url_hash': _url_hash(settings), 'last_attempt_at': 0,
                'last_error': {'code': 'cache-invalid', 'message': message, 'at': int(time.time())},
            }
            continue
        path = runtime / entry['object']
        if _optional_file(path, MAX_ZONE_BYTES) != data:
            _atomic_write(path, data, 0o644)
        zones.append((name, str(path), entry['rule_count'], 'block'))
    if publish:
        lua = render_lua(zones).encode('ascii')
        _atomic_write(runtime / 'recursor.conf.lua', lua, 0o644)
    return zones


def _rec_control_args(timeout, *command):
    return ['rec_control', '--config-dir=/run/pdns-recursor',
            f'--timeout={max(1, int(timeout))}', *command]


def _zone_dump(policy, timeout=60):
    with tempfile.TemporaryFile() as output:
        _control_output(_rec_control_args(timeout, 'dump-rpz', policy, '-'),
                        output, timeout, MAX_DUMP_BYTES)
        output.seek(0)
        while line := output.readline(MAX_LINE_LENGTH + 1):
            yield line


def _process_epoch():
    try:
        result = subprocess.run(
            ['systemctl', 'show', '--property=MainPID', '--value', 'pdns-recursor.service'],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        pid = int(result.stdout.strip())
        if pid <= 0:
            return None
        start_time = _process_start_time(pid)
        boot_id = _boot_id()
    except (OSError, ValueError):
        return None
    return f'{boot_id}:{pid}:{start_time}'


def resolver_is_running():
    return _process_epoch() is not None


def _control_output(argv, target, timeout, max_output):
    command = Path(argv[0]).name
    deadline = time.monotonic() + timeout
    stderr = bytearray()
    size = 0
    try:
        with (subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
              selectors.DefaultSelector() as selector):
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            try:
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    for key, _ in selector.select(remaining):
                        chunk = os.read(key.fd, 65_536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        if key.fileobj is process.stderr:
                            stderr.extend(chunk)
                        else:
                            size += len(chunk)
                            if size <= max_output:
                                target.write(chunk)
                        if size > max_output or len(stderr) > 16_384:
                            raise FilteringError(f'{command} returned oversized output')
                result = process.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, subprocess.SubprocessError) as error:
        raise FilteringError(f'{command} could not complete') from error
    if result:
        message = _safe_error_text(stderr.decode('utf-8', 'replace').strip(), 500)
        raise FilteringError(f'{command} failed: {message or result}')


def socket_output(argv, timeout=30, max_output=1024 * 1024):
    output = BytesIO()
    _control_output(argv, output, timeout, max_output)
    return output.getvalue()


def _dump_lines(content):
    return BytesIO(content) if isinstance(content, bytes) else content


def _check_deadline(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FilteringError('DNS filtering activation verification timed out')
    return remaining


def _verify_zones(zones, dump=_zone_dump, deadline=None):
    def fingerprint(owner, target):
        return int.from_bytes(hashlib.sha256(f'{owner} {target}'.encode('ascii')).digest(),
                              'big')

    for name, filename, expected, _ in zones:
        if deadline is not None:
            _check_deadline(deadline)
        with Path(filename).open(encoding='ascii') as zone:
            apex = None
            expected_records = 0
            for index, line in enumerate(zone):
                if deadline is not None and index % 4096 == 0:
                    _check_deadline(deadline)
                fields = line.split()
                if fields and fields[0] == '$ORIGIN':
                    apex = fields[1]
                elif len(fields) == 5 and fields[3] == 'CNAME' and apex:
                    owner = apex if fields[0] == '@' else f'{fields[0]}.{apex}'
                    expected_records += fingerprint(owner, fields[-1])
        records = 0
        count = 0
        lines = _dump_lines(dump(_policy_name(name)))
        try:
            for index, raw in enumerate(lines):
                if deadline is not None and index % 4096 == 0:
                    _check_deadline(deadline)
                if len(raw) > MAX_LINE_LENGTH:
                    raise FilteringError(f'Loaded RPZ {name} dump contains an overlong line')
                try:
                    fields = raw.decode('ascii').split()
                except UnicodeError as error:
                    raise FilteringError(f'Loaded RPZ {name} dump is not ASCII') from error
                if len(fields) >= 5 and fields[-2].upper() == 'CNAME':
                    records += fingerprint(fields[0].lower(), fields[-1].lower())
                    count += 1
        finally:
            lines.close()
        if count != expected:
            raise FilteringError(f'Loaded RPZ {name} has {count} policy records; expected {expected}')
        if records != expected_records:
            raise FilteringError(f'Loaded RPZ {name} does not match the requested policy')


def _policy_names(lua):
    return set(re.findall(r'policyName="(vyos-[a-z0-9-]{1,41})"', lua))


def _lua_zones(lua):
    return [(policy if policy in ('vyos-allow', 'vyos-block')
             else policy.removeprefix('vyos-'),
             filename, int(count), 'allow' if policy == 'vyos-allow' else 'block')
            for filename, policy, count in re.findall(
                r'rpzFile\("([^"]+)", \{policyName="(vyos-[a-z0-9-]{1,41})", '
                r'zoneSizeHint=(\d+)', lua)]


def _flush_policy_cache():
    socket_output(['rec_control', '--config-dir=/run/pdns-recursor', 'wipe-cache', '.$'],
                  timeout=30)


def _verify_removed(previous, current, dump=_zone_dump):
    expected = _policy_names(previous) if isinstance(previous, str) else previous
    for policy in sorted(expected - {_policy_name(zone[0]) for zone in current}):
        try:
            lines = _dump_lines(dump(policy))
            try:
                next(lines, None)
            finally:
                lines.close()
        except FilteringError as error:
            message = str(error).lower()
            if (message.endswith(f'no rpz zone named {policy}')
                    or any(marker in message for marker in ('unknown zone', 'no such zone'))):
                continue
            raise
        raise FilteringError(f'Removed RPZ policy {policy} is still loaded')


def _reload_and_verify(zones, removed, dump, flush_cache=False,
                       reload_config=True):
    with recursor_reload_lock():
        # A configuration apply may have started after the caller released the
        # publication lock; it owns the resolver until it finishes.
        with publication_lock():
            barrier = _read_apply_barrier()
        if barrier and barrier['pid'] != os.getpid():
            raise ConfigurationChangedError('DNS configuration apply is in progress')
        deadline = time.monotonic() + ACTIVATION_TIMEOUT
        epoch = _process_epoch()
        if epoch is None:
            raise FilteringError('PowerDNS Recursor is not ready')
        if reload_config:
            timeout = min(60, _check_deadline(deadline))
            socket_output(_rec_control_args(timeout, 'reload-lua-config'),
                          timeout=timeout)

        def bounded_dump(policy):
            remaining = _check_deadline(deadline)
            return _zone_dump(policy, min(60, remaining)) if dump is _zone_dump else dump(policy)

        _verify_zones(zones, bounded_dump, deadline)
        _verify_removed(removed, zones, bounded_dump)
        _check_deadline(deadline)
        if flush_cache:
            _flush_policy_cache()
        if epoch != _process_epoch():
            raise FilteringError('PowerDNS Recursor epoch changed during policy activation')
        return epoch


def _publication_state(runtime):
    raw = _optional_file(Path(runtime) / 'publication.json')
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if (not isinstance(data['previous'], str) or not data['previous'].isascii()
                or not isinstance(data['policies'], list)
                or not isinstance(data.get('token', ''), str)
                or any(not isinstance(policy, str)
                       or not re.fullmatch(r'vyos-[a-z0-9-]{1,41}', policy)
                       for policy in data['policies'])):
            raise ValueError
        return data
    except (KeyError, RecursionError, TypeError, ValueError) as error:
        raise FilteringError('DNS filtering publication journal is corrupt') from error


def _restore_file(path, data, mode=0o600):
    if data is None:
        Path(path).unlink(missing_ok=True)
    else:
        _atomic_write(path, data, mode)


def _publish_offline(include, candidate, previous, state):
    _write_include(include, candidate, previous)
    restore = [(include, previous, 0o644)]
    try:
        for path, old, save in state:
            restore.append((path, old, 0o600))
            save()
    except (FilteringError, OSError):
        failures = []
        for path, data, mode in restore:
            try:
                _restore_file(path, data, mode)
            except (FilteringError, OSError) as error:
                failures.append(f'{path.name}: {_safe_error_text(error)}')
        if failures:
            raise FilteringError('Offline DNS filtering rollback failed: ' + '; '.join(failures))
        raise


def _recover_manifest(path):
    try:
        return _load_manifest(path)
    except CorruptManifestError as error:
        logging.warning('DNS filtering: %s; discarding unusable cache metadata', error)
        return _empty_manifest()


def _publication_manifest(path):
    try:
        old = _optional_file(path)
    except OversizedStateError:
        logging.warning('DNS filtering: discarding oversized cache metadata')
        return _empty_manifest(), None, True
    try:
        return _decode_manifest(old), old, old is not None
    except CorruptManifestError as error:
        logging.warning('DNS filtering: %s; discarding unusable cache metadata', error)
        return _empty_manifest(), old, True


def _prune_ineligible(manifest, config, generation=None):
    for section in ('lists', 'pending'):
        pending = section == 'pending'
        for name, entry in list(manifest[section].items()):
            settings = config.get('list', {}).get(name)
            if (not settings or entry.get('url_hash') != _url_hash(settings)
                    or (entry.get('object') and not _eligible(entry, settings, pending=pending))
                    or (pending and (not entry.get('object')
                        or settings.get('disable') or entry.get('generation') != generation))):
                del manifest[section][name]


def _available_memory():
    with open('/proc/meminfo', encoding='ascii') as info:
        for line in info:
            if match := re.fullmatch(r'MemAvailable:[ \t]+([0-9]+) kB\n', line):
                return int(match[1]) * 1024
    raise FilteringError('DNS filtering could not determine available memory')


def _activation_memory_required(previous, zones, initial_load=False):
    resident_rules = 0 if initial_load else sum(zone[2] for zone in _lua_zones(previous))
    candidate_rules = sum(zone[2] for zone in zones)
    return 32 * 1024 * 1024 + 256 * (resident_rules + candidate_rules)


def _check_reload_memory_locked(runtime):
    raw = _optional_file(Path(runtime) / 'recursor.conf.lua', MAX_DESIRED_BYTES)
    try:
        current = (raw or _EMPTY_LUA).decode('ascii')
    except UnicodeDecodeError as error:
        raise FilteringError('DNS filtering policy include is not valid ASCII') from error
    publication = _publication_state(runtime)
    previous = publication['previous'] if publication else current
    zones = _lua_zones(current)
    if zones and _available_memory() < _activation_memory_required(previous, zones):
        raise FilteringError('Not enough memory headroom to reload DNS filtering policy')


def check_reload_memory(runtime=RUNTIME_DIR):
    with publication_lock():
        _check_reload_memory_locked(runtime)


@contextmanager
def recursor_reload_guard(runtime=RUNTIME_DIR):
    """Keep the policy include stable from memory admission through reload."""
    with publication_lock():
        _check_reload_memory_locked(runtime)
        yield


def reconcile(config, store=STORE_DIR, runtime=RUNTIME_DIR, dump=_zone_dump,
              reload_config=True, verify_loaded=False, activate_pending=False,
              configure=False, generation=None):
    """Verify the include loaded by the service, or publish and verify a new one."""
    runtime = Path(runtime)
    desired_path = runtime / 'desired.json'
    manifest_path = Path(store) / 'manifest.json'
    lua_include = runtime / 'recursor.conf.lua'
    publication = runtime / 'publication.json'
    with publication_lock():
        barrier = _read_apply_barrier()
        if barrier and barrier['pid'] != os.getpid():
            raise ConfigurationChangedError('DNS configuration apply is in progress')
        old_desired = _optional_file(desired_path, MAX_DESIRED_BYTES)
        if not configure and old_desired is not None:
            _require_current(desired_path, config, generation)
        if not configure and runtime == RUNTIME_DIR and old_desired is None:
            raise FilteringError('DNS filtering desired configuration is missing')
        manifest, old_manifest, replace_manifest = _publication_manifest(manifest_path)
        _prune_ineligible(manifest, config, generation)
        actual_bytes = _optional_file(lua_include)
        actual = (actual_bytes or _EMPTY_LUA).decode('ascii')
        interrupted = _publication_state(runtime)
        previous = interrupted['previous'] if interrupted else actual
        zones = _managed_zones(config, manifest, runtime, store, activate_pending, publish=False)
        incomplete = False
        if verify_loaded:
            if actual_bytes is None:
                raise FilteringError('The loaded DNS filtering include is missing')
            supplied = _lua_zones(actual)
            incomplete = supplied != zones
            zones = supplied
            candidate = actual
        else:
            candidate = render_lua(zones)
        candidate_bytes = candidate.encode('ascii')
        reload_required = (reload_config and not verify_loaded
                           and (interrupted is not None or candidate != actual))
        if reload_required:
            required = _activation_memory_required(previous, zones)
            if _available_memory() < required:
                raise FilteringError('Not enough memory headroom to reload DNS filtering policy')
        if not reload_config and not verify_loaded:
            state = ()
            if configure:
                state = (
                    (manifest_path, old_manifest, lambda: _write_json(manifest_path, manifest)),
                    (desired_path, old_desired, lambda: _save_desired(desired_path, config)),
                )
            _publish_offline(lua_include, candidate_bytes, actual_bytes, state)
            if configure:
                try:
                    publication.unlink(missing_ok=True)
                    _prune_store(store, manifest)
                    _prune_zones(runtime, {Path(zone[1]).name for zone in zones})
                except (OSError, FilteringError) as error:
                    logging.warning('DNS filtering: publication cleanup failed: %s',
                                    _safe_error_text(error))
            return zones
        possible = _policy_names(actual) | _policy_names(candidate) | _policy_names(previous)
        if interrupted:
            possible.update(interrupted['policies'])
        check_desired = not configure and old_desired is not None
        previous_bytes = previous.encode('ascii')
        token = uuid4().hex
        _write_json(publication, {'previous': previous, 'policies': sorted(possible),
                                  'token': token})
        if not verify_loaded:
            try:
                _write_include(lua_include, candidate_bytes, actual_bytes)
            except IncludeRestoreError:
                # Keep the journal so recovery reloads the previous policy set.
                raise
            except (FilteringError, OSError):
                if not interrupted:
                    publication.unlink(missing_ok=True)
                raise

    # Reload and witness without the lock: a large policy set takes minutes, and
    # commits and hostsd must not wait for it. Writers recheck ownership below.
    try:
        epoch = _reload_and_verify(
            zones, possible, dump, flush_cache=reload_required,
            reload_config=reload_required,
        )
        failure = None
    except (FilteringError, OSError, ValueError) as error:
        failure = error

    def require_owner(expected):
        _require_publication(runtime, token, expected, desired_path, config, generation,
                             check_desired)

    with publication_lock():
        require_owner(candidate_bytes)
        attempted_manifest = attempted_desired = False
        try:
            if failure is not None:
                raise failure
            loaded = {zone[0]: Path(zone[1]).name for zone in zones}
            if activate_pending:
                for name in manifest['pending'].keys() & loaded.keys():
                    if manifest['pending'][name]['object'] == loaded[name]:
                        manifest['lists'][name] = manifest['pending'].pop(name)
            now = int(time.time())
            last_loaded = {zone[0]: Path(zone[1]).name for zone in _lua_zones(previous)}
            for name, entry in manifest['lists'].items():
                if name in loaded and entry.get('object') == loaded[name]:
                    if (not entry.get('loaded_at') or entry.get('process_epoch') != epoch
                            or last_loaded.get(name) != loaded[name]):
                        entry['loaded_at'] = now
                    entry['process_epoch'] = epoch
                else:
                    entry.pop('process_epoch', None)
            if incomplete:
                # Leave the resolver marked unverified so the worker loads the rest.
                manifest.pop('process_epoch', None)
            else:
                manifest['process_epoch'] = epoch
            attempted_manifest = True
            _write_json(manifest_path, manifest)
            if configure:
                attempted_desired = True
                _save_desired(desired_path, config)
        except (FilteringError, OSError, ValueError) as error:
            failure = error
            try:
                if attempted_manifest:
                    _restore_file(manifest_path, old_manifest)
                if attempted_desired:
                    _restore_file(desired_path, old_desired)
                _atomic_write(lua_include, previous_bytes, 0o644)
            except (FilteringError, OSError, ValueError) as restore_error:
                raise _restore_failed(restore_error) from restore_error
        # An incomplete witness cannot retire the rollback journal or its zone files.
        if failure is None and not (incomplete and interrupted):
            try:
                publication.unlink()
                _prune_store(store, manifest)
                _prune_zones(runtime, {Path(zone[1]).name for zone in zones})
            except (OSError, FilteringError) as error:
                logging.warning('DNS filtering: publication cleanup failed: %s',
                                _safe_error_text(error))
    if failure is None:
        return zones
    try:
        _reload_and_verify(_lua_zones(previous), possible, dump, flush_cache=True)
    except ConfigurationChangedError:
        # The journal stays; the configuration apply restores from it.
        raise
    except (FilteringError, OSError, ValueError) as restore_error:
        raise _restore_failed(restore_error) from restore_error
    with publication_lock():
        require_owner(previous_bytes)
        if not interrupted:
            publication.unlink()
    raise failure


def _restore_failed(error):
    return FilteringError('RPZ activation failed and restoration could not be verified: '
                          f'{_safe_error_text(error)}')


def _require_publication(runtime, token, expected, desired_path, config, generation,
                         check_desired):
    """Refuse to commit or restore once another writer replaced this publication."""
    barrier = _read_apply_barrier()
    if barrier and barrier['pid'] != os.getpid():
        raise ConfigurationChangedError('DNS configuration apply is in progress')
    if check_desired:
        _require_current(desired_path, config, generation)
    journal = _publication_state(runtime)
    if (journal is None or journal.get('token') != token
            or _optional_file(Path(runtime) / 'recursor.conf.lua') != expected):
        raise ConfigurationChangedError('A newer DNS filtering publication replaced this one')


def update_list(name, config, store=STORE_DIR, fetch=fetch_url,
                desired_path=None, generation=None, now=None):
    if name not in config.get('list', {}):
        raise FilteringError(f'DNS filtering list {name!r} is not configured')
    settings = config['list'][name]
    if settings.get('disable'):
        raise FilteringError(f'DNS filtering list {name!r} is disabled')
    max_bytes = settings['max_size'] * 1024 * 1024
    manifest = _load_manifest(Path(store) / 'manifest.json')
    current = manifest['lists'].get(name, {})
    matches = _eligible(current, settings)
    deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT

    def retrieve(etag=None, last_modified=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FilteringError('Feed download and parsing deadline exceeded')
        return _fetch_and_parse(settings['url'], max_bytes, etag, last_modified, fetch, remaining)

    result, parsed = retrieve(current.get('etag') if matches else None,
                              current.get('last_modified') if matches else None)
    if result['status'] == 304:
        with publication_lock():
            _require_current(desired_path, config, generation)
            manifest = _load_manifest(Path(store) / 'manifest.json')
            current = manifest['lists'].get(name, {})
            if matches and _eligible(current, settings):
                try:
                    _accepted_artifact(store, current)
                except (OSError, FilteringError):
                    logging.warning('DNS filtering %s: refreshing without cache validators', name)
                else:
                    attempt = _attempt_metadata(now)
                    current.update(attempt, last_success_at=attempt['last_attempt_at'],
                                   last_error=None, consecutive_failures=0, retry_after=None)
                    _write_json(Path(store) / 'manifest.json', manifest)
                    return {'status': 'unchanged', 'rule_count': current['rule_count']}
        result, parsed = retrieve()
        if result['status'] == 304:
            raise FilteringError('Feed returned 304 without an accepted local copy')
    if not isinstance(parsed, dict) or not isinstance(parsed.get('origin'), str):
        raise FilteringError('Feed helper did not return a validated zone')
    if (type(result.get('download_bytes')) is not int
            or not 0 < result['download_bytes'] <= max_bytes
            or not isinstance(result.get('body_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', result['body_sha256'])):
        raise FilteringError('Feed exceeds the configured download limit')
    rules = parsed.get('rules')
    if (not isinstance(rules, list) or not 0 < len(rules) <= MAX_RULES_PER_LIST
            or parsed.get('rule_count') != len(rules)
            or type(parsed.get('skipped_records')) is not int
            or parsed['skipped_records'] < 0
            or type(parsed.get('serial')) is not int or not 0 <= parsed['serial'] <= 0xffffffff
            or not all(_valid_policy_domain(rule) for rule in rules)
            or any(previous >= current for previous, current in pairwise(rules))):
        raise FilteringError('Feed helper returned invalid policy owners')
    if parsed['skipped_records']:
        logging.warning('DNS filtering feed %s ignored %d unsupported RPZ record(s)',
                        name, parsed['skipped_records'])
    changed = _store_feed(name, config, result, parsed, store, desired_path, generation, now)
    return {'status': 'accepted' if changed else 'unchanged', 'rule_count': parsed['rule_count'],
            'serial': parsed['serial']}


def _valid_policy_domain(rule):
    try:
        return _policy_domain(rule) == rule
    except FilteringError:
        return False


def ensure_include(runtime=RUNTIME_DIR):
    with publication_lock():
        with _directory_fd(runtime, create=True, mode=0o755):
            include = Path(runtime) / 'recursor.conf.lua'
            if _optional_file(include) is None:
                _atomic_write(include, _EMPTY_LUA, 0o644)


@contextmanager
def boot_policy(config, store=STORE_DIR, runtime=RUNTIME_DIR):
    """Stage policies for startup without losing the rollback baseline."""
    runtime = Path(runtime)
    include = runtime / 'recursor.conf.lua'
    publication = runtime / 'publication.json'
    with publication_lock():
        previous = _optional_file(include)
        try:
            manifest = _recover_manifest(Path(store) / 'manifest.json')
        except (OSError, FilteringError) as error:
            logging.warning('DNS filtering: boot cache unavailable: %s', _safe_error_text(error))
            manifest = _empty_manifest()
        zones = _managed_zones(config, manifest, runtime, store, publish=False)
        local = [zone for zone in zones if zone[0] in ('vyos-allow', 'vyos-block')]
        if len(local) < len(zones) and _available_memory() < _activation_memory_required(
                '', zones, initial_load=True):
            zones = local
            logging.warning('DNS filtering: feed policies deferred at boot due to memory headroom')
        lua = render_lua(zones)
        candidate = lua.encode('ascii')
        journaled = candidate != previous and _publication_state(runtime) is None
        if journaled:
            baseline = (previous or _EMPTY_LUA).decode('ascii')
            _write_json(publication, {
                'previous': baseline,
                'policies': sorted(_policy_names(baseline) | _policy_names(lua)),
            })
        try:
            _write_include(include, candidate, previous)
        except IncludeRestoreError:
            raise
        except (FilteringError, OSError):
            if journaled:
                publication.unlink()
            raise
    started = False
    try:
        yield
        started = True
    finally:
        if not started:
            with publication_lock():
                _restore_file(include, previous, 0o644)
                if journaled:
                    publication.unlink()


def restore_journaled_policy(runtime=RUNTIME_DIR, dump=_zone_dump):
    """Reload the journaled baseline after a failed apply left a staged include live."""
    runtime = Path(runtime)
    with publication_lock():
        journal = _publication_state(runtime)
        if journal is None:
            return False
        previous = journal['previous']
        _atomic_write(runtime / 'recursor.conf.lua', previous.encode('ascii'), 0o644)
        possible = set(journal['policies']) | _policy_names(previous)
    # The journal stays until a later publication verifies the desired policy.
    _reload_and_verify(_lua_zones(previous), possible, dump, flush_cache=True)
    return True


def defer_boot_verification(config, runtime=RUNTIME_DIR):
    """Preserve boot configuration for retry without claiming policies loaded."""
    runtime = Path(runtime)
    with publication_lock():
        lua = (_optional_file(runtime / 'recursor.conf.lua') or _EMPTY_LUA).decode('ascii')
        if not _publication_state(runtime):
            _write_json(runtime / 'publication.json', {
                'previous': _EMPTY_LUA.decode('ascii'), 'policies': sorted(_policy_names(lua)),
            })
        _write_json(runtime / 'desired.json', _desired_snapshot(config, uuid4().hex))


def prepare(config, store=STORE_DIR, runtime=RUNTIME_DIR, publish=True):
    normalized = normalize_filtering(config)
    runtime = Path(runtime)
    ensure_include(runtime)
    with publication_lock():
        _write_json(runtime / 'desired.json', _desired_snapshot(normalized, uuid4().hex))
        if publish:
            manifest = _recover_manifest(Path(store) / 'manifest.json')
            return _managed_zones(normalized, manifest, runtime, store)
        return []


def _manual_queue(runtime, generation):
    raw = _optional_file(Path(runtime) / 'manual-update.json', 4096)
    if raw is None:
        return []
    try:
        request = json.loads(raw)
        names = request['names']
        if (not isinstance(names, list) or len(names) > MAX_LISTS
                or any(not isinstance(name, str) or not _SAFE_ID.fullmatch(name) for name in names)):
            raise ValueError
        return names if request.get('generation') == generation else []
    except (KeyError, TypeError, ValueError) as error:
        raise FilteringError('DNS filtering update queue is corrupt') from error


def _save_queue(runtime, generation, names):
    path = Path(runtime) / 'manual-update.json'
    if names:
        _write_json(path, {'generation': generation, 'names': names})
    else:
        path.unlink(missing_ok=True)


def _in_flight(runtime):
    raw = _optional_file(Path(runtime) / 'in-flight.json', 4096)
    if raw is None:
        return None
    try:
        item = json.loads(raw)
        if (type(item['pid']) is not int or item['pid'] <= 0
                or not isinstance(item['name'], str) or not _SAFE_ID.fullmatch(item['name'])
                or not isinstance(item['start_time'], str)
                or not item['start_time'].isdigit()
                or 'generation' not in item):
            raise ValueError
    except (KeyError, RecursionError, TypeError, ValueError) as error:
        raise FilteringError('DNS filtering in-progress state is corrupt') from error
    try:
        return item if _process_start_time(item['pid']) == item['start_time'] else None
    except FileNotFoundError:
        return None


def queue_update(name, runtime=RUNTIME_DIR):
    if not _SAFE_ID.fullmatch(name):
        raise FilteringError('Invalid DNS filtering list name')
    runtime = Path(runtime)
    with publication_lock():
        config, generation = _read_snapshot(runtime / 'desired.json')
        if not config or name not in config['list']:
            raise FilteringError(f'DNS filtering list {name!r} is not configured')
        if config['list'][name]['disable']:
            raise FilteringError(f'DNS filtering list {name!r} is disabled')
        item = _in_flight(runtime)
        if item and item['name'] == name and item['generation'] == generation:
            return 'running'
        names = _manual_queue(runtime, generation)
        if name in names:
            return 'already queued'
        if len(names) >= MAX_LISTS:
            raise FilteringError('DNS filtering update queue is full')
        _save_queue(runtime, generation, names + [name])
        return 'queued'


def _record_failure(name, error, url_hash=None, store=STORE_DIR, desired_path=None,
                    expected_config=None, generation=None, now=None, activation=False):
    with publication_lock():
        try:
            _require_current(desired_path, expected_config, generation)
        except ConfigurationChangedError:
            return
        manifest = _load_manifest(Path(store) / 'manifest.json')
        entry = manifest['lists'].get(name, {})
        if url_hash is not None and entry.get('url_hash') != url_hash:
            entry = {'url_hash': url_hash}
        failures = min(entry.get('consecutive_failures', 0) + 1, 1000)
        attempt = _attempt_metadata(now)
        detail = _record_worker_error(error)
        if activation:
            detail['code'] = 'activation-failed'
            manifest['pending'].pop(name, None)
        entry.update(attempt, last_error={**detail, 'at': attempt['last_attempt_at']},
                     consecutive_failures=failures,
                     retry_after=error.retry_after if isinstance(error, FeedHTTPError) else None)
        manifest['lists'][name] = entry
        _write_json(Path(store) / 'manifest.json', manifest)
        if activation:
            _prune_store(store, manifest)


def _desired_snapshot(config, generation):
    return {
        **config,
        '_generation': generation,
        '_schema_version': DESIRED_CONFIG_VERSION,
    }


def _fit_legacy_aggregate_limit(config):
    limits = {name: settings['max_size'] for name, settings in config['list'].items()}
    total = sum(limits.values())
    if total <= MAX_TOTAL_DOWNLOAD_MIB:
        return config, False

    available = MAX_TOTAL_DOWNLOAD_MIB - len(limits)
    weight_total = total - len(limits)
    fitted = {name: 1 + (limit - 1) * available // weight_total
              for name, limit in limits.items()}
    remaining = MAX_TOTAL_DOWNLOAD_MIB - sum(fitted.values())
    order = sorted(
        limits,
        key=lambda name: (-((limits[name] - 1) * available % weight_total), name),
    )
    for name in order:
        if not remaining:
            break
        if fitted[name] < limits[name]:
            fitted[name] += 1
            remaining -= 1

    lists = {}
    for name, settings in config['list'].items():
        lists[name] = {**settings, 'max_size': fitted[name]}
        if fitted[name] < limits[name]:
            lists[name]['_pre_migration_max_size'] = limits[name]
    return {**config, 'list': lists}, True


def _read_snapshot(path=DESIRED_CONFIG, migrate=False):
    raw = _optional_file(path, MAX_DESIRED_BYTES)
    if raw is None:
        return None, None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        generation = data.get('_generation')
        if generation is not None and not (isinstance(generation, str)
                                           and re.fullmatch(r'[0-9a-f]{32}', generation)):
            raise ValueError
        version = data.get('_schema_version')
        if version is None:
            config = normalize_filtering(data, enforce_aggregate_limit=False)
            config, limits_changed = _fit_legacy_aggregate_limit(config)
            if migrate:
                generation = generation or uuid4().hex
                _write_json(path, _desired_snapshot(config, generation))
                if limits_changed:
                    logging.warning(
                        'DNS filtering: migrated legacy feed limits to fit the %s MiB '
                        'aggregate download limit', MAX_TOTAL_DOWNLOAD_MIB)
        elif type(version) is int and version == DESIRED_CONFIG_VERSION:
            config = normalize_filtering(data)
        else:
            raise ValueError
    except (RecursionError, ValueError) as error:
        raise FilteringError('DNS filtering desired configuration is unreadable') from error
    return config, generation


def _read_desired(path=DESIRED_CONFIG):
    return _read_snapshot(path)[0]


def _save_desired(path, config):
    if any(config.values()):
        _write_json(path, _desired_snapshot(config, uuid4().hex))
    else:
        Path(path).unlink(missing_ok=True)


def _refresh_due(name, settings, entry, now, monotonic, boot_id, manual=False):
    if entry.get('url_hash') != _url_hash(settings) or not entry.get('last_attempt_at'):
        return 0
    if manual:
        delay = 60
    elif entry.get('last_error'):
        delay = retry_delay(entry.get('consecutive_failures', 0), entry.get('retry_after'),
                            settings['update_interval'])
    else:
        seed = hashlib.sha256(f"{name}:{entry['last_attempt_at']}".encode()).digest()
        delay = settings['update_interval'] * 3600 + int.from_bytes(seed[:2], 'big') % 61
    attempt = entry.get('attempt_monotonic')
    if (entry.get('attempt_boot_id') == boot_id and type(attempt) is int
            and 0 <= attempt <= monotonic):
        return now + delay - (monotonic - attempt)
    if entry['last_attempt_at'] > now:
        return now
    return entry['last_attempt_at'] + delay


def run_worker(store=STORE_DIR, runtime=RUNTIME_DIR, fetch=fetch_url,
               dump=_zone_dump, now=None):
    runtime = Path(runtime)
    desired_path = runtime / 'desired.json'
    in_flight = runtime / 'in-flight.json'
    current = int(time.time() if now is None else now)
    with publication_lock():
        config, generation = _read_snapshot(desired_path, migrate=True)
        if not config or not any(config.values()):
            return {'status': 'unconfigured'}
        try:
            _require_current(desired_path, config, generation)
        except ConfigurationChangedError:
            return {'status': 'apply-in-progress'}
        if _in_flight(runtime):
            return {'status': 'running'}
        epoch = _process_epoch()
        if epoch is None:
            return {'status': 'resolver-unavailable'}
        manifest = _recover_manifest(Path(store) / 'manifest.json')
        _prune_ineligible(manifest, config, generation)
        recovering = (_publication_state(runtime) is not None
                      or manifest.get('process_epoch') != epoch)
        pending = bool(manifest['pending'])
        failures, retry_at = _recovery_backoff(runtime, generation)
        if recovering and time.monotonic() < retry_at:
            return {'status': 'recovery-deferred'}
        if recovering:
            name = None
        elif pending:
            name = next(iter(manifest['pending']))
        else:
            manual = _manual_queue(runtime, generation)
            boot_id = _boot_id()
            monotonic = int(time.monotonic())
            due = {}
            for list_id, settings in config['list'].items():
                if not settings['disable']:
                    entry = manifest['lists'].get(list_id, {})
                    due[list_id] = _refresh_due(list_id, settings, entry, current, monotonic,
                                                boot_id, manual=list_id in manual)
            ready = [list_id for list_id, at in due.items() if at <= current]
            if not ready:
                return {'status': 'idle'}
            name = min(ready, key=lambda list_id: (due[list_id], list_id))
            if name in manual:
                _save_queue(runtime, generation, [item for item in manual if item != name])
        if name is not None:
            pid = os.getpid()
            _write_json(in_flight, {'name': name, 'generation': generation, 'pid': pid,
                                    'start_time': _process_start_time(pid)})

    stage = 'recovery' if recovering else 'activation' if pending else 'download'
    try:
        if recovering:
            reconcile(config, store, runtime, dump, generation=generation)
            (runtime / 'recovery.json').unlink(missing_ok=True)
            return {'status': 'reconciled'}
        if not pending:
            result = update_list(name, config, store, fetch, desired_path=desired_path,
                                 generation=generation, now=current)
            if result['status'] != 'accepted':
                return {'status': result['status'], 'name': name}
            stage = 'activation'
        zones = reconcile(config, store, runtime, dump, activate_pending=True,
                          generation=generation)
        return {'status': 'active', 'name': name, 'zones': len(zones)}
    except ConfigurationChangedError:
        return {'status': 'superseded', 'name': name}
    except (OSError, ValueError) as error:
        if stage == 'recovery':
            with publication_lock():
                _write_json(runtime / 'recovery.json', {
                    'generation': generation, 'failures': min(failures + 1, 1000),
                    'at': time.monotonic()})
        if name is not None:
            _record_failure(name, error, _url_hash(config['list'][name]), store,
                            desired_path, config, generation, current, activation=stage == 'activation')
        return {'status': 'failed' if stage == 'download' else f'{stage}-failed',
                'name': name, 'error': _record_worker_error(error)}
    finally:
        if name is not None:
            with publication_lock():
                in_flight.unlink(missing_ok=True)


def _recovery_backoff(runtime, generation):
    """Return failed recoveries for this generation and when the next may start."""
    try:
        state = json.loads(_optional_file(Path(runtime) / 'recovery.json', 4096) or b'null')
        if (state is not None and state['generation'] == generation
                and type(state['failures']) is int and type(state['at']) in (int, float)):
            return state['failures'], state['at'] + retry_delay(state['failures'])
    except (KeyError, RecursionError, TypeError, ValueError):
        logging.warning('DNS filtering: ignoring unreadable recovery back-off state')
    return 0, 0


def _record_worker_error(error):
    return {'code': type(error).__name__,
            'message': _safe_error_text(error)}


def retry_delay(failures, retry_after=None, interval_hours=8):
    ceiling = interval_hours * 3600
    if retry_after is not None:
        try:
            candidate = max(0, min(int(retry_after), ceiling))
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None:
            return max(60, candidate)
    index = min(max(int(failures) - 1, 0), len(_RETRY_DELAYS) - 1)
    return min(_RETRY_DELAYS[index], ceiling)


if __name__ == '__main__':
    _feed_helper()
