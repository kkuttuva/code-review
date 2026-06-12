import pytest

from crp.blob import (
    LocalBlobStore,
    S3BlobStore,
    build_key,
    get_blobstore,
)


def test_put_get_bytes_roundtrip(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    ref = s.put("r1", "owner/repo#42", "abc123", b"diff bytes")
    assert ref.startswith("file://")
    assert s.get(ref) == b"diff bytes"


def test_put_str_is_utf8_bytes(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    ref = s.put("r1", "mr1", "sha", "héllo")
    assert s.get(ref) == "héllo".encode("utf-8")


def test_mr_id_with_slash_and_hash_roundtrips(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    for mr_id in ["owner/repo#42", "a/b/c", "#1", "x/", "/y"]:
        ref = s.put("r1", mr_id, "sha", mr_id.encode())
        assert s.get(ref) == mr_id.encode()


def test_per_repo_prefix_isolation(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    ref1 = s.put("r1", "mr", "sha", b"one")
    ref2 = s.put("r2", "mr", "sha", b"two")
    assert ref1 != ref2
    assert s.get(ref1) == b"one"
    assert s.get(ref2) == b"two"
    # repo_id is the top-level on-disk boundary
    assert {p.name for p in tmp_path.iterdir()} == {"r1", "r2"}


def test_key_is_stable_and_deterministic():
    a = build_key("r1", "owner/repo#42", "abc")
    b = build_key("r1", "owner/repo#42", "abc")
    assert a == b
    # encoded: no raw '/' or '#' inside the components
    assert a == "r1/owner%2Frepo%2342/abc"


def test_idempotent_put_same_key(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    r1 = s.put("r1", "mr", "sha", b"v1")
    r2 = s.put("r1", "mr", "sha", b"v2")
    assert r1 == r2
    assert s.get(r1) == b"v2"  # re-put overwrites atomically


def test_exists(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    ref = s.put("r1", "mr", "sha", b"x")
    assert s.exists(ref)
    assert not s.exists("file://r1/nope/missing")


def test_get_accepts_bare_key(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    s.put("r1", "mr", "sha", b"x")
    assert s.get(build_key("r1", "mr", "sha")) == b"x"


def test_no_partial_blob_on_root(tmp_path):
    s = LocalBlobStore(root=tmp_path)
    s.put("r1", "mr", "sha", b"x")
    # only the repo dir, no leftover temp files at the repo level
    leftovers = [p.name for p in (tmp_path / "r1").iterdir()
                 if p.name.startswith(".tmp-")]
    assert leftovers == []


def test_s3_placeholder_raises():
    s = S3BlobStore(bucket="b")
    with pytest.raises(NotImplementedError):
        s.put("r1", "mr", "sha", b"x")
    with pytest.raises(NotImplementedError):
        s.get("s3://r1/mr/sha")
    with pytest.raises(NotImplementedError):
        s.exists("s3://r1/mr/sha")


def test_factory_defaults_to_local(monkeypatch):
    monkeypatch.delenv("CRP_BLOBSTORE_BACKEND", raising=False)
    assert isinstance(get_blobstore(), LocalBlobStore)


def test_factory_selects_s3(monkeypatch):
    monkeypatch.setenv("CRP_BLOBSTORE_BACKEND", "s3")
    assert isinstance(get_blobstore(), S3BlobStore)
