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
# You should have received a copy of the GNU Lesser General Public License
# along with this library.  If not, see <http://www.gnu.org/licenses/>.


# pylint: disable=line-too-long,raise-missing-from,invalid-name
# pylint: disable=wildcard-import,unused-wildcard-import
# pylint: disable=broad-exception-caught

import asyncio
import hmac
import inspect
import json
import copy
import logging
import os
import traceback
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Union
from typing import Callable
from typing import TYPE_CHECKING
from typing import Optional

from fastapi import Depends
from fastapi import Query
from fastapi import Request
from fastapi import Response
from fastapi import Header
from fastapi import HTTPException
from fastapi import APIRouter
from fastapi import BackgroundTasks
from fastapi.routing import APIRoute
from fastapi.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.formparsers import FormParser
from starlette.formparsers import MultiPartParser
from starlette.formparsers import MultiPartException
from multipart.multipart import parse_options_header

from vyos.config import Config
from vyos.configtree import ConfigTree
from vyos.configdiff import get_config_diff
from vyos.configsession import ConfigSessionError

from ..background import BackgroundOpManager
from ..background import BackgroundOpError
from ..session import SessionState
from .models import success
from .models import error
from .models import responses
from .models import ApiModel
from .models import ConfigureModel
from .models import ConfirmModel
from .models import ConfigureListModel
from .models import ConfigSectionModel
from .models import ConfigSectionListModel
from .models import ConfigSectionTreeModel
from .models import BaseConfigSectionTreeModel
from .models import BaseConfigureModel
from .models import BaseConfigSectionModel
from .models import RetrieveModel
from .models import ConfigFileModel
from .models import ImageModel
from .models import ContainerImageModel
from .models import GenerateModel
from .models import ShowModel
from .models import RebootModel
from .models import ResetModel
from .models import ReconnectModel
from .models import RenewModel
from .models import ImportPkiModel
from .models import PingModel
from .models import PoweroffModel
from .models import TracerouteModel
from .libs.token_auth import generate_token
from .libs.token_auth import verify_oidc_token
from .libs.token_auth import verify_token


if TYPE_CHECKING:
    from fastapi import FastAPI


LOG = logging.getLogger('http_api.routers')

lock = Lock()

asynclock = asyncio.Lock()

def check_auth(key_list, key):
    if not key_list or not key:
        return None
    key_bytes = key.encode('utf-8', 'surrogatepass')
    key_id = None
    # Constant-time comparison; iterate over all keys without early exit
    for k in key_list:
        if hmac.compare_digest(k['key'].encode('utf-8'), key_bytes):
            key_id = k['id']
    return key_id


def auth_required(
    data: ApiModel,
    x_api_key: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_client_verify: Optional[str] = Header(None),
):
    session = SessionState()
    # mTLS: client certificate verified by nginx against configured CA
    if x_client_verify == 'SUCCESS':
        session.id = 'mtls-client'
        return

    if authorization:
        scheme, _, token = authorization.partition(' ')
        if scheme.lower() == 'bearer' and token:
            key_id = verify_token(token)
            if key_id:
                session.id = key_id
                return
            # Try OIDC token validation
            oidc_sub = verify_oidc_token(token)
            if oidc_sub:
                session.id = f'oidc:{oidc_sub}'
                return
            raise HTTPException(status_code=401, detail='Invalid or expired token')

    key = data.key or x_api_key
    api_keys = session.keys
    key_id = check_auth(api_keys, key)
    if not key_id:
        raise HTTPException(status_code=401, detail='Valid API key is required')
    session.id = key_id


# Starlette 1.5+ takes field limits in FormParser; older releases take only the stream
FORM_PARSER_LIMITS = 'max_fields' in inspect.signature(FormParser).parameters


# override Request and APIRoute classes in order to convert form request to json;
# do all explicit validation here, for backwards compatibility of error messages;
# the explicit validation may be dropped, if desired, in favor of native
# validation by FastAPI/Pydantic, as is used for application/json requests
class MultipartRequest(Request):
    """Override Request class to convert form request to json"""

    # pylint: disable=attribute-defined-outside-init
    # pylint: disable=too-many-branches,too-many-statements

    _form_err = ()

    @property
    def form_err(self):
        return self._form_err

    @form_err.setter
    def form_err(self, val):
        if not self._form_err:
            self._form_err = val

    @property
    def orig_headers(self):
        self._orig_headers = super().headers
        return self._orig_headers

    @property
    def headers(self):
        self._headers = super().headers.mutablecopy()
        self._headers['content-type'] = 'application/json'
        return self._headers

    async def _get_form(
        self, *, max_files: int | float = 1000, max_fields: int | float = 1000, **kwargs
    ) -> FormData:
        # kwargs: options added by newer Starlette versions (e.g. max_part_size),
        # passed through to the parser
        if self._form is None:
            assert (
                parse_options_header is not None
            ), 'The `python-multipart` library must be installed to use form parsing.'
            content_type_header = self.orig_headers.get('Content-Type')
            content_type: bytes
            content_type, _ = parse_options_header(content_type_header)
            if content_type == b'multipart/form-data':
                try:
                    multipart_parser = MultiPartParser(
                        self.orig_headers,
                        self.stream(),
                        max_files=max_files,
                        max_fields=max_fields,
                        **kwargs,
                    )
                    self._form = await multipart_parser.parse()
                except MultiPartException as exc:
                    if 'app' in self.scope:
                        raise HTTPException(status_code=400, detail=exc.message)
                    raise exc
            elif content_type == b'application/x-www-form-urlencoded':
                try:
                    limits = {}
                    if FORM_PARSER_LIMITS:
                        limits = {'max_fields': max_fields, **kwargs}
                    form_parser = FormParser(self.orig_headers, self.stream(), **limits)
                    self._form = await form_parser.parse()
                except MultiPartException as exc:
                    # newer Starlette limits the number and size of fields
                    if 'app' in self.scope:
                        raise HTTPException(status_code=400, detail=exc.message)
                    raise exc
            else:
                self._form = FormData()
        return self._form

    async def body(self) -> bytes:
        if not hasattr(self, '_body'):
            forms = {}
            merge = {}
            body = await super().body()
            self._body = body

            form_data = await self.form()
            if form_data:
                endpoint = self.url.path
                LOG.debug('processing form data')
                for k, v in form_data.multi_items():
                    forms[k] = v
                if endpoint == '/token':
                    if 'key' not in forms:
                        self.form_err = (401, 'Valid API key is required')
                        return self._body
                    merge = {'key': forms['key']}
                    new_body = json.dumps(merge).encode()
                    self._body = new_body
                    return self._body

                if 'data' not in forms:
                    self.form_err = (422, 'Non-empty data field is required')
                    return self._body
                try:
                    tmp = json.loads(forms['data'])
                except json.JSONDecodeError as e:
                    self.form_err = (400, f'Failed to parse JSON: {e}')
                    return self._body
                if isinstance(tmp, list):
                    merge['commands'] = tmp
                else:
                    merge = tmp

                if 'commands' in merge:
                    cmds = merge['commands']
                else:
                    cmds = copy.deepcopy(merge)
                    cmds = [cmds]

                for c in cmds:
                    if not isinstance(c, dict):
                        self.form_err = (
                            400,
                            f"Malformed command '{c}': any command must be JSON of dict",
                        )
                        return self._body
                    if 'op' not in c:
                        self.form_err = (
                            400,
                            f"Malformed command '{c}': missing 'op' field",
                        )
                    if endpoint not in (
                        '/config-file',
                        '/container-image',
                        '/image',
                        '/configure-section',
                        '/ping',
                        '/traceroute',
                    ):
                        if 'path' not in c:
                            self.form_err = (
                                400,
                                f"Malformed command '{c}': missing 'path' field",
                            )
                        elif not isinstance(c['path'], list):
                            self.form_err = (
                                400,
                                f"Malformed command '{c}': 'path' field must be a list",
                            )
                        elif not all(isinstance(el, str) for el in c['path']):
                            self.form_err = (
                                400,
                                f"Malformed command '{0}': 'path' field must be a list of strings",
                            )
                    if endpoint in ('/configure',):
                        if not c['path']:
                            self.form_err = (
                                400,
                                f"Malformed command '{c}': 'path' list must be non-empty",
                            )
                        if 'value' in c and not isinstance(c['value'], str):
                            self.form_err = (
                                400,
                                f"Malformed command '{c}': 'value' field must be a string",
                            )
                    if endpoint in ('/configure-section',):
                        if 'section' not in c and 'config' not in c:
                            self.form_err = (
                                400,
                                f"Malformed command '{c}': missing 'section' or 'config' field",
                            )

                if 'key' not in forms and 'key' not in merge:
                    self.form_err = (401, 'Valid API key is required')
                if 'key' in forms and 'key' not in merge:
                    merge['key'] = forms['key']

                new_body = json.dumps(merge)
                new_body = new_body.encode()
                self._body = new_body

        return self._body


class MultipartRoute(APIRoute):
    """Override APIRoute class to convert form request to json"""

    def get_route_handler(self) -> Callable:
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            request = MultipartRequest(request.scope, request.receive)
            try:
                response: Response = await original_route_handler(request)
            except HTTPException as e:
                return error(e.status_code, e.detail)
            except Exception as e:
                form_err = request.form_err
                if form_err:
                    return error(*form_err)
                raise e

            return response

        return custom_route_handler


router = APIRouter(
    route_class=MultipartRoute,
    responses={**responses},
    dependencies=[Depends(auth_required)],
)


self_ref_msg = 'Requested HTTP API server configuration change; commit will be called in the background'


# Global background-op manager used by the REST API to run long config commits after the response
background_op_manager = BackgroundOpManager()


def call_commit(s: SessionState):
    try:
        s.session.commit()
    except ConfigSessionError as e:
        s.session.discard()
        if s.debug:
            LOG.warning(f'ConfigSessionError:\n {traceback.format_exc()}')
        else:
            LOG.warning(f'ConfigSessionError: {e}')


def call_commit_confirm(s: SessionState):
    env = s.session.get_session_env()
    env['IN_COMMIT_CONFIRM'] = 't'
    env['COMMIT_CONFIRM_TIME'] = str(s.confirm_time)
    try:
        s.session.commit_confirm(minutes=s.confirm_time)
        s.session.commit()
    except ConfigSessionError as e:
        s.session.discard()
        if s.debug:
            LOG.warning(f'ConfigSessionError:\n {traceback.format_exc()}')
        else:
            LOG.warning(f'ConfigSessionError: {e}')
    finally:
        del env['IN_COMMIT_CONFIRM']
        del env['COMMIT_CONFIRM_TIME']


def run_commit(s: SessionState):
    try:
        out = s.session.commit()
        return out, None
    except Exception as e:
        return None, e


def run_commit_confirm(s: SessionState):
    env = s.session.get_session_env()
    env['IN_COMMIT_CONFIRM'] = 't'
    env['COMMIT_CONFIRM_TIME'] = str(s.confirm_time)
    try:
        s.session.commit_confirm(minutes=s.confirm_time)
        out = s.session.commit()
        return out, None
    except Exception as e:
        return None, e
    finally:
        del env['IN_COMMIT_CONFIRM']
        del env['COMMIT_CONFIRM_TIME']


def _execute_configure_op(
    data: Union[
        ConfirmModel,
        ConfigureModel,
        ConfigureListModel,
        ConfigSectionModel,
        ConfigSectionListModel,
        ConfigSectionTreeModel,
    ],
    background_tasks: BackgroundTasks | None = None,
):
    # pylint: disable=too-many-branches,too-many-locals,too-many-nested-blocks,too-many-statements
    # pylint: disable=consider-using-with

    # True when invoked by the background operation
    # runner (no FastAPI BackgroundTasks context passed in)
    is_background_job = background_tasks is None

    state = SessionState()
    session = state.session
    env = session.get_session_env()

    # A non-zero confirm_time will start commit-confirm timer on commit
    confirm_time = 0
    if isinstance(data, (ConfigureModel, ConfigureListModel, ConfigFileModel)):
        confirm_time = data.confirm_time

    # Allow users to pass just one command
    if not isinstance(data, (ConfigureListModel, ConfigSectionListModel)):
        data = [data]
    else:
        data = data.commands

    # We don't want multiple people/apps to be able to commit at once,
    # or modify the shared session while someone else is doing the same,
    # so the lock is really global
    lock.acquire()

    config = Config(session_env=env)

    status = 200
    msg = None
    error_msg = None
    try:
        for c in data:
            op = c.op
            op_error = ConfigSessionError(f"'{op}' is not a valid operation")

            if not isinstance(c, (ConfirmModel, BaseConfigSectionTreeModel)):
                path = c.path

            if isinstance(c, ConfirmModel):
                if op == 'confirm':
                    msg = session.confirm()
                else:
                    raise op_error

            elif isinstance(c, BaseConfigureModel):
                if c.value:
                    value = c.value
                else:
                    value = ''
                # For vyos.configsession calls that have no separate value arguments,
                # and for type checking too
                cfg_path = ' '.join(path + [value]).strip()

            elif isinstance(c, BaseConfigSectionModel):
                section = c.section

            elif isinstance(c, BaseConfigSectionTreeModel):
                mask_dict = c.mask
                config_dict = c.config

            if isinstance(c, BaseConfigureModel):
                if op == 'set':
                    session.set(path, value=value)
                elif op == 'delete':
                    if state.strict and not config.exists(cfg_path):
                        raise ConfigSessionError(
                            f'Cannot delete [{cfg_path}]: path/value does not exist'
                        )
                    session.delete(path, value=value)
                elif op == 'comment':
                    session.comment(path, value=value)
                else:
                    raise op_error

            elif isinstance(c, BaseConfigSectionModel):
                if op == 'set':
                    session.set_section(path, section)
                elif op == 'load':
                    session.load_section(path, section)
                else:
                    raise op_error

            elif isinstance(c, BaseConfigSectionTreeModel):
                if op == 'set':
                    session.set_section_tree(config_dict)
                elif op == 'load':
                    config_tree = config.get_config_tree()
                    session.load_section_tree(config_tree, mask_dict, config_dict)
                else:
                    raise op_error
        # end for

        config = Config(session_env=env)
        d = get_config_diff(config)

        state.confirm_time = confirm_time if confirm_time else 0

        if not d.is_node_changed(['service', 'https']):
            if confirm_time:
                out, err = run_commit_confirm(state)
                if err:
                    raise err
                msg = msg + out if msg else out
            else:
                out, err = run_commit(state)
                if err:
                    raise err
                msg = msg + out if msg else out
        else:
            if is_background_job:
                # If already running as a background job, commit synchronously here
                if confirm_time:
                    call_commit_confirm(state)
                else:
                    call_commit(state)
            else:
                # Otherwise schedule the commit to run after the HTTP response
                if confirm_time:
                    background_tasks.add_task(call_commit_confirm, state)
                else:
                    background_tasks.add_task(call_commit, state)

            out = self_ref_msg
            msg = msg + out if msg else out

        LOG.info(f"Configuration modified via HTTP API using key '{state.id}'")
    except ConfigSessionError as e:
        session.discard()
        status = 400
        if state.debug:
            LOG.critical(f'ConfigSessionError:\n {traceback.format_exc()}')
        error_msg = str(e)
    except Exception:
        session.discard()
        LOG.critical(traceback.format_exc())
        status = 500

        # Don't give the details away to the outer world
        error_msg = 'An internal error occurred. Check the logs for details.'
    finally:
        if 'IN_COMMIT_CONFIRM' in env:
            del env['IN_COMMIT_CONFIRM']
        lock.release()

    # Background jobs return raw success text or raise on failure;
    # the API wrapper formats HTTP responses and returns it
    if is_background_job:
        if status == 200:
            return msg
        else:
            raise RuntimeError(error_msg)

    if status != 200:
        return error(status, error_msg)

    return success(msg)


async def _configure_op(
    data: Union[
        ConfirmModel,
        ConfigureModel,
        ConfigureListModel,
        ConfigSectionModel,
        ConfigSectionListModel,
        ConfigSectionTreeModel,
    ],
    background_tasks: BackgroundTasks,
    in_background: bool = False,
):
    """
    API wrapper for configure operations.

    If `in_background=True`: enqueue the whole configure
    workflow and return an operation record immediately.
    Otherwise: run the configure workflow in a threadpool
    and return the normal API response.
    """

    if in_background:
        try:
            # Enqueue and return an operation handle that
            # can be polled via `/retrieve/background-operations`
            record = background_op_manager.enqueue(
                background_tasks,
                _execute_configure_op,
                data,
            )
        except BackgroundOpError as e:
            return error(500, str(e))

        return success({'operation': record.model_dump()})

    return await run_in_threadpool(
        _execute_configure_op,
        data,
        background_tasks=background_tasks,
    )


def create_path_import_pki_no_prompt(path):
    correct_paths = ['ca', 'certificate', 'key-pair']
    if path[1] not in correct_paths:
        return False
    path[3] = '--key-filename'
    path.insert(2, '--name')
    return ['--pki-type'] + path[1:]


@router.post('/configure')
async def configure_op(
    data: Union[ConfigureModel, ConfigureListModel, ConfirmModel],
    request: Request,
    background_tasks: BackgroundTasks,
    in_background: bool = Query(False),
):
    return await _configure_op(data, background_tasks, in_background)


@router.post('/configure-section')
async def configure_section_op(
    data: Union[ConfigSectionModel, ConfigSectionListModel, ConfigSectionTreeModel],
    request: Request,
    background_tasks: BackgroundTasks,
    in_background: bool = Query(False),
):
    return await _configure_op(data, background_tasks, in_background)


@router.post('/retrieve')
async def retrieve_op(data: RetrieveModel):
    state = SessionState()
    session = state.session
    env = session.get_session_env()
    config = Config(session_env=env)

    op = data.op
    path = ' '.join(data.path)

    try:
        if op == 'returnValue':
            res = config.return_value(path)
        elif op == 'returnValues':
            res = config.return_values(path)
        elif op == 'exists':
            res = config.exists(path)
        elif op == 'showConfig':
            config_format = 'json'
            if data.configFormat:
                config_format = data.configFormat

            res = session.show_config(path=data.path)
            if config_format == 'json':
                config_tree = ConfigTree(res)
                res = json.loads(config_tree.to_json())
            elif config_format == 'json_ast':
                config_tree = ConfigTree(res)
                res = json.loads(config_tree.to_json_ast())
            elif config_format == 'raw':
                pass
            else:
                return error(400, f"'{config_format}' is not a valid config format")
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/retrieve/background-operations')
async def retrieve_background_operations(
    op_id: str = Query(None),
):
    if op_id:
        # Return only that record
        record = background_op_manager.get_record(op_id)
        records = [record] if record else []
    else:
        # Return the full in-memory operation history (oldest first)
        records = background_op_manager.get_records()

    result = {
        'operations': [record.model_dump() for record in records],
    }

    return success(result)


config_file_tmp_dir = '/run/vyos-http-api'


def _load_or_merge(session, data: ConfigFileModel, path):
    match data.op:
        case 'load':
            session.migrate_and_load_config(path)
        case 'merge':
            session.merge_config(path, destructive=data.destructive)


@router.post('/config-file')
async def config_file_op(data: ConfigFileModel, background_tasks: BackgroundTasks):
    state = SessionState()
    session = state.session
    env = session.get_session_env()
    op = data.op
    msg = None

    # A non-zero confirm_time will start commit-confirm timer on commit
    confirm_time = data.confirm_time

    # Serialize config operations without blocking the event loop
    async with asynclock:
        try:
            if op == 'save':
                path = data.file or '/config/config.boot'
                msg = session.save_config(path)

            elif op in ('load', 'merge'):
                if data.file:
                    _load_or_merge(session, data, data.file)
                elif data.string:
                    # The config may contain secrets, so write it to a private
                    # temp file (0600, root-only dir) instead of a fixed /tmp path
                    os.makedirs(config_file_tmp_dir, mode=0o700, exist_ok=True)
                    with NamedTemporaryFile(
                        'w', prefix='config-', dir=config_file_tmp_dir
                    ) as f:
                        f.write(data.string)
                        f.flush()
                        _load_or_merge(session, data, f.name)
                else:
                    return error(400, 'Missing required field "file | string"')

                config = Config(session_env=env)
                d = get_config_diff(config)

                state.confirm_time = confirm_time if confirm_time else 0

                if not d.is_node_changed(['service', 'https']):
                    if confirm_time:
                        out, err = await run_in_threadpool(run_commit_confirm, state)
                    else:
                        out, err = await run_in_threadpool(run_commit, state)

                    if err:
                        raise err
                    msg = (msg or '') + (out or '')
                else:
                    if confirm_time:
                        background_tasks.add_task(call_commit_confirm, state)
                    else:
                        background_tasks.add_task(call_commit, state)
                    out = self_ref_msg
                    msg = (msg or '') + (out or '')
            elif op == 'confirm':
                msg = session.confirm()
            else:
                return error(400, f"'{op}' is not a valid operation")

        except ConfigSessionError as e:
            return error(400, str(e))
        except Exception:
            LOG.critical(traceback.format_exc())
            return error(500, 'An internal error occurred. Check the logs for details.')
        finally:
            if 'IN_COMMIT_CONFIRM' in env:
                del env['IN_COMMIT_CONFIRM']

    return success(msg)


@router.post('/image')
def image_op(data: ImageModel):
    state = SessionState()
    session = state.session

    op = data.op

    try:
        if op == 'add':
            res = session.install_image(data.url)
        elif op == 'delete':
            res = session.remove_image(data.name)
        elif op == 'show':
            res = session.show(['system', 'image'])
        elif op == 'set_default':
            res = session.set_default_image(data.name)
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/container-image')
def container_image_op(data: ContainerImageModel):
    state = SessionState()
    session = state.session

    op = data.op

    try:
        if op == 'add':
            if data.name:
                name = data.name
            else:
                return error(400, 'Missing required field "name"')
            res = session.add_container_image(name)
        elif op == 'delete':
            if data.name:
                name = data.name
            else:
                return error(400, 'Missing required field "name"')
            res = session.delete_container_image(name)
        elif op == 'show':
            res = session.show_container_image()
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/generate')
def generate_op(data: GenerateModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'generate':
            res = session.generate(path)
            session.commit()
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/show')
def show_op(data: ShowModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'show':
            res = session.show(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/reboot')
def reboot_op(data: RebootModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'reboot':
            res = session.reboot(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)

@router.post('/renew')
def renew_op(data: RenewModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'renew':
            res = session.renew(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)

@router.post('/reset')
def reset_op(data: ResetModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'reset':
            res = session.reset(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/reconnect')
def reconnect_op(data: ReconnectModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'reconnect':
            res = session.reconnect(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/import-pki')
def import_pki(data: ImportPkiModel):
    # pylint: disable=consider-using-with

    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    lock.acquire()

    try:
        if op == 'import-pki':
            # need to get rid or interactive mode for private key
            if len(path) == 5 and path[3] in ['key-file', 'private-key']:
                path_no_prompt = create_path_import_pki_no_prompt(path)
                if not path_no_prompt:
                    return error(400, f"Invalid command: {' '.join(path)}")
                if data.passphrase:
                    path_no_prompt += ['--passphrase', data.passphrase]
                res = session.import_pki_no_prompt(path_no_prompt)
            else:
                res = session.import_pki(path)
            if not res[0].isdigit():
                return error(400, res)
            # commit changes
            session.commit()
            res = res.split('. ')[0]
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')
    finally:
        lock.release()

    return success(res)


@router.post('/poweroff')
def poweroff_op(data: PoweroffModel):
    state = SessionState()
    session = state.session

    op = data.op
    path = data.path

    try:
        if op == 'poweroff':
            res = session.poweroff(path)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/ping')
def ping_op(data: PingModel):
    state = SessionState()
    session = state.session

    op = data.op
    host = data.host
    count = data.count
    vrf = data.vrf

    try:
        if op == 'ping':
            res = session.ping(host, count, vrf)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/traceroute')
def traceroute_op(data: TracerouteModel):
    state = SessionState()
    session = state.session

    op = data.op
    host = data.host
    vrf = data.vrf

    try:
        if op == 'traceroute':
            res = session.traceroute(host, vrf)
        else:
            return error(400, f"'{op}' is not a valid operation")
    except ConfigSessionError as e:
        return error(400, str(e))
    except Exception:
        LOG.critical(traceback.format_exc())
        return error(500, 'An internal error occurred. Check the logs for details.')

    return success(res)


@router.post('/token')
def token_op(data: ApiModel, x_api_key: Optional[str] = Header(None)):
    session = SessionState()
    key = data.key or x_api_key
    key_id = check_auth(session.keys, key)
    if not key_id:
        raise HTTPException(status_code=401, detail='Valid API key is required')
    return success(generate_token(key_id))

def rest_init(app: 'FastAPI'):
    if all(r in app.routes for r in router.routes):
        return
    app.include_router(router)


def rest_clear(app: 'FastAPI'):
    for r in router.routes:
        if r in app.routes:
            app.routes.remove(r)
