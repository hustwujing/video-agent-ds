"""Read-only verification of the two isolated Ark/BOSS acceptance runs. No network or retries."""
import argparse
import json
from pathlib import Path
import re


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path, limit):
    require(path.is_file() and not path.is_symlink(), 'missing regular evidence file')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, 'oversize evidence')
    return data.decode('utf-8')


def verify(root, role):
    image = role == 'image'
    amount = 10000 if image else 40000
    name, conversation, job, nonce = json.loads(read(root / (role + '-private'), 1024))
    require(re.fullmatch(r'xiaobai_claim_check_provider_delete_[a-z0-9]{10}', name)
            and re.fullmatch('[a-f0-9]{24}', nonce) and read(root / (role + '-sent'), 64) == nonce,
            'wrong fixture or submission marker')
    lines = read(root / (role + '-send.log'), 2_000_000).splitlines()
    require(1 <= len(lines) <= 700, 'unexpected evidence volume')
    rows = []
    previous = 0
    for line in lines:
        probe = line.startswith('PROBE ')
        row = json.loads(line.removeprefix('PROBE '))
        expected_probe = row['event'] in {
            'approval', 'frozen', 'media.claim', 'provider-POST', 'provider-GET', 'provider-reply',
            'execution', 'terminal', 'settled', 'verified', 'cleanup',
        }
        require(probe == expected_probe, 'wrong event source')
        if probe:
            require(row['role'] == role and previous <= row['elapsed'] <= 300, 'probe identity or clock')
            previous = row['elapsed']
        else:
            require(row.get('ts') and row.get('conversation_id', conversation) == conversation
                    and row.get('job_id', job) == job, 'mixed service evidence')
        if row['event'] == 'priority.cache_update_failed':
            require(not probe and row['error_type'] == 'RedisError', 'unexpected priority error')
        elif row['event'] == 'job.progress.unchanged':
            require(not image and row['stage'] == 'provider_waiting', 'unexpected wait')
        else:
            rows.append(row)
    sequence = [r['event'] for r in rows]
    polls = sequence.count('provider-GET')
    require(polls == 0 if image else 1 <= polls <= 47, 'unexpected query count')
    expected = ['object.put.start', 'object.put.end', 'turn.enqueued', 'turn.enqueued', 'approval.decided',
                'approval', 'job.enqueued', 'frozen', 'media.claim', 'job.phase', 'provider-POST',
                'provider-reply', 'media.direct.observed']
    expected += ['execution', 'media.claim', 'provider-GET', 'provider-reply', 'media.direct.observed'] * polls
    expected += ['job.phase', 'execution', 'media.claim', 'job.phase', 'job.result.prepared', 'artifact.prepared',
                 'turn.enqueued', 'media.direct.finishing', 'execution', 'terminal', 'settled',
                 'object.get.start', 'object.get.end', 'object.get.start', 'object.get.end', 'verified', 'cleanup']
    require(sequence == expected, 'incomplete, unexpected or repeated steps')

    def one(event):
        return rows[sequence.index(event)]

    require(one('approval.decided')['status'] == 'approved' and one('job.enqueued')['kind'] == 'run_generation'
            and one('frozen')['units'] == amount, 'missing approval, queue or freeze')
    phases = [r['stage'] for r in rows if r['event'] == 'job.phase']
    require(phases == ['provider_waiting_response' if image else 'provider_submitting',
                       'artifact_pending', 'publishing'], 'missing execution phases')
    observations = [r for r in rows if r['event'] == 'media.direct.observed']
    original = observations[0]['request_key']
    for index, row in enumerate(observations):
        require(original and row['job_id'] == job and row['conversation_id'] == conversation
                and row['request_key'] == original and row['attempt'] == '1' and row['route'] == 'ark-' + role
                and row['operation'] == ('query' if index else 'submit')
                and row['state'] == ('completed' if index == polls else 'accepted'), 'provider identity or state')
    require(all(r['http'] == 200 for r in rows if r['event'] == 'provider-reply'), 'provider HTTP failure')
    require([r['states'] for r in rows if r['event'] == 'execution'] ==
            [['accepted']] * polls + [['completed']] * 2, 'SQL attempt state')
    terminal = one('terminal')
    require(one('media.direct.finishing')['status'] == terminal['status'] == 'completed'
            and terminal['assets'] == 1 and terminal['available'] == 100000 - amount
            and terminal['frozen'] == 0, 'delivery or balance mismatch')
    settled = one('settled')
    require(settled['cost'] == 'pending' and settled['entries'] == [
        {'kind': 'grant', 'units': 100000}, {'kind': 'freeze', 'units': amount},
        {'kind': 'settle', 'units': amount}], 'ledger or cost mismatch')
    result = one('verified')
    stream, = result['streams']
    require(result['sent'] == 1 and result['polls'] == polls and result['bytes'] > 0
            and re.fullmatch('[a-f0-9]{64}', result['sha256']) and one('cleanup')['objects'] == 4,
            'artifact or cleanup evidence')
    require(one('artifact.prepared')['media_type'] == ('image/jpeg' if image else 'video/mp4')
            and stream['codec_name'] == ('mjpeg' if image else 'h264')
            and stream['width'] > 0 and stream['height'] > 0
            and (image or (int(stream['nb_frames']) > 1 and float(stream['duration']) > 0)), 'media type or stream')
    return dict(role=role, polls=polls, elapsed=terminal['elapsed'], size=result['bytes'], sha256=result['sha256'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-root', required=True, type=Path, help='Private acceptance directory')
    args = parser.parse_args()
    try:
        results = [verify(args.evidence_root, role) for role in ('image', 'video')]
    except (ValueError, TypeError, KeyError, OSError, RecursionError) as error:
        # Do not print raw lines or identifiers on malformed input.
        parser.exit(1, f'Invalid managed generation evidence ({type(error).__name__})\n')
    print(json.dumps(results))
