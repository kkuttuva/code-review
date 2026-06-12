"""Diff blob store (design doc §3.2, §7).

Postgres stores only a pointer (mr_reviews.diff_blob_ref); the diff bytes live
here. Queue messages carry {mr_id, commit_hash} only — never diff content.

Refs are scheme-prefixed URIs (file://... in Drop 1, s3://... in Drop 3) so the
stored pointer is self-describing: a reader picks the backend from the scheme
without consulting config. Keys are repo_id/mr_id/commit_hash; the repo_id
prefix is an isolation boundary. mr_id may contain '/' or '#' (e.g.
owner/repo#42), so every component is percent-encoded — the on-disk path stays
flat (one dir per repo) and get(put(x)) round-trips for any input.

Governance: never log diff content — log keys/refs/sizes only.
"""
import os
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import quote, unquote

from crp.config import settings

_SAFE = ""  # encode everything not unreserved, including '/' and '#'


def _enc(part: str) -> str:
    return quote(part, safe=_SAFE)


def build_key(repo_id: str, mr_id: str, commit_hash: str) -> str:
    """Stable, deterministic blob key. Components are percent-encoded so the
    repo_id prefix isolation holds even when mr_id contains '/' or '#'."""
    return f"{_enc(repo_id)}/{_enc(mr_id)}/{_enc(commit_hash)}"


class BlobStore(ABC):
    """Pointer = scheme-prefixed URI ref. Swappable: same signatures across
    LocalBlobStore (Drop 1) and S3BlobStore (Drop 3)."""

    scheme: str = ""

    def key(self, repo_id: str, mr_id: str, commit_hash: str) -> str:
        return build_key(repo_id, mr_id, commit_hash)

    def ref_for(self, key: str) -> str:
        return f"{self.scheme}://{key}"

    @abstractmethod
    def put(self, repo_id: str, mr_id: str, commit_hash: str,
            data: bytes | str) -> str:
        """Store data, return a self-describing ref. Idempotent for the same
        key+content."""

    @abstractmethod
    def get(self, ref: str) -> bytes:
        """Fetch by ref (or bare key) -> raw bytes."""

    @abstractmethod
    def exists(self, ref: str) -> bool:
        ...


def _strip_scheme(ref: str, scheme: str) -> str:
    prefix = f"{scheme}://"
    return ref[len(prefix):] if ref.startswith(prefix) else ref


class LocalBlobStore(BlobStore):
    """Drop 1: filesystem under settings.blobstore_path. One subdir per repo
    (the prefix); object filename is the encoded mr_id/commit_hash. Writes go
    to a temp file then rename (atomic-ish), so puts are idempotent and never
    leave partial blobs."""

    scheme = "file"

    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root if root is not None else settings.blobstore_path)

    def _path(self, key: str) -> Path:
        repo, _, rest = key.partition("/")
        # rest already encoded (no '/'), so the layout stays flat per repo.
        return self.root / repo / rest

    def put(self, repo_id: str, mr_id: str, commit_hash: str,
            data: bytes | str) -> str:
        if isinstance(data, str):
            data = data.encode("utf-8")
        key = self.key(repo_id, mr_id, commit_hash)
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)  # atomic within the same dir
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return self.ref_for(key)

    def get(self, ref: str) -> bytes:
        return self._path(_strip_scheme(ref, self.scheme)).read_bytes()

    def exists(self, ref: str) -> bool:
        return self._path(_strip_scheme(ref, self.scheme)).is_file()


class S3BlobStore(BlobStore):
    """Drop 3 placeholder. Same signatures; real impl lazily imports boto3
    inside methods (no module-level dependency). Keys map to S3 object keys
    under a per-repo prefix in the configured bucket."""

    scheme = "s3"

    def __init__(self, bucket: str | None = None):
        self.bucket = bucket

    def put(self, repo_id: str, mr_id: str, commit_hash: str,
            data: bytes | str) -> str:
        raise NotImplementedError("S3BlobStore is a Drop 3 placeholder")

    def get(self, ref: str) -> bytes:
        raise NotImplementedError("S3BlobStore is a Drop 3 placeholder")

    def exists(self, ref: str) -> bool:
        raise NotImplementedError("S3BlobStore is a Drop 3 placeholder")


def get_blobstore() -> BlobStore:
    """Factory. Drop 1 returns local FS. A future CRP_BLOBSTORE_BACKEND=s3
    switch (plus CRP_BLOBSTORE_BUCKET) selects S3 behind the same interface;
    until that config exists we default to local."""
    backend = os.environ.get("CRP_BLOBSTORE_BACKEND", "local").lower()
    if backend == "s3":
        return S3BlobStore(bucket=os.environ.get("CRP_BLOBSTORE_BUCKET"))
    return LocalBlobStore()
