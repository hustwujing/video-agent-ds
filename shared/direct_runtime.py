"""Host-only startup snapshots for direct generation. See deploy/providers/direct-runtime.md."""
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import stat
from time import monotonic
from types import MappingProxyType
from urllib.parse import urlsplit

from . import db
from .direct_storage import validate_storage
from .direct_media import DirectMediaAdapter, _BINDINGS
from .direct_media_http import HTTPS, validate_gateway_ipv4
from .media_capabilities import CANDIDATE_ROUTES
from .media_errors import Scope
from .media_reconciliation import direct_reader
from .media_routes import CANDIDATE_POLICIES, MediaRoute, RouteAccess, RouteRef, RouteRegistry
from .objects import ObjectStore
from .settings import DATA
from .storage_budget import require_data_path, require_shared_object_store, require_space
from .transfers import remaining


# File format bounds, including retained versions. These are not execution limits.
_MAX_ROUTES = 32
_MAX_BYTES = 256 * 1024
_MODELS = {name: model for (_, model), name in CANDIDATE_ROUTES.items()}
_ENDPOINTS = {
    'openai-image': ('openai-gateway', 'gateway', '/v1'),
    'ark-image': ('ark', 'cn-beijing', '/api/v3'),
    'ark-video': ('ark', 'cn-beijing', '/api/v3'),
    'happywan': ('dashscope', 'cn-beijing', '/api/v1'),
    'pixverse-v7': ('pixverse', 'cn', '/openapi/v2'),
}


def _check(valid):
    if not valid:
        raise ValueError('invalid direct media configuration')


def _unique(pairs):
    _check(len(pairs) == len(dict(pairs)))
    return dict(pairs)


def _private(info, *, directory):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    _check(kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def _read(name):
    # No user paths, symlinks, pipes, or partial unbounded reads.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        directory = os.open(DATA / 'config', flags | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        try:
            fd = os.open(name, flags, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as source:
            _private(os.fstat(directory), directory=True)
            info = os.fstat(fd)
            _private(info, directory=False)
            _check(info.st_nlink == 1 and 0 < info.st_size <= _MAX_BYTES)
            raw = source.read(_MAX_BYTES + 1)
            _check(len(raw) == info.st_size)
    finally:
        os.close(directory)
    doc = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    _check(type(doc) is dict and set(doc) == {'version', 'routes'}
           and type(doc['version']) is int and doc['version'] == 1)
    rows = doc['routes']
    _check(type(rows) is list and 1 <= len(rows) <= _MAX_ROUTES)
    return rows


def _route(row):
    _check(type(row) is dict and set(row) - {'provider'} == {'route_id', 'version', 'account_scope', 'price_version',
                                              'endpoint_ref', 'upstream_id', 'active'})
    name = row['route_id']
    ref = RouteRef(name, row['version'])
    _check(name in _ENDPOINTS and type(row['active']) is bool)
    default, region, _ = _ENDPOINTS[name]
    # A separately authorized deployment may share this exact wire protocol.
    # No other adapter, endpoint path, model mapping or capability is inferred.
    provider = row.get('provider', default)
    _check(type(provider) is str and re.fullmatch('[a-z][a-z0-9_-]{0,47}', provider))
    _check(name != 'pixverse-v7' or provider == default)
    route = MediaRoute(
        ref=ref, adapter=_BINDINGS[name][0], provider=provider, region=region, model=_MODELS[name],
        upstream_kind='deployment' if name == 'ark-video' else 'model', upstream_id=row['upstream_id'],
        account_scope=row['account_scope'], endpoint_ref=row['endpoint_ref'], price_version=row['price_version'],
        capability_version='v1', reconciliation=CANDIDATE_POLICIES[name])
    _check(len(route.account_scope) <= 96 and re.fullmatch('[0-9a-f]{64}', route.endpoint_ref))
    _check(not row['active'] or route.price_version != 'unpriced')
    DirectMediaAdapter(route, Scope('host', 'check', 'item', 'scope', 'check', 'request', ref.version))
    return route


def _registry(routes, active, access):
    _check(type(access) is tuple and len(access) <= _MAX_ROUTES)
    _check(all(type(entry) is RouteAccess and (not entry.allowed or entry.route.ref in active) for entry in access))
    bindings = tuple(routes.values())
    return RouteRegistry(routes=bindings, access=access, limit=_MAX_ROUTES,
                         adapters=tuple(dict.fromkeys(route.adapter for route in bindings)),
                         reconcilers=tuple(direct_reader(route) for route in bindings))


@dataclass(frozen=True, slots=True, repr=False)
class Catalog:
    routes: Mapping[RouteRef, MediaRoute]
    active_refs: frozenset[RouteRef]
    registry: RouteRegistry

    def with_access(self, access):
        """Apply trusted evidence to the current snapshot, never enable a retired route."""
        return replace(self, registry=_registry(self.routes, self.active_refs, access))


def load_catalog(*, access=()):
    """For trusted quote builders. Never opens the credential file."""
    stage = 'catalog_file'
    try:
        rows = _read('direct-catalog.json')
        if rows is None:
            return None
        routes = {}
        active = set()
        for number, row in enumerate(rows, 1):
            stage = f'catalog_row_{number}'
            route = _route(row)
            _check(route.ref not in routes)
            routes[route.ref] = route
            if row['active']:
                active.add(route.ref)
        stage = 'catalog_access'
        _check(len({(ref.route_id, routes[ref].provider) for ref in active}) == len(active))
        return Catalog(MappingProxyType(routes), frozenset(active), _registry(routes, active, access))
    except Exception as error:
        raise ValueError(f'direct media catalog rejected ({stage}, {type(error).__name__})') from None


def _dns(host):
    return (type(host) is str and len(host) <= 253 and '.' in host and host.rsplit('.', 1)[1].isalpha()
            and all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', p) for p in host.split('.')))


def endpoint_ref(root, hosts):
    """Provisioning fingerprint of a vetted HTTPS root and its exact artifact hosts."""
    return db.fingerprint(['direct-endpoint-v1', root, sorted(hosts)])


def binding_digest(route, secret, gateway_ipv4=None):
    """Provisioning check stored only in the worker file. Not an authorization credential."""
    binding = ['direct-runtime-v1', asdict(route), secret]
    if gateway_ipv4 is not None:
        binding.append(validate_gateway_ipv4(gateway_ipv4))
    return db.fingerprint(binding)


@dataclass(frozen=True, slots=True, repr=False)
class _Binding:
    root: str
    secret: str
    hosts: frozenset[str]
    gateway_ipv4: str | None


def _binding(route, row):
    name = route.ref.route_id
    root, secret, hosts = row['root'], row['secret'], row['allowed_hosts']
    gateway = row.get('gateway_ipv4')
    HTTPS(route, root, secret, monotonic() + 1, gateway_ipv4=gateway)  # Validate without IO.
    endpoint = urlsplit(root)
    _check(_dns(endpoint.hostname) and root == 'https://' + endpoint.hostname + _ENDPOINTS[name][2])
    _check(name != 'pixverse-v7' or endpoint.hostname == 'app-api.pixverseai.cn')
    _check(type(hosts) is list and len(hosts) <= 32 and all(_dns(h) for h in hosts))
    _check(len(hosts) == len(set(hosts)) and bool(hosts) == (name != 'openai-image'))
    _check(route.endpoint_ref == endpoint_ref(root, hosts))
    _check(row['binding'] == binding_digest(route, secret, gateway_ipv4=gateway))
    return _Binding(root, secret, frozenset(hosts), gateway)


@dataclass(frozen=True, slots=True, repr=False)
class Runtime(Catalog):
    _bindings: Mapping[RouteRef, _Binding]
    store: ObjectStore
    root: Path

    def resources(self, route, *, deadline):
        """Supply advance kwargs for one exact original route. No disk, network or authorization here."""
        _check(type(route) is MediaRoute and self.routes.get(route.ref) == route)
        binding = self._bindings[route.ref]
        transport = HTTPS(route, binding.root, binding.secret, deadline, gateway_ipv4=binding.gateway_ipv4)
        remaining(deadline)
        return dict(transport=transport, registry=self.registry, store=self.store, root=self.root,
                    allowed_hosts=binding.hosts, deadline=deadline)


def load_runtime(*, access=()):
    """Load once during worker startup outside SQL and the async request loop."""
    stage = 'runtime_file'
    try:
        rows = _read('direct-runtime.json')
        if rows is None:
            return None
        stage = 'runtime_catalog'
        catalog = load_catalog(access=access)
        _check(catalog is not None)
        bindings = {}
        for number, row in enumerate(rows, 1):
            stage = f'runtime_row_{number}'
            required = {'route_id', 'version', 'root', 'allowed_hosts', 'secret', 'binding'}
            _check(type(row) is dict and set(row) - {'gateway_ipv4'} == required)
            ref = RouteRef(row['route_id'], row['version'])
            _check(ref not in bindings and ref in catalog.routes)
            bindings[ref] = _binding(catalog.routes[ref], row)
        stage = 'runtime_coverage'
        _check(bindings.keys() == catalog.routes.keys())
    except Exception as error:
        raise ValueError(f'direct media runtime rejected ({stage}, {type(error).__name__})') from None
    require_shared_object_store()
    root = DATA.resolve(strict=True) / 'direct-work'
    require_data_path(root)
    root.mkdir(mode=0o700, exist_ok=True)
    _private(root.lstat(), directory=True)
    require_space(root)
    try:
        store = ObjectStore(retry_attempts=0)
        validate_storage(store)
    except Exception as error:
        raise RuntimeError(f'direct media storage rejected ({type(error).__name__})') from None
    _check(store.profile is None and not store.prefix and store.bucket == os.getenv('XIAOBAI_BOS_BUCKET'))
    return Runtime(catalog.routes, catalog.active_refs, catalog.registry, MappingProxyType(bindings), store, root)
