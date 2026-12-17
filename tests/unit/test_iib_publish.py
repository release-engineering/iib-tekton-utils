"""Publication at the registry CLI boundary."""

import hashlib
import json
import logging
import stat
import subprocess
from pathlib import Path

import pytest

REPO = "registry.test:5000/team/index"
IMAGE = REPO + ":release"
COMMIT = REPO + ":abc123"
MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
CONFIG = "application/vnd.docker.container.image.v1+json"
SOURCE = "quay.test/input@sha256:" + "a" * 64


def descriptor(raw, media):
    return {
        "mediaType": media,
        "size": len(raw),
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }


def child(tmp_path, arch, *, created="2026-01-01T00:00:00Z", **platform):
    folder = tmp_path / arch
    folder.mkdir()
    platform = {"architecture": arch, "os": "linux", **platform}
    config = json.dumps(
        {**platform, "created": created, "rootfs": {"type": "layers", "diff_ids": []}}
    ).encode()
    config_descriptor = descriptor(config, CONFIG)
    (folder / config_descriptor["digest"][7:]).write_bytes(config)
    raw = json.dumps(
        {"schemaVersion": 2, "mediaType": MANIFEST, "config": config_descriptor, "layers": []}
    ).encode()
    (folder / "manifest.json").write_bytes(raw)
    return {"descriptor": {**descriptor(raw, MANIFEST), "platform": platform}, "directory": folder}


class Registry:
    """Minimal CLI adapter with distinct tag, manifest, and blob namespaces."""

    def __init__(self, monkeypatch, tmp_path):
        import iib_publish

        self.authfile = tmp_path / "native-auth.json"
        self.authfile.write_text(json.dumps({"auths": {REPO.split("/")[0]: {"auth": "dTpw"}}}))
        self.auth_observer = None
        self.manifests = {}
        self.blobs = {}
        self.tags = {}
        self.writes = []
        self.calls = []
        self.after_write = None
        self.inspect_error = None
        self.transform = lambda ref, data: data
        monkeypatch.setattr(iib_publish.subprocess, "run", self.run)
        monkeypatch.setattr(iib_publish.time, "sleep", lambda seconds: None)

    def run(self, args, *, timeout, **kwargs):
        assert 0 < timeout <= 3600
        if self.auth_observer:
            self.auth_observer(args)
        else:
            assert str(self.authfile) in args
        self.calls.append(args)
        ref = args[-1]
        if args[:2] == ["skopeo", "inspect"]:
            assert "--raw" in args
            tag = ref.rsplit(":", 1)[1]
            if self.inspect_error or ref[9:] not in self.tags:
                stderr = self.inspect_error or f"reading manifest {tag} in {REPO}: manifest unknown"
                return subprocess.CompletedProcess(args, 1, b"", stderr.encode())
            data = self.manifests[self.tags[ref[9:]]]
        elif args[:2] == ["skopeo", "copy"]:
            assert "--preserve-digests" in args
            assert ref.startswith("docker://" + REPO + "@sha256:")
            directory = Path(args[-2].removeprefix("dir:"))
            data = (directory / "manifest.json").read_bytes()
            digest = descriptor(data, MANIFEST)["digest"]
            assert ref == f"docker://{REPO}@{digest}"
            self.manifests[digest] = data
            config = json.loads(data)["config"]["digest"]
            self.blobs[config] = (directory / config[7:]).read_bytes()
            data = b""
        elif args[:3] == ["oras", "manifest", "push"]:
            ref, path = args[-2:]
            assert "--descriptor" in args and LIST in args
            raw = Path(path).read_bytes()
            d = descriptor(raw, LIST)
            self.manifests[d["digest"]] = raw
            self.writes.append(ref)
            if "@" not in ref:
                self.tags[ref] = d["digest"]
            if self.after_write:
                self.after_write(ref)
            data = json.dumps(d).encode()
        elif args[:3] == ["oras", "manifest", "fetch"]:
            digest = ref.split("@", 1)[1] if "@" in ref else self.tags.get(ref)
            if digest not in self.manifests:
                error = f'Error: failed to find "{ref}": {ref}: not found'
                return subprocess.CompletedProcess(args, 1, b"", error.encode())
            raw = self.manifests[digest]
            d = descriptor(raw, json.loads(raw)["mediaType"])
            assert "--media-type" in args
            data = json.dumps(d).encode() if "--descriptor" in args else raw
        elif args[:3] == ["oras", "blob", "fetch"]:
            raw = self.blobs[ref.split("@")[1]]
            assert "--output" in args and "-" in args
            data = raw
        else:
            pytest.fail(f"Unexpected registry command {args}")
        return subprocess.CompletedProcess(args, 0, self.transform(ref, data), b"")


@pytest.fixture
def registry(monkeypatch, tmp_path):
    return Registry(monkeypatch, tmp_path)


def publisher(registry, image=IMAGE, authfiles=None):
    from iib_publish import Publisher

    return Publisher(image, "abc123", authfiles or str(registry.authfile))


@pytest.mark.parametrize("existing", [(COMMIT,), (IMAGE,), (COMMIT, IMAGE)])
@pytest.mark.parametrize("same_build_bytes", [True, False])
def test_new_run_reuses_destination_tags(registry, tmp_path, existing, same_build_bytes, caplog):
    first = publisher(registry)
    first.preflight()
    original = child(tmp_path, "amd64")
    previous = first.publish([original], tmp_path, {})
    registry.tags = dict.fromkeys(existing, previous)
    registry.writes.clear()

    caplog.set_level(logging.INFO, logger="iib_publish")
    rerun = publisher(registry)
    rerun.preflight()
    retry_dir = tmp_path / "retry"
    retry_dir.mkdir()
    rebuilt = (
        original if same_build_bytes else child(retry_dir, "amd64", created="2026-01-02T00:00:00Z")
    )
    digest = rerun.publish([rebuilt], retry_dir, {})
    assert (digest == previous) == same_build_bytes
    assert registry.tags == {COMMIT: digest, IMAGE: digest}
    expected_writes = [tag for tag in (COMMIT, IMAGE) if tag not in existing or digest != previous]
    assert registry.writes == [f"{REPO}@{digest}", *expected_writes]
    for tag in (COMMIT, IMAGE):
        if tag in expected_writes:
            action = "Updating" if tag in existing else "Creating"
            assert f"{action} tag {tag} at {digest} (attempt 1 of 3)" in caplog.messages
        else:
            assert f"Skipping tag write for {tag} (already at {digest})" in caplog.messages
    assert caplog.messages[-1] == f"Verified destination tags {COMMIT}, {IMAGE} at {digest}"


def test_tags_with_different_initial_digests_can_be_updated(registry, tmp_path):
    both = publisher(registry)
    both.preflight()
    first = both.publish([child(tmp_path, "amd64")], tmp_path, {})
    commit_only = publisher(registry, COMMIT)
    commit_only.preflight()
    second = commit_only.publish([child(tmp_path, "arm64")], tmp_path, {})
    assert first != second
    assert registry.tags == {COMMIT: second, IMAGE: first}

    rerun = publisher(registry)
    rerun.preflight()
    digest = rerun.publish([child(tmp_path, "s390x")], tmp_path, {})
    assert digest not in (first, second)
    assert registry.tags == {COMMIT: digest, IMAGE: digest}


@pytest.mark.parametrize("changed_tag", [COMMIT, IMAGE])
def test_conflict_after_preflight_blocks_both_tag_writes(registry, tmp_path, changed_tag):
    original = child(tmp_path, "amd64")
    pub = publisher(registry)
    pub.preflight()
    pub.publish([original], tmp_path, {})
    rerun = publisher(registry)
    rerun.preflight()
    registry.tags[changed_tag] = original["descriptor"]["digest"]
    tags_before_publish = registry.tags.copy()
    registry.writes.clear()

    with pytest.raises(RuntimeError, match=f"Conflicting descriptor at {changed_tag}"):
        rerun.publish([child(tmp_path, "arm64")], tmp_path, {})
    assert registry.tags == tags_before_publish
    assert COMMIT not in registry.writes and IMAGE not in registry.writes


def test_image_tag_is_rechecked_after_commit_tag_write(registry, tmp_path):
    built = child(tmp_path, "amd64")
    other_digest = built["descriptor"]["digest"]
    pub = publisher(registry)
    pub.preflight()

    def change_image_tag(ref):
        if ref == COMMIT:
            registry.tags[IMAGE] = other_digest

    registry.after_write = change_image_tag
    with pytest.raises(RuntimeError, match=f"Conflicting descriptor at {IMAGE}"):
        pub.publish([built], tmp_path, {})
    assert COMMIT in registry.writes and IMAGE not in registry.writes
    assert registry.tags[IMAGE] == other_digest


@pytest.mark.parametrize("error", ["unexpected status 404", "denied", "fetching token: not found"])
def test_preflight_stops_on_unconfirmed_absence(registry, error):
    registry.inspect_error = error
    with pytest.raises(RuntimeError):
        publisher(registry).preflight()
    assert not registry.writes
    assert 1 <= len(registry.calls) <= 12


def test_publish_verified_bytes_in_metadata_order_and_log_before_first_tag(
    registry, tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    children = [child(tmp_path, "arm64", variant="v8"), child(tmp_path, "amd64")]
    records = []

    def observe(ref):
        if ref == COMMIT:
            records.extend(
                line.split("IIB_PUBLICATION_RECORD ", 1)[1]
                for line in caplog.messages
                if "IIB_PUBLICATION_RECORD " in line
            )

    registry.after_write = observe
    pub = publisher(registry)
    pub.preflight()
    digest = pub.publish(children, tmp_path, {"taskrun_uid": "uid", "source_artifact": SOURCE})
    assert registry.writes == [f"{REPO}@{digest}", COMMIT, IMAGE]
    assert registry.tags == {COMMIT: digest, IMAGE: digest}
    raw = registry.manifests[digest]
    assert digest == descriptor(raw, LIST)["digest"]
    descriptors = [c["descriptor"] for c in children]
    assert json.loads(raw) == {"schemaVersion": 2, "mediaType": LIST, "manifests": descriptors}
    (record,) = map(json.loads, records)
    assert {k: record[k] for k in ("repository", "commit_tag", "image_tag", "digest")} == {
        "repository": REPO,
        "commit_tag": COMMIT,
        "image_tag": IMAGE,
        "digest": digest,
    }
    assert record["descriptors"] == descriptors
    assert record["taskrun_uid"] == "uid"
    assert record["source_artifact_digest"] == SOURCE.split("@")[1]


@pytest.mark.parametrize("tag", [COMMIT, IMAGE])
@pytest.mark.parametrize("outcome", ["applied", "absent", "previous", "deleted", "conflict"])
def test_lost_tag_write_resolves_before_retry(registry, tmp_path, tag, outcome):
    other = json.dumps({"schemaVersion": 2, "mediaType": LIST, "manifests": []}).encode()
    other_digest = descriptor(other, LIST)["digest"]
    registry.manifests[other_digest] = other
    if outcome in ("previous", "deleted"):
        registry.tags[tag] = other_digest
    pub = publisher(registry)
    pub.preflight()

    def lose_response(ref):
        if ref != tag:
            return
        registry.after_write = None
        if outcome in ("absent", "deleted"):
            del registry.tags[ref]
        if outcome in ("previous", "conflict"):
            registry.tags[ref] = other_digest
        raise subprocess.TimeoutExpired("oras", 30)

    registry.after_write = lose_response
    children = [child(tmp_path, "s390x")]
    if outcome == "conflict":
        with pytest.raises(RuntimeError, match="digest|conflict"):
            pub.publish(children, tmp_path, {})
        if tag == COMMIT:
            assert IMAGE not in registry.tags
    else:
        digest = pub.publish(children, tmp_path, {})
        assert registry.tags[COMMIT] == registry.tags[IMAGE] == digest
    assert registry.writes.count(tag) == (2 if outcome in ("absent", "previous", "deleted") else 1)


def test_same_tag_written_once(registry, tmp_path):
    pub = publisher(registry, COMMIT)
    pub.preflight()
    digest = pub.publish([child(tmp_path, "ppc64le")], tmp_path, {})
    assert registry.writes == [f"{REPO}@{digest}", COMMIT]


@pytest.mark.parametrize("corruption", ["child", "config", "list"])
def test_corrupt_remote_bytes_block_all_tags(registry, tmp_path, corruption):
    c = child(tmp_path, "s390x")
    child_digest = c["descriptor"]["digest"]
    config_digest = json.loads((c["directory"] / "manifest.json").read_bytes())["config"]["digest"]
    pub = publisher(registry)
    pub.preflight()

    def corrupt(ref, data):
        if "@" in ref and data and not ref.startswith("docker://"):
            digest = ref.split("@")[1]
            if corruption == "config" and digest == config_digest:
                return data + b" "
            if corruption == "child" and digest == child_digest:
                return data + b" "
            if corruption == "list" and digest not in (child_digest, config_digest):
                return data + b" "
        return data

    registry.transform = corrupt
    with pytest.raises((RuntimeError, ValueError)):
        pub.publish([c], tmp_path, {})
    assert not registry.tags


@pytest.mark.parametrize("outcome", ["missing", "conflict"])
def test_verify_commit_tag_after_output_tag_write(registry, tmp_path, outcome):
    pub = publisher(registry)
    pub.preflight()

    def disturb_commit(ref):
        if ref != IMAGE:
            return
        if outcome == "missing":
            del registry.tags[COMMIT]
        else:
            raw = json.dumps({"mediaType": MANIFEST}).encode()
            digest = descriptor(raw, MANIFEST)["digest"]
            registry.manifests[digest] = raw
            registry.tags[COMMIT] = digest

    registry.after_write = disturb_commit
    with pytest.raises(RuntimeError, match="abc123"):
        pub.publish([child(tmp_path, "amd64")], tmp_path, {})
    assert registry.writes.count(COMMIT) == registry.writes.count(IMAGE) == 1


@pytest.mark.parametrize("scope", ["team/index", "team"])
@pytest.mark.parametrize("fail", [True, False])
def test_oras_uses_only_matching_repository_credentials(registry, tmp_path, scope, fail):
    host = REPO.split("/")[0]
    unrelated = tmp_path / "runtime.json"
    unrelated.write_text(json.dumps({"auths": {host + "/teammate": {"auth": "unrelated"}}}))
    native = registry.authfile
    target = {"auth": "cmVwbzpw"}
    native.write_text(
        json.dumps(
            {
                "auths": {
                    host: {"auth": "host"},
                    host + "/team": {"auth": "namespace"},
                    host + "/team/index-child": {"auth": "sibling"},
                    host + "/" + scope: target,
                }
            }
        )
    )
    ephemeral = []

    def inspect_auth(args):
        if args[0] == "skopeo":
            assert args[args.index("--authfile") + 1] == str(native)
        else:
            assert "--plain-http=false" in args
            path = Path(args[args.index("--registry-config") + 1])
            assert path != native and path != unrelated
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert json.loads(path.read_bytes()) == {"auths": {host: target}}
            ephemeral.append(path)
            if fail:
                raise OSError("lost CLI")

    registry.auth_observer = inspect_auth
    pub = publisher(registry, authfiles=[str(unrelated), str(native)])
    if fail:
        with pytest.raises(OSError, match="lost CLI"):
            pub.preflight()
    else:
        pub.preflight()
        pub.publish([child(tmp_path, "amd64")], tmp_path, {})
    assert ephemeral and not any(path.exists() for path in ephemeral)
    assert json.loads(native.read_bytes())["auths"][host]["auth"] == "host"


@pytest.mark.parametrize("fallback", ["credHelpers", "credsStore", "auths"])
def test_native_host_credentials_and_helpers_pass_through(registry, tmp_path, fallback):
    host = REPO.split("/")[0]
    other = tmp_path / "foreign.json"
    other.write_text(json.dumps({"credHelpers": {"unrelated.test": "keychain"}}))
    cfg = (
        {"auths": {host: {"auth": "dTpw"}}}
        if fallback == "auths"
        else (
            {"credHelpers": {host: "keychain"}}
            if fallback == "credHelpers"
            else {"credsStore": "keychain"}
        )
    )
    registry.authfile.write_text(json.dumps(cfg))
    pub = publisher(registry, authfiles=[str(other), str(registry.authfile)])
    pub.preflight()


def test_malformed_successful_lookup_cannot_confirm_absence(registry):
    data = json.dumps({"mediaType": LIST}).encode()
    digest = descriptor(data, LIST)["digest"]
    registry.manifests[digest] = data
    registry.tags[COMMIT] = digest
    registry.transform = lambda ref, raw: b"null" if ref == COMMIT else raw
    with pytest.raises(RuntimeError):
        publisher(registry).preflight()
    assert not registry.writes


@pytest.mark.parametrize("mismatch", ["digest", "size", "mediaType"])
def test_wrong_digest_push_descriptor_stops_before_tags(registry, tmp_path, mismatch):
    pub = publisher(registry)
    pub.preflight()

    def poison(ref, data):
        if registry.writes and ref == registry.writes[0]:
            fields = json.loads(data)
            fields[mismatch] = {"digest": "sha256:" + "e" * 64, "size": 0, "mediaType": MANIFEST}[
                mismatch
            ]
            return json.dumps(fields).encode()
        return data

    registry.transform = poison
    with pytest.raises(ValueError, match=mismatch):
        pub.publish([child(tmp_path, "s390x")], tmp_path, {})
    assert not registry.tags


def test_lost_child_before_first_tag_stops_publication(registry, tmp_path):
    c = child(tmp_path, "s390x")
    pub = publisher(registry)
    pub.preflight()
    registry.after_write = lambda ref: registry.manifests.pop(c["descriptor"]["digest"])
    with pytest.raises(RuntimeError):
        pub.publish([c], tmp_path, {})
    assert not registry.tags
