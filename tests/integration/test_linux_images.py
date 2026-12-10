"""Offline Buildah + OPM qualification. Run in a disposable Linux build container."""

import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from iib_workers import build_attempt, build_platforms

builder = importlib.import_module("multi-arch-builder")


@unittest.skipUnless(
    sys.platform == "linux" and os.environ.get("IIB_TEST_LINUX_BUILDS") == "1",
    "requires a disposable Linux build container with Buildah, Skopeo and bundled OPM",
)
class LinuxCatalogImages(unittest.TestCase):
    def test_four_exports_and_directory_mode_failure(self):
        self.check_catalog_images()

    @unittest.skipUnless(
        os.environ.get("IIB_TEST_TEKTON_OVERLAY") == "1",
        "requires the Task build-step security context",
    )
    def test_task_overlay(self):
        self.assertEqual(os.environ["STORAGE_DRIVER"], "overlay")
        self.assertEqual(os.geteuid(), 0)
        status = dict(
            line.split(":", 1)
            for line in Path("/proc/self/status").read_text().splitlines()
            if ":" in line
        )
        caps = int(status["CapBnd"], 16)
        self.assertFalse(caps & (1 << 21), "privileged or SYS_ADMIN-enabled test container")
        self.assertTrue(int(status["CapEff"], 16) & (1 << 31), "the build step requires SETFCAP")
        self.check_catalog_images(scratch_parent="/var/lib/containers")

    def check_catalog_images(self, scratch_parent=None):
        opm_version = os.environ.get("IIB_TEST_OPM_VERSION", "v1.48.0")
        with tempfile.TemporaryDirectory(dir=scratch_parent) as tmp:
            work = Path(tmp)
            source = work / "source"
            package = source / "configs/sample"
            package.mkdir(parents=True)
            rows = [
                {"schema": "olm.package", "name": "sample", "defaultChannel": "stable"},
                {
                    "schema": "olm.channel",
                    "package": "sample",
                    "name": "stable",
                    "entries": [{"name": "sample.v1.0.0"}],
                },
                {
                    "schema": "olm.bundle",
                    "package": "sample",
                    "name": "sample.v1.0.0",
                    "image": "example.org/iib/sample@sha256:" + "a" * 64,
                    "properties": [
                        {
                            "type": "olm.package",
                            "value": {"packageName": "sample", "version": "1.0.0"},
                        }
                    ],
                },
            ]
            (package / "catalog.json").write_text("\n".join(map(json.dumps, rows)))
            dockerfile = source / "Dockerfile"
            dockerfile.write_text(
                "FROM scratch\nCOPY configs /configs\nCOPY cache /tmp/cache\n"
                "LABEL operators.operatorframework.io.index.configs.v1=/configs\n"
            )
            generated = work / "cache"
            generated.mkdir()
            generated.chmod(0o2777)
            platforms = ["amd64", "arm64", "ppc64le", "s390x"]
            cfg = builder.BuildConfig(
                "localhost/iib-fixture:test",
                str(dockerfile),
                str(source),
                platforms,
                [],
                str(generated),
                "test",
                opm_version,
            )
            old = os.umask(0o027)
            try:
                inventory = builder.MultiArchBuilder(cfg).prepare()
            finally:
                os.umask(old)
            self.assertEqual(inventory["cache"]["."], ["directory", 0o755])
            self.assertEqual(inventory["configs"]["sample"], ["directory", 0o755])

            def build(arch, attempt=None):
                directory = attempt or work / arch
                return build_attempt(
                    cfg, arch, directory, True, None, inventory, [], builder.run_cmd
                )

            children = build_platforms(platforms, cfg.max_parallel_builds, build)
            self.assertEqual(
                [c["descriptor"]["platform"]["architecture"] for c in children], platforms
            )
            shutil.copytree(source / "configs", source / "changed")
            (source / "changed/sample").chmod(0o700)
            dockerfile.write_text(dockerfile.read_text().replace("COPY configs", "COPY changed"))
            with (
                self.assertLogs(builder.logger, level="ERROR") as logs,
                self.assertRaisesRegex(builder.IIBError, "verify catalog and cache for s390x"),
            ):
                build("s390x", work / "fault")
            self.assertIn(
                "s390x /configs/sample expected directory 0755, observed directory 0700",
                "\n".join(logs.output),
            )
            for attempt in [*platforms, "fault"]:
                directory = work / attempt
                env = {
                    **os.environ,
                    "CONTAINERS_STORAGE_CONF": str(directory / "storage.conf"),
                    "XDG_RUNTIME_DIR": str(directory / "runtime"),
                    "XDG_DATA_HOME": str(directory / "data"),
                }
                store = json.loads(subprocess.check_output(["buildah", "info"], env=env))["store"]
                self.assertEqual(Path(store["GraphRoot"]), directory / "graph")
                if scratch_parent:
                    self.assertEqual(store["GraphDriverName"], "overlay")
                self.assertFalse(
                    subprocess.check_output(["buildah", "containers", "--quiet"], env=env).strip()
                )


if __name__ == "__main__":
    unittest.main()
