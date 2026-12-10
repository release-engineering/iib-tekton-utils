"""Process-group and namespace-helper checks using real child processes."""

import importlib
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("IIB_TEST_WORKER_PROCESSES") != "1",
    reason="enable the Linux process integration suite with IIB_TEST_WORKER_PROCESSES=1",
)


def test_worker_timeout_reaps_its_process_group():
    import multi_arch_builder as mab

    # A sleeping grandchild inherits the output pipe. Killing only its parent would
    # leave communicate() blocked until the grandchild exits.
    cmd = [
        sys.executable,
        "-c",
        (
            "import subprocess,sys,time; "
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)']);time.sleep(15)"
        ),
    ]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        mab.run_cmd(cmd, {"start_new_session": True, "timeout": 0.5})
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("uid", [0, 1000])
@pytest.mark.parametrize("catalog_mode", [0o755, 0o700])
def test_worker_verifies_inside_mount_namespace_and_removes_container(
    build_config, tmp_path, monkeypatch, catalog_mode, uid
):
    import iib_workers
    import multi_arch_builder as mab

    mount = tmp_path / "mounted root"
    (mount / "configs").mkdir(parents=True)
    (mount / "configs").chmod(catalog_mode)
    (mount / "tmp/cache").mkdir(parents=True)
    (mount / "tmp/cache").chmod(0o755)
    inventory = {name: {".": ["directory", 0o755]} for name in ("configs", "cache")}
    image = {"config": {"Labels": {"operators.operatorframework.io.index.configs.v1": "/configs"}}}
    iid = "f" * 64
    child = {"descriptor": {"platform": {"architecture": "arm64"}}}
    monkeypatch.setattr(iib_workers, "exported_image", lambda *args: (image, child))
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    fake = tmp_path / "buildah"
    fake.write_text(
        "#!/bin/sh\n"
        'test "$2" = working-container || exit 1\n'
        'echo "$1" >> "$VERIFY_LOG"\n'
        'case "$1" in mount) echo "$TEST_ROOT";; umount) exit 0;; *) exit 1;; esac\n'
    )
    fake.chmod(0o755)
    audit = tmp_path / "mount.log"
    removed = []
    work = tmp_path / "attempt"

    def run(cmd, params, msg):
        assert params["env"]["CONTAINERS_STORAGE_CONF"] == str(work / "storage.conf")
        if cmd[:2] == ["buildah", "bud"]:
            Path(cmd[cmd.index("--iidfile") + 1]).write_text(iid)
        elif cmd[:2] == ["skopeo", "copy"]:
            pass
        elif cmd[:2] == ["buildah", "from"]:
            assert cmd[-1] == iid
            return "working-container\n"
        elif cmd[:2] == ["buildah", "unshare"] or cmd[0] == "unshare":
            prefix = (
                ["buildah", "unshare"]
                if uid
                else ["unshare", "--mount", "--map-users=all", "--map-groups=all"]
            )
            assert cmd[: len(prefix)] == prefix
            env = {
                **params["env"],
                "TEST_ROOT": str(mount),
                "VERIFY_LOG": str(audit),
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            }
            result = subprocess.run(
                cmd[len(prefix) :],
                env=env,
                stdin=params["stdin"],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                raise mab.IIBError(result.stderr)
        elif cmd[:2] == ["buildah", "rm"]:
            removed.append(cmd[2])
        else:
            pytest.fail(f"Unexpected command outside the mount namespace: {cmd}")
        return ""

    def build():
        return iib_workers.build_attempt(
            build_config, "arm64", work, True, None, inventory, [], run
        )

    if catalog_mode == 0o755:
        assert build() == child
    else:
        with pytest.raises(
            mab.IIBError, match="arm64 /configs expected directory 0755, observed directory 0700"
        ):
            build()
    assert removed == ["working-container"]
    assert audit.read_text().splitlines() == ["mount", "umount"]


def fixture_coordinator():
    """Run the real build coordinator. Substitute the pod mounts, registry and worker payload."""
    mab = importlib.import_module("multi-arch-builder")
    cfg = mab.BuildConfig(
        "example.test/build:tag",
        "Dockerfile",
        "source",
        ["amd64", "arm64", "s390x"],
        [],
        "cache",
        "abc",
        "opm",
        max_parallel_builds=int(os.environ["LIMIT"]),
    )
    builder = mab.MultiArchBuilder(cfg)
    publisher = Mock()
    publisher.publish.side_effect = lambda *args: Path("published").touch()
    original_mkdtemp = tempfile.mkdtemp

    def work(config, arch, directory, isolated, authfile, inventory, pins, run, check_cancelled):
        run(
            [sys.executable, __file__, "--worker", arch], {"start_new_session": True, "timeout": 60}
        )
        return {"descriptor": {"platform": {"os": "linux", "architecture": arch}}}

    with (
        patch.object(mab, "main", lambda: builder.build_all(prepared=True)),
        patch.object(mab, "build_attempt", work),
        patch.object(builder, "_prepare_system"),
        patch.object(builder, "read_inventory", return_value={}),
        patch.object(mab, "Publisher", return_value=publisher),
        patch.object(os, "statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)),
        patch.object(
            tempfile, "mkdtemp", lambda **kw: original_mkdtemp(prefix=kw["prefix"], dir=".")
        ),
    ):
        mab.cli()


def fixture_worker(arch):
    def terminate(*_):
        Path(arch + ".term").touch()
        if arch == "amd64":
            sys.exit(0)
        # The second worker requires escalation even after receiving TERM.

    signal.signal(signal.SIGTERM, terminate)
    Path(arch + ".pid").write_text(str(os.getpid()))
    subprocess.Popen(
        [sys.executable, __file__, "--child", arch],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(60)


def fixture_child(arch):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path(arch + ".child").write_text(str(os.getpid()))
    time.sleep(60)


@pytest.mark.parametrize("limit", [1, 2])
def test_sigterm_to_build_step_stops_workers_before_publication(task, tmp_path, limit):
    import multi_arch_builder as mab

    task_dir = Path(mab.__file__).parent
    step = next(s for s in task["spec"]["steps"] if s["name"] == "build-multi-arch")
    (tmp_path / "Dockerfile").write_text("FROM scratch")
    script = step["script"].replace(
        "/usr/local/bin/multi-arch-builder.py", str(Path(__file__).resolve())
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(task_dir) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "TASKRUN_UID": "run",
        "SOURCE_ARTIFACT": "oci:example.test/source@sha256:" + "c" * 64,
        "LIMIT": str(limit),
        "IIB_BUILD_METADATA_FILE_PATH": "metadata.json",
    }
    # The venv interpreter also needs to be used by the step's python3 invocation.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    with subprocess.Popen(
        ["bash", "-c", script], cwd=tmp_path, env=env, start_new_session=True
    ) as proc:
        try:
            deadline = time.monotonic() + 10
            while len(list(tmp_path.glob("*.child"))) != limit:
                assert proc.poll() is None and time.monotonic() < deadline, "workers did not start"
                time.sleep(0.02)
            proc.terminate()
            assert proc.wait(timeout=8) == 128 + signal.SIGTERM
            assert len(list(tmp_path.glob("*.term"))) == limit
            assert len(list(tmp_path.glob("*.pid"))) == limit
            assert not (tmp_path / "published").exists()
            for marker in [*tmp_path.glob("*.pid"), *tmp_path.glob("*.child")]:
                status = Path("/proc") / marker.read_text() / "stat"
                deadline = time.monotonic() + 2
                while status.exists():
                    try:
                        if status.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                            break
                    except FileNotFoundError:
                        break
                    assert time.monotonic() < deadline, f"{marker.name} still running"
                    time.sleep(0.02)
        finally:
            for group in [proc.pid, *(int(p.read_text()) for p in tmp_path.glob("*.pid"))]:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    if sys.argv[1] == "--worker":
        fixture_worker(sys.argv[2])
    elif sys.argv[1] == "--child":
        fixture_child(sys.argv[2])
    elif sys.argv[1] == "--build-prepared":
        fixture_coordinator()
