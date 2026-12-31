# Copyright (C) VyOS Inc.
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


import json  # noqa: I001
import logging

from types import ModuleType
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from vyos.config import Config
from vyos.config import ConfigDict
from vyos.configtree import ConfigTree
from vyos.configtree import DiffTree
from vyos.configtree import deep_copy as ct_deep_copy
from vyos.referencetree import ReferenceTree
from vyos.configsource import ConfigSourceTree
from vyos.dependentverify import removed_dependency_value_paths_of_kind
from vyos.dependentverify import dependent_value_paths_of_kind
from vyos.dependentverify import concatenate_vif

from vyos.utils.system import load_as_module
from vyos.defaults import directories
from vyos.base import Warning as Warn
from vyos import ConfigError

LOG = logging.getLogger(Path(__file__).stem)
handler = logging.StreamHandler()
formatter = logging.Formatter('(%(name)s): %(message)s')
handler.setFormatter(formatter)
LOG.addHandler(handler)

debug = False

_ = LOG.setLevel(logging.DEBUG) if debug else LOG.setLevel(logging.INFO)

# Dependency kinds checked on commit, with an optional rewrite of removed
# values into the form references use (e.g. vif 100 -> eth0.100)
RDEP_KINDS = {
    'interface': concatenate_vif,
    'vrf': None,
}

# Sentinel values that do not name a dependency at the given reference path.
RDEP_VALUE_EXCLUSIONS = {
    'interface': {('nat', 'static', 'rule', 'inbound-interface'): ['any']},
}


@dataclass
class ConfigDictCache:
    config_dict: ConfigDict = None
    args: list = field(default_factory=list)


@dataclass
class Component:
    module: ModuleType
    name: str
    rdep_error: list = field(default_factory=list)
    rdep_warning: list = field(default_factory=list)
    cache: ConfigDictCache = None


class ConfigManagerError(Exception):
    pass


class ConfigManager:
    # pylint: disable=attribute-defined-outside-init,too-many-instance-attributes
    def __init__(self, reference_tree: ReferenceTree = None, cache_config: bool = True):
        self.reference_tree = reference_tree or ReferenceTree()
        self.reference_tree_dict = json.loads(self.reference_tree.to_json())
        self.owner_dict = self.get_owner_dict()
        self.cache_config = cache_config

        self.config: Config = None
        self.running_config: ConfigTree = None
        self.session_config: ConfigTree = None
        self.stable_config = None
        self.diff_tree: DiffTree = None

        self.components = self.init_components()

    @staticmethod
    def init_components():
        # pylint: disable=raise-missing-from
        data_dir = directories['data']
        configd_include_file = Path(data_dir).joinpath('configd-include.json')
        config_scripts_dir = directories['conf_mode']
        try:
            include_str = Path(configd_include_file).read_text()
        except OSError as e:
            raise ConfigManagerError(e)
        try:
            include_list = json.loads(include_str)
        except json.JSONDecodeError as e:
            raise ConfigManagerError(e)

        components = {}
        for file in include_list:
            path = Path(config_scripts_dir).joinpath(file)
            if not path.exists():
                continue
            file_stem = Path(file).stem
            name = file_stem.replace('-', '_')

            module = load_as_module(name, path)

            components[file_stem] = Component(module, name)

        return components

    def set_config(self, config: Config):
        self.config = config

        if config is None:
            self.running_config = None
            self.session_config = None
            self.stable_config = None
            self.diff_tree = None
        else:
            self.running_config = config.get_config_tree(effective=True)
            self.session_config = config.get_config_tree()
            self.stable_config = ct_deep_copy(self.session_config)
            self.diff_tree = DiffTree(self.running_config, self.session_config)

        if self.cache_config:
            self.clear_cache()

        self.clear_rdep()

        if config is None:
            return

        self.init_rdep()

    def init_rdep(self):
        for kind, post_process in RDEP_KINDS.items():
            self.init_rdep_of_kind(kind, post_process)

    def init_rdep_of_kind(self, kind: str, post_process=None):
        # pylint: disable=too-many-locals,too-many-branches
        """
        Schema definition for reverse dependency alert:
        alertAttr = attribute alert
        {
            "error" | "warning"
        }

        Reverse dependencies are checked for the kinds in RDEP_KINDS.

        The reference tree utils return data of the form outlined below. In
        all cases, the input path is a reference tree path, and consequently
        may define a subtree of the config (due to intermediary tag node);
        thus the return values are lists of (tuples including) actual config
        paths.

        removed_dependency_value_paths: list[tuple[list(values), path]]
        are the values for each path defined by the XML paths of the given
        kind, which are to be removed in the current commit session.

        dependent_value_paths: dict[alert: list[tuple[list(values), path]]]
        are the (values, path) defined by all XML dependency annotations
        existing in the session tree, indexed by alert type.

        The dependent_value_paths are cross-referenced with the values
        scheduled for deletion in removed_dependency_value_paths, and
        the corresponding alert raised in the configmanager verify stage.
        """
        removed_dependency_value_paths = removed_dependency_value_paths_of_kind(
            kind, self.reference_tree, self.session_config, self.diff_tree
        )

        orig_value = {}
        if post_process is not None:
            removed_dependency_value_paths, orig_value = post_process(
                self.reference_tree, removed_dependency_value_paths
            )

        LOG.debug(f'removed_dependency_value_paths: {removed_dependency_value_paths}')

        if not removed_dependency_value_paths:
            return

        dependent_value_paths = dependent_value_paths_of_kind(
            kind,
            self.reference_tree,
            self.session_config,
            value_exclusions=RDEP_VALUE_EXCLUSIONS.get(kind),
        )

        LOG.debug(f'dependent_value_paths: {dependent_value_paths}')

        if not dependent_value_paths:
            return

        for vals, path in removed_dependency_value_paths:
            rpath = self.reference_tree.reference_path_from_config_path(path)
            owner = self.reference_tree.get_owner(rpath)
            if owner is None:
                LOG.error(f'Path {path} has no owner')
                continue
            component_name = Path(owner).stem
            component = self.components.get(component_name)
            LOG.debug(f'owner: {component_name}')

            errors = dependent_value_paths.get('error', [])
            rdep_err = component.rdep_error
            for dependent_vals, dependent_path in errors:
                for v in set(vals) & set(dependent_vals):
                    ov = orig_value.get(v, v)
                    path_str = ' '.join(path + [ov])
                    dpath_str = ' '.join(dependent_path)
                    rdep_err.append(
                        f'\nNode:\n "{path_str}"\nis required by:\n "{dpath_str}"\n'
                    )

            warnings = dependent_value_paths.get('warning', [])
            rdep_warn = component.rdep_warning
            for dependent_vals, dependent_path in warnings:
                for v in set(vals) & set(dependent_vals):
                    ov = orig_value.get(v, v)
                    path_str = ' '.join(path + [ov])
                    dpath_str = ' '.join(dependent_path)
                    rdep_warn.append(
                        f'removed node:\n "{path_str}"\nis referenced by:\n "{dpath_str}"\n'
                    )

    def clear_rdep(self):
        for component in self.components.values():
            component.rdep_error = []
            component.rdep_warning = []

    def clear_cache(self):
        for component in self.components.values():
            component.cache = None

    def get_owner_dict(self):
        """Get dict of (first occurrence) owner, path.

        Here and below we are using knowledge of the internal structure of
        the interface definitions: we only add the first instance of a path
        under ownership by owner; those under ['vrf', 'name'] are
        reconstructed under update_stable_config in the presence of argv.
        """

        def func(d, path, res):
            for k, v in d.items():
                if not 'node_data' in v:
                    continue
                subpath = path + [k]
                data = v.get('node_data', {})
                owner = data.get('owner')
                if owner is not None:
                    own = Path(owner.split()[0]).stem
                    res.setdefault(own, subpath)
                if isinstance(v, dict):
                    func(v, subpath, res)
            return res

        return func(self.reference_tree_dict, [], {})

    def modify_stable_config(self, path):
        """Modify auxiliary config"""
        if self.diff_tree.add.exists(path):
            # delete offending
            if self.stable_config.exists(path):
                self.stable_config.delete(path)
            # restore effective
            if self.running_config and self.running_config.exists(path):
                self.stable_config.clone_path(self.running_config, path)
                return
        if self.diff_tree.sub.exists(path):
            # restore effective
            if self.stable_config.exists(path):
                self.stable_config.delete(path)
            # condition always true in this case
            if self.running_config and self.running_config.exists(path):
                self.stable_config.clone_path(self.running_config, path)

    def update_stable_config(self, owner, tag_value, argv):
        """Called on error from vyos-configd: maintain an auxiliary
        configtree of effective values plus successful session commits.

        This mirrors the internal calculations on commit completion under
        any backend.

        The config of stable commits are thus available for, e.g.,
        frr_render.
        """
        tag_component = [tag_value] if tag_value else []
        path = self.owner_dict[owner] + tag_component

        # adjust for vrf, with embedded owner
        if len(argv) > 1:
            path = ['vrf', 'name', argv[1]] + path
            self.modify_stable_config(path)
            return

        # adjust for policy_route, with shared owner
        if owner == 'policy_route':
            route_path = ['policy', 'route', tag_value]
            if self.diff_tree.add.exists(route_path) or self.diff_tree.sub.exists(
                route_path
            ):
                self.modify_stable_config(route_path)

            route6_path = ['policy', 'route6', tag_value]
            if self.diff_tree.add.exists(route6_path) or self.diff_tree.sub.exists(
                route6_path
            ):
                self.modify_stable_config(route6_path)

            return

        self.modify_stable_config(path)

    def get_stable_config(self) -> Config:
        stable_config_source = ConfigSourceTree(self.running_config, self.stable_config)
        return Config(config_source=stable_config_source)

    #
    # Wrappers of config mode script canonical functions.
    # Notably, this allows global script specific cache (get_config) and
    # inter-script reverse verification (verify)
    #

    def get_config(self, script_name: str, args: list) -> ConfigDict:
        component = self.components[script_name]
        mod = component.module
        mod.argv = args

        config = self.config
        res = mod.get_config(config)

        if self.cache_config:
            component.cache = ConfigDictCache(res, args)

        return res

    def verify(self, script_name: str, config_dict: ConfigDict) -> None:
        component = self.components[script_name]
        mod = component.module

        if errors := component.rdep_error:
            raise ConfigError('\n'.join(errors))
        if warnings := component.rdep_warning:
            Warn('\n'.join(warnings))

        mod.verify(config_dict)

    def generate(self, script_name: str, config_dict: ConfigDict) -> None:
        component = self.components[script_name]
        mod = component.module

        mod.generate(config_dict)

    def apply(self, script_name: str, config_dict: ConfigDict) -> None:
        component = self.components[script_name]
        mod = component.module

        mod.apply(config_dict)

    #
    # Utility functions
    #

    def call_dependents(self, script_name: str) -> None:
        component = self.components[script_name]
        mod = component.module

        if hasattr(mod, 'call_dependents'):
            mod.call_dependents()
