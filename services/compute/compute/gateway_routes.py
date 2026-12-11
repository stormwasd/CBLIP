"""Deterministic initial assignment and strict persisted gateway ownership.

Each route is a dedicated Jupyter backend pinned to one EG process. A generic
load-balanced EG URL cannot provide this ownership guarantee.
"""
import hashlib
import re
from urllib.parse import urlsplit


class GatewayRouteError(ValueError):
    pass


def resolve(project, task_id, gateway_id=None):
    routes = [{'gateway_id': project['gateway_id'], 'backend_url': project['backend_url']},
              *project.get('additional_gateways', [])]
    identifiers = set()
    for route in routes:
        if set(route) != {'gateway_id', 'backend_url'}:
            raise GatewayRouteError('Invalid gateway route shape')
        identifier = route['gateway_id']
        url = urlsplit(route['backend_url'])
        if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', identifier)
                or identifier in identifiers or url.scheme not in {'http', 'https'} or not url.hostname
                or url.username or url.password or url.query or url.fragment):
            raise GatewayRouteError('Invalid or ambiguous gateway route')
        identifiers.add(identifier)
    if gateway_id is not None:
        route = next((r for r in routes if r['gateway_id'] == gateway_id), None)
        if route is None:
            raise GatewayRouteError('Persisted gateway is not configured; refuse reassignment')
    else:
        index = int.from_bytes(hashlib.sha256(task_id.encode()).digest()[:8], 'big') % len(routes)
        route = routes[index]
    return {**project, **route}
