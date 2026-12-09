"""
Tests for Containerfile.iib-build-task.

The Containerfile is not built during the test run (there is no container
runtime in CI), so these tests validate the supply-chain properties of the
binary downloads directly from the file contents.
"""

import re
from pathlib import Path

import pytest

CONTAINERFILE_PATH = Path(__file__).parent.parent.parent / "Containerfile.iib-build-task"

ORAS_SHA256_RE = re.compile(r"^ARG ORAS_SHA256=([0-9a-f]{64})$", re.MULTILINE)


@pytest.fixture(scope="module")
def containerfile():
    """Return the contents of the build-task Containerfile."""
    assert CONTAINERFILE_PATH.exists(), f"Containerfile not found at {CONTAINERFILE_PATH}"
    return CONTAINERFILE_PATH.read_text()


class TestOrasDownload:
    def test_oras_sha256_is_declared(self, containerfile):
        assert ORAS_SHA256_RE.search(containerfile), (
            "ORAS_SHA256 must be declared as a 64-character hex digest"
        )

    def test_oras_download_fails_on_http_errors(self, containerfile):
        assert re.search(r"curl -fsSL -o oras\.tar\.gz ", containerfile), (
            "ORAS download must use curl -fsSL"
        )
        assert not re.search(r"curl -s -L -o oras\.tar\.gz ", containerfile), (
            "ORAS download must not silently swallow HTTP errors"
        )

    def test_oras_archive_is_verified_before_extraction(self, containerfile):
        verify = 'echo "${ORAS_SHA256}  oras.tar.gz" | sha256sum --check --status'
        assert verify in containerfile, "ORAS archive must be checksum-verified"
        assert containerfile.index(verify) < containerfile.index("tar -xzf oras.tar.gz"), (
            "ORAS archive must be verified before it is extracted"
        )
