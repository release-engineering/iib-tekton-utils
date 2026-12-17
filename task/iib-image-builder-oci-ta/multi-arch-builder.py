#!/usr/bin/env python3
"""
Multi-architecture container builder with retry logic and cache management.
This script orchestrates buildah operations for building multi-arch images.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from iib_catalog import path_uses_directory, prepare_catalog
from iib_publish import Publisher
from iib_workers import (
    SHA256,
    WorkerProcesses,
    build_attempt,
    build_platforms,
    parallel_limit,
    parallel_recipe,
    registry_authfiles,
)
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

INVENTORY_PATH = Path("/shared/catalog-inventory.json")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger(__name__)

DEFAULT_IIB_BUILD_METADATA_FILE_PATH = ".iib-build-metadata.json"
# OPM binaries bundled in Containerfile.iib-build-task (keep in sync).
BUNDLED_OPM_VERSIONS = (
    "v1.26.4",
    "v1.28.0",
    "v1.40.0",
    "v1.44.0",
    "v1.48.0",
    "v1.50.0",
    "v1.57.0",
    "v1.61.0",
    "v1.67.0",
    "v1.69.0",
    "v1.73.0",
    "v1.74.0",
)
DEFAULT_OPM_VERSION = "v1.48.0"


class IIBBaseException(Exception):
    """The base class for all IIB exceptions."""


class IIBError(IIBBaseException):
    """Custom exception for IIB operations."""


class ExternalServiceError(IIBBaseException):
    """Exception for external service errors."""


def _regex_reverse_search(
    regex: str,
    proc_response: subprocess.CompletedProcess,
) -> re.Match | None:
    """
    Try to match the STDERR content with a regular expression from bottom to up.

    This is a complementary function for ``run_cmd``.

    :param str regex: The regular expression to try to match
    :param subprocess.CompletedProcess proc_response: the popen response to retrieve the STDERR from
    :return: the regex match or None if not matched
    :rtype: re.Match
    """
    # Start from the last log message since the failure occurs near the bottom
    for msg in reversed(proc_response.stderr.splitlines()):
        match = re.match(regex, msg)
        if match:
            return match
    return None


def run_cmd(
    cmd: list[str],
    params: dict[str, Any] | None = None,
    exc_msg: str | None = None,
    strict: bool = True,
    *,
    processes: WorkerProcesses | None = None,
) -> str:
    """
    Run the given command with the provided parameters.

    :param list cmd: list of strings representing the command to be executed
    :param dict params: keyword parameters for command execution
    :param str exc_msg: an optional exception message when the command fails
    :param bool strict: when true function will throw exception when problem occurs
    :return: the command output
    :rtype: str
    :raises IIBError: if the command fails
    """
    exc_msg = exc_msg or "An unexpected error occurred"
    params = dict(params or {})
    params.setdefault("universal_newlines", True)
    params.setdefault("encoding", "utf-8")
    params.setdefault("stderr", subprocess.PIPE)
    params.setdefault("stdout", subprocess.PIPE)
    check = params.pop("check", False)

    logger.debug('Running the command "%s"', " ".join(cmd))
    if params.get("start_new_session"):
        response = (processes or WorkerProcesses()).run(cmd, params)
        if check:
            response.check_returncode()
    else:
        response = subprocess.run(cmd, check=check, **params)

    if strict and response.returncode != 0:
        if {"buildah", "manifest", "rm"} <= set(cmd) and "image not known" in response.stderr:
            raise IIBError("Manifest list not found locally.")
        logger.error('The command "%s" failed with: %s', " ".join(cmd), response.stderr)
        regex: str
        match: re.Match | None
        if Path(cmd[0]).stem.startswith("opm"):
            # Capture the error message right before the help display
            regex = r"^(?:Error: )(.+)$"
            match = _regex_reverse_search(regex, response)
            if match:
                raise IIBError(f"{exc_msg.rstrip('.')}: {match.groups()[0]}")
            elif (
                '"permissive mode disabled" error="error deleting packages from'
                " database: error removing operator package" in response.stderr
            ):
                raise IIBError("Error deleting packages from database")
        elif cmd[0] == "buildah":
            # Check for HTTP 403 or 50X errors on buildah
            network_regexes = [
                r".*([e,E]rror:? creating build container).*(:?(403|50[0-9]|125)\s?.*$)",
                r".*(read\/write on closed pipe.*$)",
            ]
            for regex in network_regexes:
                match = _regex_reverse_search(regex, response)
                if match:
                    raise ExternalServiceError(f"{exc_msg}: {match.group(0)}")

        raise IIBError(exc_msg)

    return response.stdout


@dataclass
class BuildConfig:
    """Configuration for the multi-arch build."""

    image_name: str
    dockerfile_path: str
    context_path: str
    platforms: list[str]
    labels: list[str]
    cache_dir: str
    commit_sha: str
    opm_version: str
    binary_image: str = ""
    skip_opm_cache: bool = False
    max_parallel_builds: int = 4


def resolve_iib_build_metadata_path(context_path: str, metadata_file_path: str) -> Path:
    """
    Resolve the IIB build metadata file path.

    Relative paths are resolved against the build context directory.

    :param str context_path: build context directory
    :param str metadata_file_path: path to the metadata file
    :return: absolute path to the metadata file
    :rtype: Path
    """
    path = Path(metadata_file_path)
    if path.is_absolute():
        return path
    return Path(context_path) / path


def load_iib_build_metadata(metadata_path: Path) -> dict[str, Any]:
    """
    Load IIB build metadata from the configured metadata file.

    :param Path metadata_path: path to the metadata JSON file
    :return: parsed metadata as a dictionary
    :rtype: Dict[str, Any]
    :raises IIBError: if the file is missing or contains invalid JSON
    """
    if not metadata_path.is_file():
        raise IIBError(f"IIB build metadata file not found: {metadata_path}")

    logger.info("Loading IIB build metadata from %s", metadata_path)
    try:
        with open(metadata_path, encoding="utf-8") as metadata_file:
            metadata = json.load(metadata_file)
    except json.JSONDecodeError as exc:
        raise IIBError(f"Invalid JSON in {metadata_path}: {exc}") from exc

    if not isinstance(metadata, dict):
        raise IIBError(f"IIB build metadata must be a JSON object, got {type(metadata).__name__}")

    return metadata


def opm_version_from_metadata(metadata: dict[str, Any]) -> str | None:
    """
    Extract ``opm_version`` from IIB build metadata.

    Strips the ``opm-`` prefix when present (e.g. ``opm-v1.48.0`` -> ``v1.48.0``).
    The bare value ``opm`` (IIB's ``iib_default_opm``) is mapped to the configured
    default OPM version in the task image. A missing key returns ``None``; an
    empty or whitespace-only value raises ``IIBError``.

    :param dict metadata: IIB build metadata
    :return: normalized OPM version, or None if not set in metadata
    :rtype: Optional[str]
    :raises IIBError: if ``opm_version`` is present but empty or malformed
    """
    raw_version = metadata.get("opm_version")
    if raw_version is None:
        return None

    version = str(raw_version).strip()
    if not version:
        raise IIBError("Invalid opm_version in IIB build metadata file: value must not be empty")

    if version.startswith("opm-"):
        version = version.removeprefix("opm-")

    if not version:
        raise IIBError(
            "Invalid opm_version in IIB build metadata file: "
            f"no version after stripping opm- prefix from {raw_version!r}"
        )

    # IIB may write the default command name without a version suffix.
    if version == "opm":
        logger.warning(
            "opm_version in metadata is %r (IIB default); using bundled OPM %s",
            raw_version,
            DEFAULT_OPM_VERSION,
        )
        return DEFAULT_OPM_VERSION

    return version


def resolve_opm_binary_path(opm_version: str) -> str:
    """
    Resolve the filesystem path to the versioned ``opm`` binary.

    :param str opm_version: normalized OPM version (e.g. ``v1.48.0``)
    :return: absolute path to the ``opm`` binary
    :rtype: str
    :raises IIBError: if the requested version is not bundled in the task image
    """
    opm_binary = Path(f"/usr/bin/opm-{opm_version}")
    if opm_binary.is_file():
        return str(opm_binary)

    supported = ", ".join(BUNDLED_OPM_VERSIONS)
    raise IIBError(
        f"OPM binary not found at {opm_binary}. "
        f"Supported opm_version values: {supported} or opm-<version> "
        f"(e.g. opm-v1.48.0). Got opm_version={opm_version!r}."
    )


def labels_from_metadata(metadata: dict[str, Any]) -> list[str] | None:
    """
    Extract ``labels`` from IIB build metadata.

    :param dict metadata: IIB build metadata
    :return: list of ``key=value`` labels, or None if not set in metadata
    :rtype: Optional[List[str]]
    :raises IIBError: if ``labels`` is present but not a JSON object
    """
    raw_labels = metadata.get("labels")
    if raw_labels is None:
        return None

    if not isinstance(raw_labels, dict):
        raise IIBError(
            "Invalid labels in IIB build metadata file: "
            f"expected object, got {type(raw_labels).__name__}"
        )

    return [f"{key}={value}" for key, value in raw_labels.items()]


def arches_from_metadata(metadata: dict[str, Any]) -> list[str] | None:
    """
    Extract ``arches`` from IIB build metadata.

    :param dict metadata: IIB build metadata
    :return: list of platform/arch names, or None if not set in metadata
    :rtype: Optional[List[str]]
    :raises IIBError: if ``arches`` is present but invalid or empty
    """
    raw_arches = metadata.get("arches")
    if raw_arches is None:
        return None

    if not isinstance(raw_arches, list):
        raise IIBError(
            "Invalid arches in IIB build metadata file: "
            f"expected array, got {type(raw_arches).__name__}"
        )

    if any(not isinstance(arch, str) or not arch.strip() for arch in raw_arches):
        raise IIBError("Each architecture must be a nonempty string")
    arches = [arch.strip() for arch in raw_arches]
    if len(arches) != len(set(arches)) or set(arches) - {"amd64", "arm64", "ppc64le", "s390x"}:
        raise IIBError(f"Duplicate or unsupported architectures: {arches}")
    if not arches:
        raise IIBError(
            "Invalid arches in IIB build metadata file: "
            "array must contain at least one architecture"
        )

    return arches


def binary_image_from_metadata(metadata: dict[str, Any]) -> str | None:
    """
    Extract ``binary_image`` from IIB build metadata.

    :param dict metadata: IIB build metadata
    :return: container image reference for the index binary image, or None if not set
    :rtype: Optional[str]
    :raises IIBError: if ``binary_image`` is present but invalid or empty
    """
    raw_binary_image = metadata.get("binary_image")
    if raw_binary_image is None:
        return None

    if not isinstance(raw_binary_image, str):
        raise IIBError(
            "Invalid binary_image in IIB build metadata file: "
            f"expected string, got {type(raw_binary_image).__name__}"
        )

    binary_image = raw_binary_image.strip()
    if not binary_image:
        raise IIBError("Invalid binary_image in IIB build metadata file: value must not be empty")

    return binary_image


def generate_cache_locally(
    base_dir: str,
    fbc_dir: str,
    local_cache_path: str,
    opm_version: str,
) -> None:
    """
    Generate the cache for the index image locally before building it.

    :param str base_dir: base directory where cache should be created.
    :param str fbc_dir: directory containing file-based catalog (JSON or YAML files).
    :param str local_cache_path: path to the locally generated cache.
    :param str opm_version: OPM version used to select the ``opm`` binary (e.g. ``v1.48.0``).
    :return: Returns path to generated cache
    :rtype: str
    :raises: IIBError when cache was not generated

    """
    opm_binary = resolve_opm_binary_path(opm_version)

    cmd = [
        opm_binary,
        "serve",
        os.path.abspath(fbc_dir),
        f"--cache-dir={local_cache_path}",
        "--cache-only",
        "--termination-log",
        "/dev/null",
    ]

    logger.info("Generating cache for the file-based catalog")

    # Clean up existing cache directory
    if os.path.exists(local_cache_path):
        # Remove contents but keep the directory structure because mount points cannot be removed
        for item in os.listdir(local_cache_path):
            item_path = os.path.join(local_cache_path, item)
            if os.path.islink(item_path) or os.path.isfile(item_path):
                os.remove(item_path)
            elif os.path.isdir(item_path):
                shutil.rmtree(item_path)

    # Run the opm command
    run_cmd(cmd, {"cwd": base_dir}, exc_msg="Failed to generate cache for file-based catalog")

    try:
        cache_contents = os.listdir(local_cache_path)
        if not cache_contents:
            error_msg = f"Cache directory is empty at {local_cache_path}"
            logger.error(error_msg)
            raise IIBError(error_msg)
        logger.info(f"✓ Cache generated successfully with {len(cache_contents)} items")
    except OSError as e:
        error_msg = f"Cannot access cache directory at {local_cache_path}: {e}"
        logger.error(error_msg)
        raise IIBError(error_msg)


class MultiArchBuilder:
    """Orchestrates multi-architecture container builds."""

    def __init__(self, config: BuildConfig):
        self.config = config

    def validate_dockerfile(self) -> bool:
        """
        Validate that Dockerfile exists.

        :return: True if Dockerfile exists, False otherwise
        :rtype: bool
        """
        if not Path(self.config.dockerfile_path).exists():
            logger.error(f"✗ Dockerfile not found: {self.config.dockerfile_path}")
            return False
        logger.info(f"✓ Dockerfile found: {self.config.dockerfile_path}")
        return True

    def _update_ca_trust(self, ca_bundle_path: str) -> None:
        """
        Update CA trust certificates.

        :param str ca_bundle_path: path to the CA bundle file
        :raises IIBError: if updating CA trust fails
        """
        if not Path(ca_bundle_path).exists():
            logger.warning(f"CA bundle not found at {ca_bundle_path}")
            return

        logger.info("Updating CA trust certificates")

        try:
            # Copy CA bundle to anchors directory
            run_cmd(["cp", "-vf", ca_bundle_path, "/etc/pki/ca-trust/source/anchors/"])

            # Update CA trust
            run_cmd(["update-ca-trust"])
            logger.info("✓ CA trust updated successfully")
        except IIBError as e:
            logger.error(f"✗ Failed to update CA trust: {e}")
            raise

    def _prepare_system(self) -> None:
        """
        Prepare the system for buildah operations.

        :raises IIBError: if system preparation fails
        """
        logger.info("Preparing system for buildah operations")

        try:
            # Fix permissions on /var/lib/containers
            run_cmd(["chown", "root:root", "/var/lib/containers"])

            # Configure short-name-mode
            run_cmd(
                [
                    "sed",
                    "-i",
                    r's/^\s*short-name-mode\s*=\s*.*/short-name-mode = "disabled"/',
                    "/etc/containers/registries.conf",
                ]
            )

            # Set up user namespace
            with open("/etc/subuid", "a") as f:
                f.write("root:1:4294967294\n")

            logger.info("✓ System prepared successfully")
        except IIBError as e:
            logger.error(f"✗ Failed to prepare system: {e}")
            raise

    def prepare(self):
        """Prepare the only writable copy of the catalog before workers start."""
        if not self.validate_dockerfile():
            raise IIBError("Dockerfile validation failed")
        start = time.monotonic()
        inventory = prepare_catalog(self.config, generate_cache_locally)
        if inventory:
            logger.info(
                "Prepared %d catalog entries and %d cache entries in %.2fs",
                len(inventory["configs"]),
                len(inventory["cache"]),
                time.monotonic() - start,
            )
        else:
            logger.info("Skipped catalog and cache preparation for the regenerate-bundle build")
        return inventory

    def read_inventory(self):
        logger.info("Loading the prepared catalog inventory from %s", INVENTORY_PATH)
        with INVENTORY_PATH.open(encoding="utf-8") as stream:
            inventory = json.load(stream)
        expected = set() if self.config.skip_opm_cache else {"configs", "cache"}
        if not isinstance(inventory, dict) or set(inventory) != expected:
            raise ValueError("Prepared inventory does not match the requested build type")
        return inventory

    def build_all(self, ca_bundle_path=None, *, prepared=False):
        if not self.validate_dockerfile():
            raise IIBError("Dockerfile validation failed")
        scratch_parent = Path("/var/lib/containers" if prepared else tempfile.gettempdir())
        if scratch_parent.resolve().is_relative_to(Path(self.config.context_path).resolve()):
            raise ValueError(
                f"Build scratch directory overlaps the source context: {scratch_parent}"
            )
        if ca_bundle_path:
            self._update_ca_trust(ca_bundle_path)
        self._prepare_system()
        provenance = {}
        if prepared:
            uid = os.environ.get("TASKRUN_UID")
            source = os.environ.get("SOURCE_ARTIFACT", "")
            if not uid or not SHA256.fullmatch(source.rpartition("@")[2]):
                raise ValueError(
                    "--build-prepared requires TASKRUN_UID and a digest-addressed SOURCE_ARTIFACT"
                )
            provenance = {"taskrun_uid": uid, "source_artifact": source}
        authfiles = registry_authfiles()
        authfile = authfiles[0] if os.environ.get("REGISTRY_AUTH_FILE") else None
        publisher = Publisher(self.config.image_name, self.config.commit_sha, authfiles or None)
        publisher.preflight()
        inventory = self.read_inventory() if prepared else self.prepare()
        config = self.config
        limit = min(config.max_parallel_builds, len(config.platforms)) if prepared else 1
        pinned_args = []
        if prepared and len(config.platforms) > 1:
            pinned_args = parallel_recipe(config, authfile, run_cmd)
            if pinned_args is None:
                logger.info("Using one worker: Dockerfile inputs cannot be pinned")
                limit, pinned_args = 1, []
            elif limit > 1 and not all(
                os.statvfs(p).f_flag & os.ST_RDONLY
                for p in (config.context_path, config.dockerfile_path)
            ):
                logger.info("Using one worker: source mounts are writable")
                limit = 1
        logger.info("Building %s with up to %d worker(s)", config.platforms, limit)

        # The private graphroots may still have a kernel mount after a failed Buildah
        # command. Let Kubernetes reclaim this emptyDir when the pod exits. Never
        # recursively remove a possibly mounted graphroot. Standalone mode uses its
        # existing store and only creates temporary exports here.
        with ExitStack() as cleanup:
            if prepared:
                scratch = Path(tempfile.mkdtemp(prefix="iib-", dir="/var/lib/containers"))
            else:
                scratch = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="iib-")))

            processes = WorkerProcesses()
            run_worker = partial(run_cmd, processes=processes)

            @retry(
                before_sleep=before_sleep_log(logger, logging.WARNING),
                reraise=True,
                retry=retry_if_exception_type(ExternalServiceError),
                stop=stop_after_attempt(3),
                wait=wait_exponential(multiplier=2),
                sleep=processes.cancelled.wait,
            )
            def build(arch):
                processes.check_cancelled()
                attempt = Path(tempfile.mkdtemp(prefix=f"{arch}-", dir=scratch))
                return build_attempt(
                    config,
                    arch,
                    attempt,
                    prepared,
                    authfile,
                    inventory,
                    pinned_args,
                    run_worker,
                    processes.check_cancelled,
                )

            children = build_platforms(config.platforms, limit, build, cancel=processes.cancel)
            actual = [c["descriptor"]["platform"] for c in children]
            if [(p["os"], p["architecture"]) for p in actual] != [
                ("linux", arch) for arch in config.platforms
            ]:
                raise IIBError("Completed platforms differ from the requested platforms")
            start = time.monotonic()
            digest = publisher.publish(children, scratch, provenance)
            if not SHA256.fullmatch(digest):
                raise IIBError("Publisher returned an invalid manifest digest")
            logger.info("Verified registry publication in %.2fs", time.monotonic() - start)

        results = {
            "image_name": config.image_name,
            "digest": digest,
            "platforms": config.platforms,
            "platform_images": [f"{config.image_name}-{arch}" for arch in config.platforms],
            "opm_version": config.opm_version,
        }
        if config.binary_image:
            results["binary_image"] = config.binary_image
        return results


def load_config_from_env(metadata_file_path: str | None = None) -> BuildConfig:
    """
    Load configuration from IIB build metadata and Tekton environment variables.

    Values defined in the IIB build metadata file (``opm_version``, ``labels``,
    ``arches``, ``binary_image``) are read only from that file. The file path is
    set via ``--iib-build-metadata-file-path`` or the ``IIB_BUILD_METADATA_FILE_PATH``
    environment variable. Environment variables are used for Tekton/task settings
    (``IMAGE``, ``COMMIT_SHA``, etc.).

    :param Optional[str] metadata_file_path: path to the metadata file (overrides env)
    :return: BuildConfig object populated from metadata and environment variables
    :rtype: BuildConfig
    """
    # Source code is extracted to /var/workdir/source by the use-trusted-artifact step
    source_dir = "/var/workdir/source"

    # If CONTEXT is relative, make it relative to source_dir
    context_path = os.environ.get("CONTEXT", ".")
    if not context_path.startswith("/"):
        context_path = os.path.join(source_dir, context_path)

    # If DOCKERFILE is relative, make it relative to source_dir
    dockerfile_path = os.environ.get("DOCKERFILE", "./Dockerfile")
    if not dockerfile_path.startswith("/"):
        dockerfile_path = os.path.join(source_dir, dockerfile_path)

    if metadata_file_path is None:
        metadata_file_path = (
            os.environ.get("IIB_BUILD_METADATA_FILE_PATH") or DEFAULT_IIB_BUILD_METADATA_FILE_PATH
        )
    metadata_file_path = metadata_file_path.strip() or DEFAULT_IIB_BUILD_METADATA_FILE_PATH
    logger.info("IIB build metadata file path: %s", metadata_file_path)

    metadata_path = resolve_iib_build_metadata_path(context_path, metadata_file_path)
    cache_dir = os.environ.get("CACHE_DIR", "/var/workdir/cache")
    metadata = load_iib_build_metadata(metadata_path)

    is_regenerate_bundle = "package_name" in metadata
    if not is_regenerate_bundle:
        replaced_paths = (Path(cache_dir).resolve(), (Path(context_path) / "cache").resolve())
        if any(path_uses_directory(p, replaced_paths) for p in (metadata_path, dockerfile_path)):
            raise IIBError("Build metadata or Dockerfile overlaps a cache directory")
    if is_regenerate_bundle:
        logger.info("Detected regenerate-bundle request (package_name present in metadata)")
        opm_version = ""
        logger.info("No OPM version required for regenerate-bundle request")
    else:
        raw_opm_version = metadata.get("opm_version")
        opm_version = opm_version_from_metadata(metadata)
        if opm_version is None:
            raise IIBError(f"opm_version is required in {metadata_path}")
        logger.info(
            "OPM version %s loaded from %s (raw: %r)",
            opm_version,
            metadata_path,
            raw_opm_version,
        )

    labels = labels_from_metadata(metadata)
    if labels is None:
        labels = []
    logger.info("Loaded %d label(s) from %s", len(labels), metadata_path)

    platforms = arches_from_metadata(metadata)
    if platforms is None:
        raise IIBError(f"arches is required in {metadata_path}")
    logger.info(
        "Platforms %s loaded from %s (arches)",
        ", ".join(platforms),
        metadata_path,
    )

    binary_image = binary_image_from_metadata(metadata) or ""
    if binary_image:
        logger.info("Binary image %s loaded from %s", binary_image, metadata_path)
    else:
        logger.info("No binary_image configured in %s", metadata_path)

    return BuildConfig(
        image_name=os.environ.get("IMAGE", ""),
        dockerfile_path=dockerfile_path,
        context_path=context_path,
        platforms=platforms,
        labels=labels,
        cache_dir=cache_dir,
        max_parallel_builds=parallel_limit(os.environ.get("MAX_PARALLEL_BUILDS", "4")),
        commit_sha=os.environ.get("COMMIT_SHA", ""),
        opm_version=opm_version or "",
        binary_image=binary_image,
        skip_opm_cache=is_regenerate_bundle,
    )


def write_json(path: Path, data: dict) -> None:
    """A reader sees either the previous complete document or the new one."""
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, delete=False, encoding="utf-8"
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    """
    Main entry point for the multi-architecture container builder.

    Parses command line arguments, loads configuration from environment,
    and executes the build process.
    """
    parser = argparse.ArgumentParser(description="Multi-architecture container builder")
    parser.add_argument("--ca-bundle", help="Path to CA bundle file")
    parser.add_argument("--output", help="Path to output results JSON file")
    parser.add_argument(
        "--iib-build-metadata-file-path",
        default=os.environ.get(
            "IIB_BUILD_METADATA_FILE_PATH",
            DEFAULT_IIB_BUILD_METADATA_FILE_PATH,
        ),
        help=(
            "Path to IIB build metadata JSON file "
            "(relative to CONTEXT unless absolute; default: .iib-build-metadata.json)"
        ),
    )

    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--prepare-only", action="store_true")
    modes.add_argument("--build-prepared", action="store_true")
    args = parser.parse_args()

    try:
        config = load_config_from_env(metadata_file_path=args.iib_build_metadata_file_path)

        # Validate required fields
        if not config.image_name or not config.commit_sha:
            raise ValueError("IMAGE name and COMMIT_SHA are required")

        # Create builder and run build
        builder = MultiArchBuilder(config)
        if args.prepare_only or args.build_prepared:
            for writable in (INVENTORY_PATH, Path("/var/lib/containers"), Path(config.cache_dir)):
                if writable.resolve().is_relative_to(Path(config.context_path).resolve()):
                    raise IIBError(f"Writable task path overlaps build context: {writable}")
        if args.output:
            target = Path(args.output).resolve()
            inputs = (
                Path(config.dockerfile_path).resolve(),
                resolve_iib_build_metadata_path(
                    config.context_path, args.iib_build_metadata_file_path
                ).resolve(),
                INVENTORY_PATH.resolve(),
            )
            if target in inputs or any(
                target.is_relative_to(Path(p).resolve())
                for p in (config.context_path, config.cache_dir)
            ):
                raise IIBError(f"Result output overlaps a build input: {target}")
        if args.prepare_only:
            if args.ca_bundle:
                builder._update_ca_trust(args.ca_bundle)
            write_json(INVENTORY_PATH, builder.prepare())
            logger.info("Saved the build inventory to %s", INVENTORY_PATH)
            return
        results = builder.build_all(args.ca_bundle, prepared=args.build_prepared)

        # Output results
        if args.output:
            write_json(Path(args.output), results)
            logger.info(f"Results written to: {args.output}")
        else:
            print(json.dumps(results, indent=2))

        logger.info("Multi-architecture build completed successfully")

    except (IIBBaseException, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
        logger.error(f"Build failed: {e}")
        sys.exit(1)


def cli():
    def terminate(signum, frame):
        # Let cancellation finish reaping workers if the pod sends TERM again.
        signal.signal(signum, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    main()


if __name__ == "__main__":
    cli()
