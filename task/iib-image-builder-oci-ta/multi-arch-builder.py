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
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from dataclasses import dataclass, field
from pathlib import Path

from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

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
    if not params:
        params = {}
    params.setdefault("universal_newlines", True)
    params.setdefault("encoding", "utf-8")
    params.setdefault("stderr", subprocess.PIPE)
    params.setdefault("stdout", subprocess.PIPE)
    check = params.pop("check", False)

    logger.debug('Running the command "%s"', " ".join(cmd))
    response: subprocess.CompletedProcess = subprocess.run(cmd, check=check, **params)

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
            # Check for transient network/registry errors on any buildah operation
            network_regexes = [
                r".*([e,E]rror:? creating build container).*(:?(403|50[0-9]|125)\s?.*$)",
                r".*((?:403 Forbidden|50[0-9] \w+).*$)",
                r".*(read\/write on closed pipe.*$)",
            ]
            for regex in network_regexes:
                match = _regex_reverse_search(regex, response)
                if match:
                    raise ExternalServiceError(f"{exc_msg}: {': '.join(match.groups()).strip()}")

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
    # Architecture mapping for platform names to expected architecture values
    arch_map: dict[str, str] = field(
        default_factory=lambda: {
            "amd64": "amd64",
            "arm64": "arm64",
            "ppc64le": "ppc64le",
            "s390x": "s390x",
        }
    )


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

    arches = [str(arch).strip() for arch in raw_arches if str(arch).strip()]
    if not arches:
        raise IIBError(
            "Invalid arches in IIB build metadata file: "
            "array must contain at least one architecture"
        )

    if len(arches) != len(set(arches)):
        raise IIBError("Invalid arches in IIB build metadata file: duplicate architectures")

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
            if os.path.isfile(item_path):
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

    @retry(
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
        retry=retry_if_exception_type(ExternalServiceError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2),
    )
    def _build_image(self, arch: str, destination: str) -> None:
        """
        Build the index image for the specified architecture.

        :param str arch: the architecture to build this image for
        :param str destination: the destination image name
        :raises IIBError: if the build fails
        """
        logger.info(
            "Building the container image with the %s dockerfile for arch %s and tagging it as %s",
            os.path.basename(self.config.dockerfile_path),
            arch,
            destination,
        )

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
            "-t",
            destination,
            "-f",
            self.config.dockerfile_path,
        ]

        for label in self.config.labels:
            cmd.extend(["--label", label.strip()])

        if self.config.binary_image:
            cmd.extend(["--build-arg", f"BINARY_IMAGE={self.config.binary_image}"])

        cmd.append(self.config.context_path)

        run_cmd(cmd, {"timeout": 3600}, f"build for {arch} failed")

        logger.debug("Verifying that %s was built with expected arch %s", destination, arch)
        self._verify_image_architecture(destination, arch)

    def _verify_image_architecture(self, image_name: str, expected_arch: str) -> None:
        """
        Verify that the built image has the correct architecture using skopeo inspect.

        :param str image_name: the image name to verify
        :param str expected_arch: the expected architecture
        """
        inspect_cmd = [
            "skopeo",
            "inspect",
            "--no-tags",
            f"containers-storage:{image_name}",
        ]
        result = run_cmd(inspect_cmd, {"timeout": 60}, f"inspect {image_name} failed")
        image_data = json.loads(result)

        # Check architecture in image config
        arch = image_data.get("Architecture")

        if not arch:
            logger.warning(
                'The "Architecture" was not found in image metadata. '
                "Skipping the check that confirms if the architecture was set correctly."
            )
            return

        # Map of platform names to expected architecture values
        # TODO: move to config
        arch_map = self.config.arch_map

        expected_arch_value = arch_map.get(expected_arch, expected_arch)

        if arch != expected_arch_value:
            logger.warning("Wrong arch created for %s", image_name)
            raise ExternalServiceError(
                f"Wrong arch created, for image {image_name} "
                f"expected arch {expected_arch_value}, found {arch}"
            )

        logger.info(f"✓ Architecture verification passed for {image_name}: {arch}")

    @retry(
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
        retry=retry_if_exception_type(ExternalServiceError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2),
    )
    def _push_image(self, image: str) -> str:
        """Push an architecture image and return its remote manifest digest."""
        logger.info("Pushing %s to registry", image)
        with tempfile.TemporaryDirectory(prefix="iib-push-") as directory:
            digest_file = Path(directory) / "digest"
            cmd = [
                "buildah",
                "push",
                "--tls-verify=true",
                "--digestfile",
                str(digest_file),
                image,
                f"docker://{image}",
            ]
            run_cmd(cmd, {"timeout": 3600}, exc_msg=f"Failed to push {image}")
            digest = digest_file.read_text(encoding="utf-8").strip() if digest_file.exists() else ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise IIBError(f"Invalid push digest for {image}: {digest!r}")
        logger.info("✓ Pushed %s at %s", image, digest)
        return digest

    def _verify_manifest_list(
        self,
        manifest_name: str,
        platform_images: list[str],
        pushed_digests: dict[str, str],
        remote_digest: str | None = None,
    ) -> None:
        """Verify a local or published list points to this run's pushed images."""
        if len(platform_images) != len(self.config.platforms) or set(platform_images) != set(
            pushed_digests
        ):
            raise IIBError("Platform images and pushed digests do not match configured platforms")
        if remote_digest:
            image_repo = manifest_name.rsplit(":", 1)[0]
            result = run_cmd(
                ["skopeo", "inspect", "--raw", f"docker://{image_repo}@{remote_digest}"],
                {"timeout": 60},
                f"Failed to inspect published manifest {image_repo}@{remote_digest}",
            )
        else:
            result = run_cmd(
                ["buildah", "manifest", "inspect", manifest_name],
                exc_msg=f"Failed to inspect manifest list {manifest_name}",
            )
        manifest_data = json.loads(result)
        manifests = manifest_data.get("manifests", [])
        found = sorted(
            (
                m.get("platform", {}).get("os", ""),
                m.get("platform", {}).get("architecture", ""),
                m.get("digest", ""),
            )
            for m in manifests
        )
        expected = sorted(
            ("linux", self.config.arch_map.get(platform, platform), pushed_digests[image])
            for platform, image in zip(self.config.platforms, platform_images, strict=True)
        )
        if found != expected:
            raise IIBError(
                f"Manifest list {manifest_name} has entries {found}, expected {expected}"
            )
        logger.info(
            "✓ Manifest list %s verified: %s",
            manifest_name,
            ", ".join(arch for _, arch, _ in found),
        )

    @retry(
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
        retry=retry_if_exception_type(IIBError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2),
    )
    def _create_and_push_manifest_list(
        self,
        platform_images: list[str],
        pushed_digests: dict[str, str],
    ) -> str:
        """
        Create and push the manifest list to the configured registry.

        :param list platform_images: list of platform-specific image names
        :raises IIBError: if creating or pushing the manifest list fails
        """
        buildah_manifest_cmd = ["buildah", "manifest"]
        image_name_repo, image_name_tag = self.config.image_name.rsplit(":", 1)
        _tags = [image_name_tag]
        if self.config.commit_sha:
            _tags.append(self.config.commit_sha)

        primary_pull_spec = f"{image_name_repo}:{_tags[0]}"

        # Build and push the manifest list for the primary tag
        try:
            run_cmd(
                buildah_manifest_cmd + ["rm", primary_pull_spec],
                exc_msg=(
                    f"Failed to remove local manifest list. {primary_pull_spec} does not exist"
                ),
            )
        except IIBError as e:
            error_msg = str(e)
            if "Manifest list not found locally." not in error_msg:
                raise IIBError(f"Error removing local manifest list: {error_msg}")
            logger.debug(
                "Manifest list cannot be removed. No manifest list %s found",
                primary_pull_spec,
            )
        logger.info("Creating the manifest list %s locally", primary_pull_spec)
        run_cmd(
            buildah_manifest_cmd + ["create", primary_pull_spec],
            exc_msg=f"Failed to create the manifest list locally: {primary_pull_spec}",
        )
        for arch_image in platform_images:
            image_repo = arch_image.rsplit(":", 1)[0]
            run_cmd(
                buildah_manifest_cmd
                + ["add", primary_pull_spec, f"docker://{image_repo}@{pushed_digests[arch_image]}"],
                exc_msg=(
                    f"Failed to add {arch_image} to the local manifest list: {primary_pull_spec}"
                ),
            )

        self._verify_manifest_list(primary_pull_spec, platform_images, pushed_digests)

        logger.debug("Pushing manifest list %s", primary_pull_spec)
        with tempfile.TemporaryDirectory(prefix="iib-manifest-") as directory:
            digest_file = Path(directory) / "digest"
            run_cmd(
                buildah_manifest_cmd
                + [
                    "push",
                    "--all",
                    "--format",
                    "v2s2",
                    "--tls-verify=true",
                    "--digestfile",
                    str(digest_file),
                    primary_pull_spec,
                    f"docker://{primary_pull_spec}",
                ],
                exc_msg=f"Failed to push the manifest list to {primary_pull_spec}",
            )
            manifest_digest = (
                digest_file.read_text(encoding="utf-8").strip() if digest_file.exists() else ""
            )
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest):
            raise IIBError(
                f"Invalid manifest push digest for {primary_pull_spec}: {manifest_digest!r}"
            )

        primary_inspect = run_cmd(
            ["skopeo", "inspect", "--no-tags", f"docker://{primary_pull_spec}"],
            {"timeout": 60},
            f"Failed to inspect pushed manifest {primary_pull_spec}",
        )
        if json.loads(primary_inspect).get("Digest") != manifest_digest:
            raise IIBError(f"Primary manifest tag {primary_pull_spec} has a different digest")

        self._verify_manifest_list(
            primary_pull_spec, platform_images, pushed_digests, remote_digest=manifest_digest
        )

        # Copy the complete manifest list under each additional tag.
        for tag in _tags[1:]:
            additional_pull_spec = f"{image_name_repo}:{tag}"
            logger.info("Copying manifest list to %s", additional_pull_spec)
            run_cmd(
                [
                    "skopeo",
                    "copy",
                    "--all",
                    "--preserve-digests",
                    f"docker://{image_name_repo}@{manifest_digest}",
                    f"docker://{additional_pull_spec}",
                ],
                {"timeout": 3600},
                exc_msg=f"Failed to copy manifest list to {additional_pull_spec}",
            )
            additional_inspect = run_cmd(
                ["skopeo", "inspect", "--no-tags", f"docker://{additional_pull_spec}"],
                {"timeout": 60},
                f"Failed to inspect manifest tag {additional_pull_spec}",
            )
            if json.loads(additional_inspect).get("Digest") != manifest_digest:
                raise IIBError(f"Manifest tag {additional_pull_spec} has a different digest")

        return manifest_digest

    def build_all(self, ca_bundle_path: str | None = None) -> dict[str, Any]:
        """
        Build multi-arch image and return results.

        :param Optional[str] ca_bundle_path: path to CA bundle file for trust updates
        :return: dictionary containing build results including image name, digest, platforms, etc.
        :rtype: Dict[str, Any]
        :raises IIBError: if the build process fails
        :raises RuntimeError: if Dockerfile validation fails
        """
        logger.info("Starting multi-architecture build")

        normalized_platforms = [platform.strip() for platform in self.config.platforms]
        if len(normalized_platforms) != len(set(normalized_platforms)):
            duplicates = sorted(
                platform
                for platform in set(normalized_platforms)
                if normalized_platforms.count(platform) > 1
            )
            raise IIBError(f"Duplicate architectures: {', '.join(duplicates)}")

        # Validate Dockerfile exists
        if not self.validate_dockerfile():
            raise RuntimeError("Dockerfile validation failed")

        # Update CA trust if bundle provided
        if ca_bundle_path:
            self._update_ca_trust(ca_bundle_path)

        # Prepare system
        self._prepare_system()

        if self.config.skip_opm_cache:
            logger.info("Skipping OPM cache generation (regenerate-bundle request)")
        else:
            # Generate cache using OPM
            logger.info("Generating cache using OPM")
            catalog_dir = Path(self.config.context_path) / "configs"
            if not catalog_dir.exists():
                raise IIBError(f"Catalog directory not found at {catalog_dir}")

            logger.info(f"Found catalog directory at {catalog_dir}")

            logger.debug("Normalising permissions under %s", catalog_dir)
            # Dockerfile COPY normalizes the root destination directory to mode 0755
            # regardless of the source mode.  opm includes directory modes in its
            # cache digest, so the modes at generation time must match what will
            # appear in the final image after COPY — otherwise the runtime integrity
            # check fails.  Normalise every directory to 0755 and every file to 0644
            # so the digest is stable regardless of the source umask.
            for dirpath, _dirnames, filenames in os.walk(str(catalog_dir)):
                os.chmod(dirpath, 0o755)
                for fname in filenames:
                    os.chmod(os.path.join(dirpath, fname), 0o644)

            # OpenShift emptyDir volumes carry the setgid bit (mode 2777) and pods
            # often run with a restrictive umask (e.g. 0027), so opm creates cache
            # entries with non-standard modes (2750 dirs, 0640 files).  Dockerfile
            # COPY then normalises the root to 0755, making the runtime digest
            # diverge from the stored one.  Strip setgid from the cache mount and
            # force umask 0022 so opm writes standard 0755/0644 entries whose
            # digest survives COPY.
            cache_path = Path(self.config.cache_dir)
            if cache_path.exists():
                os.chmod(str(cache_path), 0o755)
            old_umask = os.umask(0o022)

            try:
                generate_cache_locally(
                    base_dir=self.config.context_path,
                    fbc_dir=str(catalog_dir),
                    local_cache_path=self.config.cache_dir,
                    opm_version=self.config.opm_version,
                )
            finally:
                os.umask(old_umask)

            # Copy cache into build context so Dockerfile can access it
            logger.info("Copying cache into build context")
            context_cache_dir = Path(self.config.context_path) / "cache"
            try:
                if context_cache_dir.exists():
                    shutil.rmtree(context_cache_dir)
                shutil.copytree(self.config.cache_dir, context_cache_dir)
                logger.info(f"✓ Cache copied to {context_cache_dir}")
            except OSError as e:
                logger.error(f"Failed to copy cache to build context: {e}")
                raise IIBError(f"Failed to copy cache to build context: {e}")

        # Build and verify images sequentially, then push in parallel
        platform_images = []
        for platform in self.config.platforms:
            platform_clean = platform.strip()
            platform_image = f"{self.config.image_name}-{platform_clean}"
            self._build_image(platform_clean, platform_image)
            platform_images.append(platform_image)

        # Push all per-arch images in parallel so registry layers are
        # present before manifest list creation
        logger.info("Pushing per-arch images in parallel")
        pushed_digests: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=len(platform_images)) as executor:
            futures = {executor.submit(self._push_image, img): img for img in platform_images}
            errors = {}
            for future in as_completed(futures):
                img = futures[future]
                try:
                    pushed_digests[img] = future.result()
                except Exception as e:
                    logger.error("Failed to push %s: %s", img, e)
                    errors[img] = e
            if errors:
                failed = ", ".join(sorted(errors))
                raise IIBError(f"Failed to push per-arch images: {failed}")

        # Create and push manifest
        logger.info("Creating and pushing multi-arch manifest")

        # Create and push manifest list
        digest = self._create_and_push_manifest_list(platform_images, pushed_digests)

        results = {
            "image_name": self.config.image_name,
            "digest": digest,
            "platforms": self.config.platforms,
            "platform_images": platform_images,
            "opm_version": self.config.opm_version,
        }
        if self.config.binary_image:
            results["binary_image"] = self.config.binary_image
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
    metadata = load_iib_build_metadata(metadata_path)

    is_regenerate_bundle = "package_name" in metadata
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
        cache_dir=os.environ.get("CACHE_DIR", "/var/workdir/cache"),
        commit_sha=os.environ.get("COMMIT_SHA", ""),
        opm_version=opm_version or "",
        binary_image=binary_image,
        skip_opm_cache=is_regenerate_bundle,
    )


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

    args = parser.parse_args()

    try:
        config = load_config_from_env(metadata_file_path=args.iib_build_metadata_file_path)

        # Validate required fields
        if not config.image_name or not config.commit_sha:
            raise ValueError("IMAGE name and COMMIT_SHA are required")

        # Create builder and run build
        builder = MultiArchBuilder(config)
        results = builder.build_all(args.ca_bundle)

        # Output results
        if args.output:
            with open(args.output, "w") as f:
                json.dump(results, f, indent=2)
            logger.info(f"Results written to: {args.output}")
        else:
            print(json.dumps(results, indent=2))

        logger.info("Multi-architecture build completed successfully")

    except (IIBError, ExternalServiceError, RuntimeError, ValueError) as e:
        logger.error(f"Build failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
