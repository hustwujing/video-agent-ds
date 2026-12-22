"""Generate every source byte locally, then verify an exact, owned BOSS inventory."""
import hashlib
import json
import os
import zipfile

from botocore.exceptions import ClientError

from material_export_acceptance import owned_snapshot, write_new
from shared import db, materials
from shared.material_export_delivery import private_export
from shared.objects import ObjectStore, digest

# Two pages are insufficient. A repeated slug must export only its latest version.
PACKAGES = (('blueprint', 'story'), ('character', 'hero'), ('squad', 'team'),
            ('shared', 'platform'), ('shared', 'shared_assets'), ('blueprint', 'dawn'),
            ('blueprint', 'story'))


def package(path, kind, slug, revision):
    files = {'中文目录/说明.txt': f'素材 {slug} 发布 {revision}'.encode(),
             'empty': b'', 'raw.bin': bytes(range(256)) * (60 + revision)}
    with zipfile.ZipFile(path, 'x') as archive:
        archive.writestr('library.json', json.dumps({'kind': kind, 'slug': slug}))
        for name, content in files.items():
            archive.writestr('files/' + name, content)
    return dict(kind=kind, slug=slug, entity_id=slug, title=f'导出 {slug} 第 {revision} 版',
                description='', tags=[], metadata={}, readiness='ready', preview_ref=None,
                file_index=[dict(path=name, size=len(content)) for name, content in files.items()],
                file_count=len(files), size_bytes=sum(map(len, files.values())))


def verify_manifest(items, heading, entries, job):
    expected = dict(format='updream.material-export/v1', scope='all',
                    revision=len(PACKAGES), total=len(set(PACKAGES)))
    if (heading != expected or job['scope'] != 'all' or job['processed'] != expected['total']
            or len(items) != expected['total'] or len(entries) != len(items)
            or job['byte_count'] != sum(row['size'] for row in items.values())):
        raise ValueError('All-library snapshot size, release or scope changed')
    actual = {row['id']: {k: row[k] for k in ('kind', 'title', 'version', 'size', 'sha256')}
              for row in entries}
    if actual != items:
        raise ValueError('All-library export changed, omitted or duplicated current versions')


def absent(store, key):
    try:
        store.client.head_object(Bucket=store.bucket, Key=key)
    except ClientError as error:
        if (error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 404
                and error.response.get('Error', {}).get('Code') in ('404', 'NoSuchKey', 'NotFound')):
            return
        raise
    raise ValueError('BOSS object unexpectedly exists')


def verify_object(store, ref):
    store.verify_size(ref)
    sha = hashlib.sha256()
    size = 0
    for block in store.iter_bytes(ref, 0, ref['size'] - 1):
        size += len(block)
        sha.update(block)
    if size != ref['size'] or sha.hexdigest() != ref['sha256']:
        raise ValueError('Isolated object digest changed')


class Library:
    def __init__(self, work):
        self.work = work
        self.prefix = os.environ['XIAOBAI_BOS_PREFIX']
        self.bucket = os.environ['XIAOBAI_BOS_BUCKET']
        self.database = os.environ['XIAOBAI_DB_NAME']
        self.refs = []
        self.items = {}
        self.released = False

    def guard(self):
        if (not self.prefix.endswith('/verification/export-' + self.work.name)
                or os.environ['XIAOBAI_BOS_PREFIX'] != self.prefix
                or os.environ['XIAOBAI_BOS_BUCKET'] != self.bucket
                or materials.library_prefix() != self.prefix + '/library'
                or self.database != 'xiaobai_claim_check_export_' + self.work.name[:20]
                or os.environ['XIAOBAI_DB_NAME'] != self.database
                or os.environ['XIAOBAI_DB_HOST'] != '127.0.0.1'
                or os.environ['XIAOBAI_DB_USER'] != 'export_' + self.work.name[:20]):
            raise ValueError('Isolated library identity changed')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS db_name')
            if cur.fetchone()['db_name'] != self.database:
                raise ValueError('Not connected to the owned export database')

    def publish(self):
        self.guard()
        originals = materials.store()
        for revision, (kind, slug) in enumerate(PACKAGES, 1):
            path = self.work / f'source-{revision}.zip'
            descriptor = package(path, kind, slug, revision)
            ref = materials.private_ref(dict(digest(path), storage='bos', prefix=self.prefix + '/library'))
            write_new(self.work / f'source-{revision}.intent.json', ref)
            absent(originals, originals.key(ref))
            descriptor['package_ref'] = originals.put(path, expected=ref)
            self.refs.append(ref)
            result = materials.publish_item(descriptor, None, bootstrap=True)
            if result['revision'] != revision:
                raise ValueError('Expected an empty, exclusively owned library')
            self.items[result['id']] = dict(kind=kind, title=descriptor['title'],
                                            version=PACKAGES[:revision].count((kind, slug)),
                                            size=ref['size'], sha256=ref['sha256'])
        write_new(self.work / 'snapshot.json', self.items)
        self.check_sources()

    def check_sources(self):
        self.guard()
        with db.tx() as cur:
            cur.execute('SELECT item_key,kind,title,current_version,package_ref FROM material_items '
                        'WHERE is_deleted=0 ORDER BY id LIMIT %s', (len(self.items) + 1,))
            rows = cur.fetchall()
            cur.execute("SELECT current_revision,item_count FROM material_release_state WHERE scope_key='global' AND is_deleted=0 LIMIT 1")
            state = cur.fetchone()
        if (len(rows) != len(set(PACKAGES)) or len(rows) != len(self.items)
                or state != dict(current_revision=len(PACKAGES), item_count=len(rows))):
            raise ValueError('Isolated library changed')
        for row in rows:
            ref = materials.private_ref(db.decode(row['package_ref']))
            if ref not in self.refs or self.items[row['item_key']] != dict(
                    kind=row['kind'], title=row['title'], version=row['current_version'],
                    sha256=ref['sha256'], size=ref['size']):
                raise ValueError('Published source changed')

    def release(self, journal, report):
        if (journal.state['execution_id'] != self.work.name or not journal.state['cleanup_complete']
                or journal.state['requests'][0]['body']['item_ids'] != []):
            raise ValueError('Original all-library fixture has not been archived')
        self.check_sources()
        with db.tx() as cur:
            job, = owned_snapshot(journal, cur, archived=True)
        archive = db.decode(job['result_ref'])
        if (not private_export(job['job_key'], archive) or archive['size'] != report['archive_size']
                or archive['sha256'] != report['archive_sha256'] or len(self.refs) != len(PACKAGES)):
            raise ValueError('Private export receipt changed')
        originals = materials.store()
        store = ObjectStore(retry_attempts=0)
        inventory = [*map(materials.private_ref, self.refs), archive]
        keys = [store.key(ref) for ref in inventory]
        if (len(set(keys)) != len(keys) or any(not key.startswith(self.prefix + '/') for key in keys)):
            raise ValueError('Invalid owned BOSS inventory')
        for ref in inventory:
            verify_object(store if ref is archive else originals, ref)
        write_new(self.work / 'cleanup.intent.json', dict(bucket=self.bucket, keys=keys, refs=inventory))
        for i, key in enumerate(keys):
            write_new(self.work / f'delete-{i}.intent.json', dict(key=key))
            response = store.client.delete_object(Bucket=self.bucket, Key=key)
            if response['ResponseMetadata']['HTTPStatusCode'] not in (200, 204):
                raise ValueError('Unconfirmed BOSS deletion')
            absent(store, key)
            write_new(self.work / f'delete-{i}.verified.json', dict(key=key, head_status=404))
        self.released = True
        return dict(originals_verified=len(self.refs), deleted_and_verified=len(keys))
