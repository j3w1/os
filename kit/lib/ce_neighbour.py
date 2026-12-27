"""The root-owned list identifies the external controller for logins and restart checks."""
from pathlib import Path
import re

LIST = Path('/etc/ce-dev/neighbour.json')


def neighbour():
    from ce_secrets import protected_json
    doc = protected_json(LIST, private=True)
    if (not isinstance(doc, dict) or set(doc) - {'restart_socket'} != {'unit', 'cgroup', 'units'}
            or not all(isinstance(doc[k], str) for k in ('unit', 'cgroup'))
            or not isinstance(doc['units'], list)):
        raise ValueError('Invalid neighbour list.')
    if 'restart_socket' in doc:
        path = doc['restart_socket']
        if (not isinstance(path, str) or not Path(path).is_absolute() or '..' in Path(path).parts
                or '\0' in path or len(path.encode()) > 107):
            raise ValueError('Invalid neighbour restart_socket path.')
    unit, units = doc['unit'], doc['units']
    prefix = unit.partition('-')[0]
    if not re.fullmatch('[a-z][a-z0-9]*', prefix) or prefix in {'ce', 'om', 'user', 'system'}:
        raise ValueError('Invalid neighbour service prefix.')
    service = prefix + r'-(?:[a-z0-9]+-)*'
    group = prefix + r'(?:-[a-z0-9]+)*\.slice'
    if (not re.fullmatch(service + r'controller\.service', unit)
            or not re.fullmatch(r'/(?:system\.slice|' + group + r')/(?:' + group + r'/)*'
                                + re.escape(unit), doc['cgroup'])
            or not all(isinstance(u, str) and re.fullmatch(service + r'[a-z0-9]+\.(?:service|socket|timer)', u)
                       for u in units)
            or len(set(units)) != len(units)
            or [u for u in units if u.endswith('-controller.service')] != [unit]
            or [u for u in units if u.endswith('-desk.service')] != [prefix + '-desk.service']):
        raise ValueError('Invalid neighbour list.')
    return doc


def listed(cgroup):
    try:
        return isinstance(cgroup, str) and cgroup.removeprefix('0::') == neighbour()['cgroup']
    except (OSError, ValueError, RecursionError):
        return False
