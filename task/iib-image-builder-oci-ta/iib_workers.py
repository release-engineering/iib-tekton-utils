"""Isolate per-platform Buildah state and hand verified local exports to the coordinator."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import toml
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"


def parallel_limit(value):
    if value not in {"1", "2", "3", "4"}:
        raise ValueError("MAX_PARALLEL_BUILDS must be an integer from 1 through 4")
    return int(value)


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


class WorkerProcesses:
    """Own the command groups for one build, including during executor shutdown."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.changed = threading.Condition()
        self.active = set()

    def check_cancelled(self):
        if self.cancelled.is_set():
            raise RuntimeError("Build cancelled")

    def run(self, cmd, params):
        timeout = params.pop("timeout", None)
        with self.changed:
            cleaning_up = self.cancelled.is_set() and cmd[:2] == ["buildah", "rm"]
            if cleaning_up:
                # Give verifier cleanup a bounded chance to remove its container.
                timeout = min(5, timeout) if timeout is not None else 5
            else:
                self.check_cancelled()
            proc = subprocess.Popen(cmd, **params)
            self.active.add(proc)
        try:
            with proc:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except BaseException:
                    _signal_group(proc.pid, signal.SIGKILL)
                    proc.communicate()
                    raise
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        finally:
            with self.changed:
                if self.cancelled.is_set() and not cleaning_up:
                    # A leader can exit on TERM while descendants with closed pipes survive.
                    _signal_group(proc.pid, signal.SIGKILL)
                self.active.remove(proc)
                self.changed.notify_all()

    def cancel(self):
        with self.changed:
            self.cancelled.set()
            stopping = self.active.copy()
            for proc in stopping:
                _signal_group(proc.pid, signal.SIGTERM)
            self.changed.wait_for(lambda: stopping.isdisjoint(self.active), timeout=2)
            for proc in stopping & self.active:
                _signal_group(proc.pid, signal.SIGKILL)


def build_platforms(platforms, limit, build, *, cancel=None):
    """Stop admitted work before joining the executor on failure or interruption."""
    count = min(len(platforms), limit)
    arches = iter(platforms[count:])
    completed = {}
    with ThreadPoolExecutor(max_workers=count) as pool:
        try:
            active = {pool.submit(build, arch): arch for arch in platforms[:count]}
            while active:
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    arch = active.pop(future)
                    completed[arch] = future.result()
                for _slot in done:
                    arch = next(arches, None)
                    if arch is not None:
                        active[pool.submit(build, arch)] = arch
        except BaseException:
            if cancel is not None:
                logger.warning("Stopping architecture workers before publication")
                cancel()
            raise
    return [completed[arch] for arch in platforms]


def _runtime_authfile():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "containers/auth.json"
    return Path(f"/run/containers/{os.getuid()}/auth.json")


def registry_authfiles():
    explicit = os.environ.get("REGISTRY_AUTH_FILE")
    if explicit:
        if not Path(explicit).is_file():
            raise ValueError(f"Registry auth file does not exist: {explicit}")
        return [str(Path(explicit).resolve())]
    home = Path.home()
    candidates = [
        _runtime_authfile(),
        Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "containers/auth.json",
        Path(os.environ.get("DOCKER_CONFIG", home / ".docker")) / "config.json",
    ]
    return [str(p.resolve()) for p in candidates if p.is_file()]


def worker_environment(directory, isolated, authfile):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = os.environ.copy()
    if authfile:
        env["REGISTRY_AUTH_FILE"] = authfile
    if not isolated:
        return env
    explicit = env.get("CONTAINERS_STORAGE_CONF")
    sources = (
        [Path(explicit)]
        if explicit
        else [Path("/etc/containers/storage.conf"), Path("/usr/share/containers/storage.conf")]
    )
    source = next((p for p in sources if p.is_file()), None)
    if explicit and not source:
        raise ValueError(f"Missing containers storage configuration: {explicit}")
    settings = toml.load(source) if source else {}
    storage = settings.setdefault("storage", {})
    storage["driver"] = env.get("STORAGE_DRIVER") or storage.get("driver") or "overlay"
    storage["graphroot"] = str(directory / "graph")
    storage["runroot"] = str(directory / "run")
    storage.pop("imagestore", None)  # use this attempt's graphroot for images as well
    storage.pop("rootless_storage_path", None)
    conf = directory / "storage.conf"
    conf.write_text(toml.dumps(settings), encoding="utf-8")
    env["CONTAINERS_STORAGE_CONF"] = str(conf)
    for key, leaf in (
        ("TMPDIR", "tmp"),
        ("XDG_RUNTIME_DIR", "runtime"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_DATA_HOME", "data"),
    ):
        path = directory / leaf
        path.mkdir(mode=0o700)
        env[key] = str(path)
    if not authfile and _runtime_authfile().is_file():
        # Changing XDG_RUNTIME_DIR must keep containers/image's original lookup
        # order (runtime, persistent containers config, then Docker config).
        private_auth = Path(env["XDG_RUNTIME_DIR"]) / "containers/auth.json"
        private_auth.parent.mkdir(mode=0o700)
        private_auth.symlink_to(_runtime_authfile().resolve())
    return env


def _recipe_inputs(path, binary_image):
    """Recognize simple IIB Dockerfiles. Leave other Dockerfile grammars to serial Buildah."""
    stages = set()
    bases = []
    froms = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            if re.match(r"^#\s*(escape|syntax)\s*=", line, re.IGNORECASE):
                return None
            continue
        if "\\" in line or "<<" in line:
            return None
        fields = line.split()
        op, args = fields[0].upper(), fields[1:]
        if op == "FROM":
            if len(args) not in {1, 3} or (len(args) == 3 and args[1].upper() != "AS"):
                return None
            froms += 1
            base = args[0]
            if base.lower() not in stages and base.lower() != "scratch":
                bases.append(("from", base))
            if len(args) == 3:
                stages.add(args[2].lower())
        elif op in {"ADD", "COPY"}:
            # Only leading flags are interpreted as options by the Dockerfile frontend.
            for arg in args:
                if not arg.startswith("--"):
                    break
                if arg.startswith("--from="):
                    source = arg.partition("=")[2]
                    if source.lower() not in stages and not source.isdigit():
                        bases.append(("copy", source))
                elif not arg.startswith(("--chown=", "--chmod=")):
                    return None
            if op == "ADD" and any("://" in arg or "git@" in arg or "$" in arg for arg in args):
                return None
        elif op not in {
            "ARG",
            "LABEL",
            "ENTRYPOINT",
            "CMD",
            "ENV",
            "USER",
            "WORKDIR",
            "EXPOSE",
            "VOLUME",
            "STOPSIGNAL",
        }:
            return None

    if path.suffix == ".in" or not froms:
        return None
    inputs = []
    for kind, ref in bases:
        if ref in {"$BINARY_IMAGE", "${BINARY_IMAGE}"} and kind == "from" and binary_image:
            ref, kind = binary_image, "arg"
            if ref == "scratch":
                continue
        # Short names, other substitutions and mutable multi-stage references use serial mode.
        registry = ref.partition("/")[0]
        if registry != "localhost" and "." not in registry and ":" not in registry:
            return None
        if not re.fullmatch(r"[a-zA-Z0-9.:[\]_-]+/[A-Za-z0-9._/:@-]+", ref):
            return None
        if "@" in ref and not SHA256.fullmatch(ref.rsplit("@", 1)[1]):
            return None
        if "@" not in ref and not (kind == "arg" or (froms == 1 and kind == "from")):
            return None
        inputs.append((kind, ref))
    return inputs


def _transient_base_error(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return True
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    return bool(
        re.search(
            r"\b(?:status(?:\s*code)?(?: from registry)?[: ]+|HTTP(?:/\d(?:\.\d)?)?\s+)"
            r"(?:408|429|5\d\d)\b"
            r"|\b(?:too many requests|toomanyrequests|connection (?:reset|refused)|"
            r"i/o timeout|TLS handshake timeout|temporary failure in name resolution|"
            r"context deadline exceeded|unexpected EOF)\b",
            error.stderr or "",
            re.IGNORECASE,
        )
    )


@retry(
    retry=retry_if_exception(_transient_base_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _read_base_manifest(cmd, run):
    with tempfile.TemporaryFile() as raw:
        run(cmd, {"stdout": raw, "timeout": 90, "check": True}, "inspect base index")
        raw.seek(0)
        return raw.read()


def parallel_recipe(config, authfile, run):
    inputs = _recipe_inputs(Path(config.dockerfile_path), config.binary_image)
    if inputs is None:
        return None
    flags = []
    resolved = {}
    for kind, ref in inputs:
        if ref not in resolved:
            logger.info("Checking base image %s for the requested architectures", ref)
            cmd = ["skopeo", "inspect", "--raw", "--tls-verify=true"]
            if authfile:
                cmd.extend(["--authfile", authfile])
            try:
                data = _read_base_manifest([*cmd, f"docker://{ref}"], run)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
                raise ValueError(f"Cannot inspect base index {ref}: {exc.stderr or exc}") from exc
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            repo, sep, requested_digest = ref.partition("@")
            if sep and requested_digest != digest:
                raise ValueError(f"Base digest mismatch for {ref}")
            prefix, _, name = repo.rpartition("/")
            repo = prefix + "/" + name.split(":")[0]
            manifest = json.loads(data)
            present = {
                entry.get("platform", {}).get("architecture")
                for entry in manifest.get("manifests", [])
                if entry.get("platform", {}).get("os") == "linux"
            }
            missing = set(config.platforms) - present
            if missing:
                raise ValueError(f"Base index {ref} lacks Linux platforms {sorted(missing)}")
            resolved[ref] = f"{repo}@{digest}"
        if "@" not in ref and kind == "arg":
            flags.extend(["--build-arg", "BINARY_IMAGE=" + resolved[ref]])
        elif "@" not in ref and kind == "from":
            flags.extend(["--from", resolved[ref]])
    return flags


def build_command(config, arch, tag, iidfile, pinned_args):
    cmd = [
        "buildah",
        "bud",
        "--no-cache",
        "--format",
        "docker",
        "--override-arch",
        arch,
        "--arch",
        arch,
        "--tls-verify=true",
        "--ulimit",
        "nofile=4096:4096",
        "--iidfile",
        str(iidfile),
        "-t",
        tag,
        "-f",
        config.dockerfile_path,
    ]
    for label in config.labels:
        cmd.extend(["--label", label.strip()])
    if config.binary_image and "--build-arg" not in pinned_args:
        cmd.extend(["--build-arg", f"BINARY_IMAGE={config.binary_image}"])
    return [*cmd, *pinned_args, config.context_path]


class _HashedReader:
    """Hash the compressed bytes as the gzip reader consumes them."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def _verify_layer(directory, layer, diff_id, arch, check_cancelled):
    digest = layer.get("digest", "")
    if (
        not SHA256.fullmatch(digest)
        or layer.get("mediaType") != "application/vnd.docker.image.rootfs.diff.tar.gzip"
    ):
        raise ValueError(f"{arch} invalid exported layer descriptor: {layer}")
    path = directory / digest.removeprefix("sha256:")
    plain = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != layer.get("size"):
                raise ValueError(f"{arch} layer size mismatch: {digest}")
            compressed = _HashedReader(stream)
            with gzip.GzipFile(fileobj=compressed) as tar:
                for block in iter(lambda: tar.read(1024 * 1024), b""):
                    if check_cancelled:
                        check_cancelled()
                    plain.update(block)
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"{arch} cannot read exported layer {digest}: {exc}") from exc
    if (
        "sha256:" + compressed.digest.hexdigest() != digest
        or "sha256:" + plain.hexdigest() != diff_id
    ):
        raise ValueError(f"{arch} layer {digest} differs from the built root filesystem")


def exported_image(directory, image_id, arch, check_cancelled=None):
    """Read the exact Docker bytes which will later be uploaded by digest."""
    raw = (directory / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != IMAGE_MANIFEST:
        raise ValueError(f"{arch} export is not a Docker schema 2 image")
    config = manifest["config"]
    if config["digest"] != "sha256:" + image_id:
        raise ValueError(f"{arch} export config differs from built image ID")
    data = (directory / image_id).read_bytes()
    if hashlib.sha256(data).hexdigest() != image_id or len(data) != config["size"]:
        raise ValueError(f"{arch} corrupt exported image config")
    image = json.loads(data)
    platform = {
        key: image[key]
        for key in ("os", "architecture", "variant", "os.version", "os.features", "features")
        if key in image
    }
    if platform.get("os") != "linux" or platform.get("architecture") != arch:
        raise ValueError(f"{arch} export has unexpected platform {platform}")
    layers = image["rootfs"]["diff_ids"]
    if (
        image["rootfs"].get("type") != "layers"
        or len(layers) != len(manifest["layers"])
        or any(not SHA256.fullmatch(layer) for layer in layers)
    ):
        raise ValueError(f"{arch} export has inconsistent root filesystem layers")
    for layer, diff_id in zip(manifest["layers"], layers):
        _verify_layer(directory, layer, diff_id, arch, check_cancelled)
    return image, {
        "directory": directory,
        "descriptor": {
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
            "mediaType": IMAGE_MANIFEST,
            "platform": platform,
        },
    }


def build_attempt(
    config, arch, work, isolated, authfile, inventory, pinned_args, run, check_cancelled=None
):
    """Build and verify one image. No destination registry writes happen in workers."""
    start = time.monotonic()
    env = worker_environment(work, isolated, authfile)

    def execute(cmd, message, timeout=120, *, stdin=None):
        return run(
            cmd,
            {"env": env, "timeout": timeout, "start_new_session": True, "stdin": stdin},
            message,
        )

    iidfile = work / "image.id"
    tag = f"{config.image_name}-{arch}"
    logger.info("[linux/%s] Building image with Buildah", arch)
    execute(
        build_command(config, arch, tag, iidfile, pinned_args), f"build for {arch} failed", 3600
    )
    image_id = iidfile.read_text().strip().removeprefix("sha256:")
    if not re.fullmatch("[0-9a-f]{64}", image_id):
        raise ValueError(f"{arch} build produced an invalid image ID")
    built = time.monotonic()
    output = work / "export"
    output.mkdir()
    logger.info("[linux/%s] Exporting the built image with Skopeo", arch)
    execute(
        [
            "skopeo",
            "copy",
            "--format",
            "v2s2",
            "--dest-compress",
            "--dest-compress-format",
            "gzip",
            f"containers-storage:@{image_id}",
            f"dir:{output}",
        ],
        f"export {arch}",
        3600,
    )
    logger.info("[linux/%s] Verifying exported layers and image configuration", arch)
    image, child = exported_image(output, image_id, arch, check_cancelled)
    exported = time.monotonic()
    if inventory:
        logger.info(
            "[linux/%s] Checking the catalog and cache against the prepared inventory", arch
        )
        container = execute(
            ["buildah", "from", "--pull=never", "--arch", arch, image_id],
            f"open built {arch} image",
        ).strip()
        if not container or "\n" in container or container.startswith("-"):
            raise ValueError(f"Invalid local container name for {arch}")
        try:
            # Buildah selects the subordinate ID mappings for a rootless caller.
            # The Tekton step runs as UID 0 without SYS_ADMIN. Buildah unshare
            # can recursively re-exec for UID 0 (buildah#5976), so use the task
            # image's util-linux to preserve the pod's existing ID mappings.
            namespace = (
                ["unshare", "--mount", "--map-users=all", "--map-groups=all"]
                if os.geteuid() == 0
                else ["buildah", "unshare"]
            )
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=work) as data:
                json.dump({"image": image, "inventory": inventory}, data)
                data.seek(0)
                execute(
                    [
                        *namespace,
                        sys.executable,
                        "-I",
                        str(Path(__file__).resolve().with_name("iib_catalog.py")),
                        container,
                        arch,
                    ],
                    f"verify catalog and cache for {arch}",
                    timeout=3600,
                    stdin=data,
                )
        finally:
            execute(["buildah", "rm", container], f"remove verification container for {arch}")
        logger.info(
            "[linux/%s] Verified catalog and cache in %.2fs", arch, time.monotonic() - exported
        )
    logger.info(
        "[linux/%s] Image ready for publication "
        "(build %.2fs, export and verification %.2fs, total %.2fs)",
        arch,
        built - start,
        exported - built,
        time.monotonic() - start,
    )
    return child
