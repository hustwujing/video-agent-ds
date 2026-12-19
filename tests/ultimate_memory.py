"""Linux measurements shared by the two sides of the owned capacity run."""
from pathlib import Path


def pss_bytes(pid):
    try:
        with Path(f'/proc/{pid}/smaps_rollup').open() as stream:
            for line in stream:
                if line.startswith('Pss:'):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        # Exiting helpers can disappear between stat and smaps_rollup. Their
        # absence must not turn the surviving RSS measurement into zero.
        pass
    return None


def cgroup_location(membership, mount=Path('/sys/fs/cgroup')):
    unified = None
    for line in membership.splitlines():
        _, controllers, path = line.split(':', 2)
        if not path.startswith('/') or '..' in Path(path).parts:
            continue
        if 'memory' in controllers.split(','):
            return 1, mount/'memory'/path.lstrip('/')
        if controllers == '':
            unified = 2, mount/path.lstrip('/')
    if not unified:
        raise RuntimeError('Memory controller unavailable')
    return unified


def counters(path):
    values = {}
    with path.open() as stream:
        for line in stream:
            key, value = line.split()
            values[key] = int(value)
    return values


def cgroup_sample(location):
    version, directory = location
    stats = counters(directory/'memory.stat')
    if version == 1:
        return {'usage_bytes': int((directory/'memory.usage_in_bytes').read_text()),
                'cache_bytes': stats['total_cache'] if 'total_cache' in stats else stats['cache'],
                'anonymous_bytes': stats['total_rss'] if 'total_rss' in stats else stats['rss'],
                'limit_hits': int((directory/'memory.failcnt').read_text()),
                'oom_kills': counters(directory/'memory.oom_control')['oom_kill']}
    if version != 2:
        raise ValueError('Unknown memory controller version')
    events = counters(directory/'memory.events')
    return {'usage_bytes': int((directory/'memory.current').read_text()),
            'cache_bytes': stats['file'], 'anonymous_bytes': stats['anon'],
            'limit_hits': events['max'], 'oom_kills': events['oom_kill']}
