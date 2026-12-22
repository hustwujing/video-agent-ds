from shared.error_diagnostics import best_effort, exception_details, report
import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from time import perf_counter
from urllib.parse import urlsplit

from boto3.s3.transfer import TransferConfig
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import BotoCoreError, ClientError

from . import telemetry as obs
from .errors import Failure, OperationError
from .settings import DATA, ROOT
from .runtime_config import value

CHUNK = value("OBJECT_STREAM_CHUNK_BYTES")
TRANSFER = TransferConfig(max_concurrency=value("OBJECT_TRANSFER_CONCURRENCY"),
                          max_io_queue=value("OBJECT_TRANSFER_IO_QUEUE"), io_chunksize=CHUNK)
WORKSPACE = "{conversation-workspace}"
REPOSITORY = "{template-repository}"
DOWNLOAD_URL_TTL = value("DOWNLOAD_URL_TTL_SECONDS")


def boss_public_origin():
    value = os.getenv("XIAOBAI_BOS_PUBLIC_ENDPOINT", "https://boss-shjd.biliapi.net").rstrip("/")
    if not value and not os.getenv("XIAOBAI_BOS_BUCKET"):
        return ""
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("BOSS public endpoint must be an HTTPS origin")
    return value


def portable_json(name):
    path = PurePosixPath(name)
    return (path.suffix == ".json" and "outputs" not in path.parts[:-1]
            and not any(part.endswith("_files") for part in path.parts[:-1]))


class WorkspaceTransferError(OSError):
    """Only structural facts can cross the transport boundary."""

    def __init__(self, *, status, uncertain=False, corrupt=False):
        super().__init__("BOSS workspace transfer failed")
        self.status, self.uncertain, self.corrupt = status, uncertain, corrupt


def _workspace_transfer(store, method, ref, path):
    """Synchronous worker entry only. Never run or nest a blocking SDK fallback."""
    from .direct_storage import workspace_transfer
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("Await workspace_transfer from an asynchronous caller")
    asyncio.run(workspace_transfer(store, method, ref, path))


@contextmanager
def storage_access(phase):
    try:
        yield
    except (OSError, BotoCoreError, ClientError, S3UploadFailedError) as error:
        code = str(error.response.get("Error", {}).get("Code", "")) if isinstance(error, ClientError) else ""
        if isinstance(error, WorkspaceTransferError) and error.status is not None and error.status >= 400:
            code = str(error.status)
        if isinstance(error, WorkspaceTransferError) and error.uncertain:
            failure = Failure("storage_write_failed", "文件归档结果未能确认", phase,
                              "请保留排查编号，核对原文件归档状态，避免重复执行", False, "unknown")
        elif isinstance(error, WorkspaceTransferError) and error.corrupt:
            failure = ObjectStore.invalid_size().failure
        elif phase == "storage_read" and (isinstance(error, FileNotFoundError) or code in {"NoSuchKey", "404", "NotFound"}):
            failure = Failure("stored_file_missing", "文件记录存在，但存储中找不到文件", phase,
                              "重新上传原文件，或使用排查编号检查产物是否已归档")
        elif code in {"403", "AccessDenied"}:
            failure = Failure("storage_access_denied", "文件服务拒绝访问存储对象", phase, "使用排查编号检查存储配置")
        elif phase == "storage_read":
            failure = Failure("storage_read_failed", "从文件存储读取失败", phase, "稍后重试，并保留排查编号", True)
        else:
            failure = Failure("storage_write_failed", "文件归档失败", phase, "使用排查编号检查归档状态", True)
        metadata = error.response.get('ResponseMetadata', {}) if isinstance(error, ClientError) else {}
        status = metadata.get('HTTPStatusCode') if isinstance(metadata, dict) else None
        if isinstance(error, WorkspaceTransferError):
            status = error.status
        report("object.access_failed", storage_code=code if re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', code) else None,
                  http_status=status if type(status) is int else None, error_code=failure.code, error_phase=phase, error_type=type(error).__name__, **exception_details(error))
        raise OperationError(failure) from error


def digest(path):
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            size += len(chunk)
            sha.update(chunk)
    return {"sha256": sha.hexdigest(), "size": size}


class ObjectStore:
    def __init__(self, profile=None, *, retry_attempts=None):
        self.profile = profile
        self.local = DATA / "objects"
        self.prefix = ""
        options = {}
        self.bucket = os.getenv("XIAOBAI_BOS_BUCKET")
        if self.bucket or profile == "bos" or os.getenv("XIAOBAI_SERVICE") in {
                "api", "media-worker", "edit-worker", "dsh-worker", "material-indexer"}:
            from .storage_budget import BOSS_ORIGIN, require_shared_object_store
            require_shared_object_store()
            endpoint = BOSS_ORIGIN
            credentials = {"aws_access_key_id": os.environ["XIAOBAI_BOS_ACCESS_KEY_ID"],
                           "aws_secret_access_key": os.environ["XIAOBAI_BOS_SECRET_ACCESS_KEY"]}
            if profile == "bos":
                self.prefix = os.environ["XIAOBAI_BOS_PREFIX"]
            options = {"signature_version": "s3v4", "proxies": {},
                       "connect_timeout": value("BOS_CONNECT_TIMEOUT"), "read_timeout": value("BOS_READ_TIMEOUT"),
                       "retries": {"max_attempts": value("BOS_RETRIES") if profile == "bos" else 0}, "request_checksum_calculation": "when_required",
                       "response_checksum_validation": "when_required"}
        if retry_attempts is not None:
            options['retries'] = {'max_attempts':retry_attempts}
        if self.bucket:
            import boto3
            from botocore.config import Config

            self.client = boto3.client(
                "s3", endpoint_url=endpoint,
                region_name=os.environ["XIAOBAI_BOS_REGION"],
                **credentials, config=Config(s3={"addressing_style": "path"}, **options),
            )
            if profile == "bos":
                self.public_client = boto3.client(
                    "s3", endpoint_url=boss_public_origin(), region_name=os.getenv("XIAOBAI_BOS_REGION", "updream"),
                    **credentials, config=Config(s3={"addressing_style": "path"}, **options),
                )

    @classmethod
    def attachments(cls):
        # Internal imports share the runtime namespace.
        return cls()

    @staticmethod
    def key(ref):
        if "object_id" in ref:
            prefix = ref.get("prefix", "")
            object_id = ref["object_id"]
            if (ref.get("storage") != "bos" or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", prefix)
                    or not re.fullmatch(r"[0-9a-f]{32}", object_id)):
                raise ValueError("Invalid upload object key")
            return f"{prefix}/direct/{object_id}"
        sha = ref["sha256"]
        if not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError("Invalid object digest")
        prefix = ref.get("prefix", "")
        if prefix:
            if not re.fullmatch(r"[\w/-]+", prefix) or "" in prefix.split("/"):
                raise ValueError("Invalid object prefix")
            return f"{prefix}/objects/{sha[:2]}/{sha[2:]}"
        key = f"sha256/{sha[:2]}/{sha}"
        if os.getenv("XIAOBAI_BOS_BUCKET") and ref.get("storage") != "bos":
            return f"{os.environ['XIAOBAI_BOS_PREFIX']}/runtime/{key}"
        return key

    def _publication_ref(self, path, previous):
        ref = digest(path)
        # A hydrated attachment stays in its original store. The exact prior
        # entry comes from this path in the fenced workspace, never file JSON.
        if (not self.profile and not self.prefix and isinstance(previous, dict)
                and previous.get('storage') == 'bos'
                and previous.keys() in ({'sha256', 'size', 'storage'}, {'sha256', 'size', 'storage', 'prefix'})
                and type(previous['size']) is int and previous['size'] == ref['size']
                and previous['sha256'] == ref['sha256']):
            self.key(previous)
            return dict(previous)
        if self.profile:
            ref["storage"] = self.profile
        if self.prefix:
            ref["prefix"] = self.prefix
        return ref

    def put(self, path, *, previous=None, expected=None):
        ref = self._publication_ref(path, previous)
        if expected is not None and ref != expected:
            raise ValueError('Workspace snapshot changed during publication')
        if ref == previous:
            return ref
        key = self.key(ref)
        start = perf_counter()
        obs.event("object.put.start", sha256=ref["sha256"], bytes=ref["size"])
        with storage_access("storage_write"):
            if self.bucket and self.profile is None and not self.prefix:
                _workspace_transfer(self, "PUT", ref, path)
            elif self.bucket:
                self.client.upload_file(str(path), self.bucket, key, Config=TRANSFER)
            else:
                dest = self.local / key
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    self.copy_local(path, dest)
        obs.event("object.put.end", sha256=ref["sha256"], bytes=ref["size"],
                  duration_ms=round((perf_counter() - start) * 1000))
        return ref

    @staticmethod
    def copy_local(source, dest):
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as file:
            tmp = Path(file.name)
        try:
            shutil.copyfile(source, tmp)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)

    def get(self, ref, dest):
        if ref.get("storage") != self.profile:
            return ObjectStore(ref["storage"]).get(ref, dest)
        key = self.key(ref)
        start = perf_counter()
        obs.event("object.get.start", sha256=ref.get("sha256"), bytes=ref["size"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        if "etag" in ref:
            try:
                if not ref["size"]:
                    self.verify_size(ref)
                with dest.open("wb") as output:
                    if ref["size"]:
                        for block in self.iter_bytes(ref, 0, ref["size"] - 1):
                            output.write(block)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
            obs.event("object.get.end", bytes=ref["size"], duration_ms=round((perf_counter() - start) * 1000))
            return
        verified = False
        with storage_access("storage_read"):
            if self.bucket and self.profile is None and not self.prefix and not ref.get("prefix"):
                # Preserve the previous destination until the entire original has been verified.
                with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
                    staged = Path(folder) / "object"
                    _workspace_transfer(self, "GET", {"sha256": ref["sha256"], "size": ref["size"]}, staged)
                    staged.replace(dest)
                    verified = True
            elif self.bucket:
                self.client.download_file(self.bucket, key, str(dest), Config=TRANSFER)
            else:
                shutil.copyfile(self.local / key, dest)
        if not verified and digest(dest) != {"sha256": ref["sha256"], "size": ref["size"]}:
            dest.unlink(missing_ok=True)
            raise self.invalid_size()
        obs.event("object.get.end", sha256=ref["sha256"], bytes=ref["size"],
                  duration_ms=round((perf_counter() - start) * 1000))

    @staticmethod
    def invalid_size():
        return OperationError(Failure("stored_file_corrupt", "文件校验失败", "storage_read",
                                      "使用排查编号核对归档文件，或重新上传原文件"))

    def verify_size(self, ref):
        if ref.get("storage") != self.profile:
            return ObjectStore(ref["storage"]).verify_size(ref)
        key = self.key(ref)
        with storage_access("storage_read"):
            size = (self.client.head_object(Bucket=self.bucket, Key=key,
                                            **({"IfMatch": ref["etag"]} if "etag" in ref else {}))["ContentLength"]
                    if self.bucket else (self.local / key).stat().st_size)
        if size != ref["size"]:
            raise self.invalid_size()

    def iter_bytes(self, ref, start, stop):
        if ref.get("storage") != self.profile:
            yield from ObjectStore(ref["storage"]).iter_bytes(ref, start, stop)
            return
        key = self.key(ref)
        remaining = stop - start + 1
        with storage_access("storage_read"):
            if self.bucket:
                result = self.client.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{stop}",
                                                **({"IfMatch": ref["etag"]} if "etag" in ref else {}))
                stream = result["Body"]
            else:
                stream = (self.local / key).open("rb")
                result = None
            try:
                if result is None:
                    stream.seek(start)
                elif result["ContentLength"] != remaining:
                    raise self.invalid_size()
                while remaining:
                    block = stream.read(min(remaining, CHUNK))
                    if not block:
                        raise self.invalid_size()
                    remaining -= len(block)
                    yield block
            except BaseException:
                best_effort('object_stream_close',stream.close)
                raise
            else:
                stream.close()

    def snapshot(self, root, *, portable=False, previous=None, progress=None, max_files=None,
                 max_changes=None, change_base=None, check=None):
        result = {}
        maximum = value('CONVERSATION_WORKSPACE_MAX_FILES')
        maximum = maximum if max_files is None else min(maximum,max_files)
        if type(maximum) is not int or maximum<1:raise ValueError('Invalid workspace snapshot bound')
        if max_changes is not None and (type(max_changes) is not int or max_changes<1):
            raise ValueError('Invalid workspace change bound')
        previous = previous or {}
        if len(previous)>value('CONVERSATION_WORKSPACE_MAX_FILES'):
            raise ValueError('Workspace snapshot prior file limit exceeded')
        paths, pending = [], [Path(root)]
        entries, directories = 0, 0
        # scandir is incremental; rglob + sorted used to materialize the entire
        # generated tree before discovering that the publication was too large.
        while pending:
            if check:check()
            with os.scandir(pending.pop()) as children:
                for entry in children:
                    entries+=1
                    if entries>3*maximum+32:raise ValueError('Workspace snapshot entry limit exceeded')
                    if entry.is_symlink():raise ValueError('Symbolic links are not workspace files')
                    if entry.is_dir(follow_symlinks=False):
                        directories+=1
                        if directories>2*maximum+16:raise ValueError('Workspace snapshot directory limit exceeded')
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and not entry.name.startswith('.'):
                        paths.append(Path(entry.path))
                        if len(paths)>maximum:raise ValueError('Workspace snapshot file limit exceeded')
        if portable:
            # owner_exec maps XDG_CACHE_HOME here. Enforce scan and symlink
            # limits above, then omit runtime caches before hashing or upload.
            paths = [p for p in paths if p.relative_to(root).parts[:2] != ('home', '.cache')]
        paths.sort()
        @contextmanager
        def content(path, relative):
            if portable and portable_json(relative):
                with tempfile.TemporaryDirectory(dir=root.parent) as temp:
                    normalized = Path(temp) / 'object.json'
                    rewrite_file(path, normalized, str(root), WORKSPACE, str(ROOT), REPOSITORY)
                    yield normalized
            else:
                yield path

        prepared = {}
        if max_changes is not None:
            base = previous if change_base is None else change_base
            if not isinstance(base, dict) or len(base)>value('CONVERSATION_WORKSPACE_MAX_FILES'):
                raise ValueError('Workspace snapshot base file limit exceeded')
            # Only bounded identities survive preflight. Portable JSON uses the
            # identical normalization as upload; unchanged hydrated inputs do
            # not consume the per-job write budget. No upload occurs yet.
            for path in paths:
                if check:check()
                if path.is_symlink():raise ValueError('Symbolic links are not workspace files')
                relative = path.relative_to(root).as_posix()
                with content(path, relative) as source:
                    ref = self._publication_ref(source, previous.get(relative))
                prepared[relative] = ref
            candidate = previous | prepared
            if len(candidate)>value('CONVERSATION_WORKSPACE_MAX_FILES'):
                raise ValueError('Workspace snapshot merged file limit exceeded')
            if sum(base.get(name)!=candidate.get(name) for name in base.keys()|candidate.keys())>max_changes:
                raise ValueError('Workspace snapshot change limit exceeded')
        total=len(paths)
        current=0
        for path in paths:
            if check:check()
            if path.is_symlink():
                raise ValueError("Symbolic links are not workspace files")
            if not path.is_file() or path.name.startswith("."):
                if max_changes is not None:
                    raise ValueError('Workspace snapshot changed during publication')
                continue
            current+=1
            if progress: progress(current,total)
            relative = path.relative_to(root).as_posix()
            original = previous.get(relative)
            with content(path, relative) as source:
                options = {'expected':prepared[relative]} if max_changes is not None else {}
                result[relative] = self.put(source, previous=original, **options)
        return result

    def hydrate(self, manifest, root, *, portable=False):
        for name, ref in (manifest or {}).items():
            key = PurePosixPath(name)
            if key.is_absolute() or ".." in key.parts or not key.parts:
                raise ValueError("Invalid workspace key")
            path = root.joinpath(*key.parts)
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("Invalid workspace destination")
            self.get(ref, path)
            if portable and portable_json(name):
                with tempfile.TemporaryDirectory(dir=path.parent) as temp:
                    normalized = Path(temp) / "object.json"
                    rewrite_file(path, normalized, WORKSPACE, str(root), REPOSITORY, str(ROOT))
                    normalized.replace(path)


def rewrite_file(source, target, workspace_src, workspace_dest, root_src, root_dest):
    pattern,replace,tail = path_codec(workspace_src,workspace_dest,root_src,root_dest)
    pending = ""
    with source.open(encoding="utf-8") as incoming, target.open("w", encoding="utf-8") as outgoing:
        while chunk := incoming.read(CHUNK):
            pending += chunk
            boundary = max(0, len(pending) - tail)
            position = 0
            for match in pattern.finditer(pending):
                if match.start() >= boundary:
                    break
                outgoing.write(pending[position:match.start()])
                outgoing.write(replace(match))
                position = match.end()
            if position < boundary:
                outgoing.write(pending[position:boundary])
                position = boundary
            pending = pending[position:]
        outgoing.write(pattern.sub(replace, pending))


def rewrite(text, workspace_src, workspace_dest, root_src, root_dest):
    pattern,replace,_=path_codec(workspace_src,workspace_dest,root_src,root_dest)
    return pattern.sub(replace,text)


def path_codec(workspace_src,workspace_dest,root_src,root_dest):
    """Encode physical package addresses and restore only exact pinned versions.

    The bounded process component also recognizes stored addresses from another
    worker. It never opens that worker's cache or grants it filesystem access.
    """
    from .library_paths import current,package_aliases
    replacements=path_replacements(workspace_src,workspace_dest,root_src,root_dest)
    aliases=package_aliases()
    expression='|'.join(map(re.escape,replacements));tail=max(map(len,replacements))-1
    if root_src==REPOSITORY or root_dest==REPOSITORY:
        configured_cache=Path(os.getenv('XIAOBAI_LIBRARY_CACHE_ROOT',str(DATA/'material-library')))
        bases={str(configured_cache.resolve()),str(configured_cache),
               REPOSITORY+'/.data/material-library'}
        for base in tuple(bases):
            for prefix in {str(ROOT),str(ROOT.resolve()),root_dest if root_src==REPOSITORY else root_src}:
                if base.startswith(prefix+'/'):bases.add(REPOSITORY+base[len(prefix):])
        base_expression='|'.join(re.escape(base) for base in sorted(bases,key=len,reverse=True))
        package=(r'(?P<package>(?:'+base_expression+r')/process-\d{1,20}-[a-f0-9]{12}/packages/'
                 r'(?P<identity>\d{1,20}/\d{1,20}-[a-f0-9]{64})(?P<separator>/|(?=["\s,}\]]|$)))')
        expression=package+'|'+expression
        # Every variable-width component above has a finite length. Keep the
        # entire longest possible match when a JSON path crosses read chunks.
        tail=max(tail,max(map(len,bases))+200)
    destination=REPOSITORY+'/templates' if root_dest==REPOSITORY else str(current())
    def replace(match):
        if 'package' in match.re.groupindex and match.group('package') is not None:
            logical=aliases.get(match.group('identity'))
            if logical is None:
                raise OperationError(Failure('material_reference_unbound','方案引用的素材版本未绑定到当前任务',
                    'material_access','重新读取方案并核对素材版本，不能自动换成其他版本'))
            return destination+'/'+logical+match.group('separator')
        return replacements[match[0]]
    return re.compile(expression),replace,tail


def path_replacements(workspace_src,workspace_dest,root_src,root_dest):
    from .library_paths import current
    template_root=str(current())
    pairs={workspace_src+'/':workspace_dest+'/',root_src+'/':root_dest+'/'}
    if root_src==REPOSITORY:pairs[REPOSITORY+'/templates/']=template_root+'/'
    if root_dest==REPOSITORY:pairs[template_root+'/']=REPOSITORY+'/templates/'
    return dict(sorted(pairs.items(),key=lambda item:-len(item[0])))


def public(value, root):
    codec=None
    def visit(item):
        nonlocal codec
        if isinstance(item,str):
            if codec is None:codec=path_codec(str(root),WORKSPACE,str(ROOT),REPOSITORY)
            pattern,replace,_=codec
            return pattern.sub(replace,item)
        if isinstance(item,list):return [visit(child) for child in item]
        if isinstance(item,dict):return {key:visit(child) for key,child in item.items()}
        return item
    return visit(value)
