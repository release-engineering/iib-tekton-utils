"""Publish verified Docker schema 2 exports under exclusively owned registry tags."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
MANIFEST_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
CONFIG = "application/vnd.docker.container.image.v1+json"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", re.ASCII)
ATTEMPTS = 3


class RegistryError(RuntimeError):
    """The registry operation failed or its outcome is unknown."""


def _run(args: list[str], timeout: int = 60) -> bytes:
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RegistryError(f"{args[0]} {args[1]} timed out after {timeout}s") from exc
    if result.returncode:
        raise RegistryError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def _retry(operation, *args):
    """Reads and immutable uploads can be retried without changing any tag."""
    for attempt in range(ATTEMPTS):
        try:
            return operation(*args)
        except RegistryError as exc:
            if attempt == ATTEMPTS - 1:
                raise
            logger.warning("Registry operation failed, retrying: %s", exc)
            time.sleep(2**attempt)


def _descriptor(raw: bytes, media_type: str) -> dict:
    return {
        "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
        "size": len(raw),
        "mediaType": media_type,
    }


def _check_descriptor(actual: dict, expected: dict, ref: str) -> None:
    for key in ("digest", "size", "mediaType"):
        if actual.get(key) != expected[key]:
            raise ValueError(
                f"{ref} descriptor {key} mismatch: expected {expected[key]}, got {actual.get(key)}"
            )


def _auth_source(repository: str, files: list[str]) -> tuple[str | None, str | None]:
    """Find the first native auth file matching the repository, then its closest scope.

    Return a projection key only when ORAS needs the selected credential under
    the registry hostname. Skopeo always receives the original file.
    """
    host = repository.split("/", 1)[0]
    server = "https://index.docker.io/v1/" if host == "docker.io" else host
    for path in files:
        config = json.loads(Path(path).read_bytes())
        if config.get("credHelpers", {}).get(host) or config.get("credHelpers", {}).get(server):
            return path, None
        auths = config.get("auths", {})
        scope = repository
        while scope:
            if auths.get(scope):
                return path, None if scope == server else scope
            scope = scope.rpartition("/")[0]
        for key in (server, f"https://{host}", f"https://{host}/v1/", f"http://{host}"):
            if auths.get(key):
                return path, None if key == server else key
        if config.get("credsStore"):
            return path, None
    return (files[0], None) if files else (None, None)


class Publisher:
    def __init__(self, image: str, commit: str, authfile: str | list[str] | None):
        repository, sep, tag = image.rpartition(":")
        if (
            not sep
            or not repository
            or "@" in image
            or "://" in image
            or not TAG.fullmatch(tag)
            or not TAG.fullmatch(commit)
        ):
            raise ValueError(f"Expected a tagged output image and a valid commit tag: {image!r}")
        self.repository = repository
        self.image = image
        self.commit = f"{repository}:{commit}"
        self.tags = tuple(dict.fromkeys((self.commit, self.image)))
        files = [authfile] if isinstance(authfile, str) else authfile or []
        self.authfile, self.auth_scope = _auth_source(repository, files)
        self.skopeo_auth = ["--authfile", self.authfile] if self.authfile else []
        self._initial_tags: dict[str, dict | None] = {}

    def _oras(self, command: str, action: str, *options: str) -> bytes:
        args = ["oras", command, action, "--plain-http=false"]
        if self.auth_scope is None:
            if self.authfile:
                args.extend(["--registry-config", self.authfile])
            return _run([*args, *options])

        # ORAS 1.2 looks credentials up by host. Give just this operation the
        # one selected repository credential, leaving the mounted file intact.
        host = self.repository.split("/", 1)[0]
        server = "https://index.docker.io/v1/" if host == "docker.io" else host
        auths = json.loads(Path(self.authfile).read_bytes())["auths"]
        with tempfile.NamedTemporaryFile(mode="w", dir="/tmp", prefix="iib-registry-") as scoped:
            json.dump({"auths": {server: auths[self.auth_scope]}}, scoped)
            scoped.flush()
            return _run([*args, "--registry-config", scoped.name, *options])

    def _manifest(self, ref: str, media_type: str, *options: str) -> bytes:
        return self._oras("manifest", "fetch", "--media-type", media_type, *options, ref)

    def _resolve(self, ref: str) -> dict | None:
        try:
            raw = self._manifest(ref, MANIFEST_LIST, "--descriptor")
        except RegistryError as exc:
            if not str(exc).rstrip().endswith(": not found"):
                raise
        else:
            try:
                desc = json.loads(raw)
            except ValueError as exc:
                raise RegistryError(f"Invalid manifest descriptor for {ref}") from exc
            if (
                not isinstance(desc, dict)
                or not DIGEST.fullmatch(str(desc.get("digest", "")))
                or not isinstance(desc.get("size"), int)
                or desc["size"] <= 0
                or not desc.get("mediaType")
            ):
                raise RegistryError(f"Incomplete manifest descriptor for {ref}")
            return {key: desc[key] for key in ("digest", "size", "mediaType")}

        # ORAS maps any HTTP 404 to ErrNotFound. Confirm with a GET accepting all
        # image types and require a Distribution error for this exact manifest.
        try:
            raw = _run(
                [
                    "skopeo",
                    "inspect",
                    *self.skopeo_auth,
                    "--tls-verify=true",
                    "--raw",
                    f"docker://{ref}",
                ]
            )
        except RegistryError as exc:
            tag = ref.rsplit(":", 1)[1]
            prefix = re.escape(f"reading manifest {tag} in {self.repository}: ")
            missing = r"(?:manifest unknown|name unknown|repository name not known to registry)"
            if re.search(prefix + missing + r'(?:: [^\n]*)?"?$', str(exc)):
                return None
            raise
        return _descriptor(raw, json.loads(raw)["mediaType"])

    def preflight(self) -> None:
        """Record the tags this run may update once its images pass verification."""
        self._initial_tags.clear()
        logger.info("Checking destination tags %s before the build", ", ".join(self.tags))
        self._initial_tags = {ref: _retry(self._resolve, ref) for ref in self.tags}

    def _upload_child(self, child: dict) -> None:
        directory = Path(child["directory"])
        desc = child["descriptor"]
        ref = f"{self.repository}@{desc['digest']}"
        local = (directory / "manifest.json").read_bytes()
        _check_descriptor(_descriptor(local, MANIFEST), desc, ref)
        logger.info("[linux/%s] Uploading image to %s", desc["platform"]["architecture"], ref)
        _retry(
            _run,
            [
                "skopeo",
                "copy",
                *self.skopeo_auth,
                "--dest-tls-verify=true",
                "--preserve-digests",
                f"dir:{directory}",
                f"docker://{ref}",
            ],
            1800,
        )

        remote = _retry(self._manifest, ref, MANIFEST, "--output", "-")
        if remote != local:
            raise ValueError(f"Remote manifest bytes differ from the verified export for {ref}")
        manifest = json.loads(remote)
        if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != MANIFEST:
            raise ValueError(f"Invalid Docker schema 2 manifest at {ref}")
        config_desc = manifest["config"]
        config_digest = config_desc["digest"]
        if not DIGEST.fullmatch(config_digest):
            raise ValueError(f"Invalid config digest at {ref}: {config_digest}")
        config_ref = f"{self.repository}@{config_digest}"
        config_raw = _retry(self._oras, "blob", "fetch", "--output", "-", config_ref)
        _check_descriptor(_descriptor(config_raw, CONFIG), config_desc, config_ref)
        config = json.loads(config_raw)
        platform = {
            k: config[k]
            for k in ("os", "architecture", "variant", "os.version", "os.features", "features")
            if k in config
        }
        if platform != desc["platform"]:
            raise ValueError(
                f"Remote config platform mismatch for {ref}: {platform} != {desc['platform']}"
            )

    def _push(self, ref: str, path: Path, desc: dict) -> None:
        response = self._oras(
            "manifest", "push", "--media-type", MANIFEST_LIST, "--descriptor", ref, str(path)
        )
        _check_descriptor(json.loads(response), desc, ref)

    def _tag_matches(self, ref: str, desc: dict, previous: dict | None = None) -> bool:
        actual = _retry(self._resolve, ref)
        if actual == desc:
            return True
        if actual == previous:
            return False
        if actual is None:
            return False  # tag was deleted -- allow retry
        raise RuntimeError(f"Conflicting descriptor at {ref}: expected {desc}, got {actual}")

    def _publish_tag(self, ref: str, path: Path, desc: dict, previous: dict | None) -> None:
        for attempt in range(ATTEMPTS):
            if self._tag_matches(ref, desc, previous):
                logger.info("Skipping tag write for %s (already at %s)", ref, desc["digest"])
                return
            logger.info(
                "%s tag %s at %s (attempt %d of %d)",
                "Creating" if previous is None else "Updating",
                ref,
                desc["digest"],
                attempt + 1,
                ATTEMPTS,
            )
            try:
                self._push(ref, path, desc)
            except RegistryError as exc:
                # A lost response can occur after the registry has committed the tag.
                if self._tag_matches(ref, desc, previous):
                    logger.info("Confirmed tag %s at %s after push error", ref, desc["digest"])
                    return
                if attempt == ATTEMPTS - 1:
                    raise
                logger.warning(
                    "Tag %s still at its preflight value after push error, retrying: %s", ref, exc
                )
                time.sleep(2**attempt)
                continue
            if not self._tag_matches(ref, desc):
                raise RegistryError(f"Registry reported a successful push but {ref} is absent")
            return

    def publish(self, children: list[dict], scratch: Path, provenance: dict) -> str:
        """Publish once, after a successful preflight and the coordinator's worker join."""
        if not self._initial_tags:
            raise RuntimeError("Publication requires a successful tag preflight")
        initial_tags, self._initial_tags = self._initial_tags, {}
        descriptors = [c["descriptor"] for c in children]
        arches = []
        for d in descriptors:
            platform = d["platform"]
            arch = platform.get("architecture")
            if platform.get("os") != "linux" or arch not in ("amd64", "arm64", "ppc64le", "s390x"):
                raise ValueError(f"Unsupported publication platform {platform}")
            arches.append(arch)
        if not arches or len(arches) != len(set(arches)):
            raise ValueError(f"Expected one child per requested architecture: {arches}")

        record = {
            "repository": self.repository,
            "commit_tag": self.commit,
            "image_tag": self.image,
            "descriptors": descriptors,
        }
        if provenance:
            source = provenance["source_artifact"]
            source_digest = source.rsplit("@", 1)[-1]
            if not DIGEST.fullmatch(source_digest) or not provenance["taskrun_uid"]:
                raise ValueError("Publication requires the TaskRun UID and source artifact digest")
            record.update(
                taskrun_uid=provenance["taskrun_uid"],
                source_artifact=source,
                source_artifact_digest=source_digest,
            )

        started = time.monotonic()
        for child in children:
            self._upload_child(child)
        logger.info("Child upload and verification took %.3fs", time.monotonic() - started)
        started = time.monotonic()
        raw = json.dumps(
            {"schemaVersion": 2, "mediaType": MANIFEST_LIST, "manifests": descriptors},
            separators=(",", ":"),
        ).encode()
        desc = _descriptor(raw, MANIFEST_LIST)
        digest = desc["digest"]
        ref = f"{self.repository}@{digest}"
        path = scratch / "manifest-list.json"
        path.write_bytes(raw)
        logger.info("Uploading and verifying manifest list %s for %s", ref, ", ".join(arches))
        _retry(self._push, ref, path, desc)
        if _retry(self._manifest, ref, MANIFEST_LIST, "--output", "-") != raw:
            raise ValueError(f"Remote manifest list does not match the verified bytes at {ref}")
        for child_desc in descriptors:
            child_ref = f"{self.repository}@{child_desc['digest']}"
            remote = _retry(self._manifest, child_ref, MANIFEST, "--descriptor")
            _check_descriptor(json.loads(remote), child_desc, child_ref)
        logger.info("Manifest list upload and verification took %.3fs", time.monotonic() - started)

        record["digest"] = digest
        logger.info("IIB_PUBLICATION_RECORD %s", json.dumps(record, separators=(",", ":")))
        if len(self.tags) > 1:
            # A conflict on the second tag must be detected before the first write.
            for tag in self.tags:
                self._tag_matches(tag, desc, initial_tags[tag])
        for tag in self.tags:
            self._publish_tag(tag, path, desc, initial_tags[tag])
        for tag in self.tags:
            if not self._tag_matches(tag, desc):
                raise RegistryError(f"Verified manifest list is missing from final tag {tag}")
        logger.info("Verified destination tags %s at %s", ", ".join(self.tags), digest)
        return digest
