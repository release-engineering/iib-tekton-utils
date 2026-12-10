import hashlib
import json
import subprocess
import threading
from pathlib import Path

import pytest


def test_default_limit_only_schedules_requested_architecture():
    from iib_workers import build_platforms

    calls = []
    assert build_platforms(["s390x"], 4, lambda a: calls.append(a) or a) == ["s390x"]
    assert calls == ["s390x"]


def test_actual_overlap_preserves_metadata_order():
    from iib_workers import build_platforms

    third_worker = threading.Event()

    def build(arch):
        if arch == "amd64":
            # The third job can only be admitted after arm64's future completes.
            assert third_worker.wait(5)
        elif arch == "s390x":
            third_worker.set()
        return arch

    arches = ["amd64", "arm64", "s390x"]
    assert build_platforms(arches, 2, build) == arches


def test_failure_drains_inflight_work():
    from iib_workers import build_platforms

    barrier = threading.Barrier(2, timeout=5)
    drained = threading.Event()

    def build(arch):
        assert arch in {"amd64", "arm64"}
        barrier.wait()
        if arch == "amd64":
            raise RuntimeError("bad modes")
        drained.set()
        return arch

    with pytest.raises(RuntimeError, match="bad modes"):
        build_platforms(["amd64", "arm64"], 2, build)
    assert drained.is_set()


@pytest.mark.parametrize("arches", [["amd64", " amd64"], [None], ["../store"], [""]])
def test_invalid_metadata_rejected(arches):
    import multi_arch_builder as builder

    with pytest.raises((ValueError, builder.IIBError)):
        builder.arches_from_metadata({"arches": arches})


@pytest.mark.parametrize("value", ["0", "5", "-1", "auto", ""])
def test_invalid_parallel_limit_rejected(value):
    from iib_workers import parallel_limit

    with pytest.raises(ValueError, match="MAX_PARALLEL_BUILDS"):
        parallel_limit(value)


def test_private_store_configuration_preserves_driver_options(tmp_path, monkeypatch):
    import tomllib

    from iib_workers import worker_environment

    conf = tmp_path / "installed.conf"
    conf.write_text(
        '[storage]\ndriver="overlay"\nimagestore="/shared/images"\n'
        '[storage.options.overlay]\nmount_program="/usr/bin/fuse-overlayfs"\n'
    )
    monkeypatch.setenv("CONTAINERS_STORAGE_CONF", str(conf))
    env = worker_environment(tmp_path / "amd64", True, "/credentials/auth.json")
    with open(env["CONTAINERS_STORAGE_CONF"], "rb") as stream:
        storage = tomllib.load(stream)["storage"]
    assert Path(storage["graphroot"]).parent == tmp_path / "amd64"
    assert Path(storage["runroot"]).parent == tmp_path / "amd64"
    assert storage.get("imagestore") != "/shared/images"
    assert storage["options"]["overlay"]["mount_program"] == "/usr/bin/fuse-overlayfs"
    assert env["REGISTRY_AUTH_FILE"] == "/credentials/auth.json"
    assert env["TMPDIR"] != env["XDG_RUNTIME_DIR"]


def test_pin_once_for_mutable_literal_base(tmp_path, build_config):
    from iib_workers import parallel_recipe

    recipe = tmp_path / "index.Dockerfile"
    recipe.write_text("FROM example.org/iib/base:v1\nCOPY configs /configs\n")
    build_config.dockerfile_path = str(recipe)
    raw = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {"platform": {"os": "linux", "architecture": arch}}
                for arch in build_config.platforms
            ],
        }
    ).encode()

    def inspect(cmd, params, message):
        assert cmd[-1] == "docker://example.org/iib/base:v1"
        params["stdout"].write(raw)

    flags = parallel_recipe(build_config, None, inspect)
    assert flags == ["--from", "example.org/iib/base@sha256:" + hashlib.sha256(raw).hexdigest()]
    assert recipe.read_text().startswith("FROM example.org/iib/base:v1")


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["skopeo"], 90),
        "received unexpected HTTP status: 503",
        "invalid status code from registry 503 (Service Unavailable)",
        "StatusCode: 429",
        "connection reset by peer",
    ],
)
def test_base_probe_retries_with_fresh_output(tmp_path, build_config, failure, monkeypatch):
    import iib_workers

    monkeypatch.setattr(iib_workers._read_base_manifest.retry, "sleep", lambda _: None)
    recipe = tmp_path / "Dockerfile"
    recipe.write_text("FROM registry.example/index:base")
    build_config.dockerfile_path = str(recipe)
    raw = json.dumps(
        {
            "manifests": [
                {"platform": {"os": "linux", "architecture": arch}}
                for arch in build_config.platforms
            ]
        }
    ).encode()
    calls = []

    def inspect(cmd, params, message):
        calls.append(cmd)
        if len(calls) == 1:
            params["stdout"].write(b"partial response")
            if isinstance(failure, str):
                raise subprocess.CalledProcessError(1, cmd, stderr=failure)
            raise failure
        params["stdout"].write(raw)

    assert iib_workers.parallel_recipe(build_config, None, inspect) == [
        "--from",
        "registry.example/index@sha256:" + hashlib.sha256(raw).hexdigest(),
    ]
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize(
    "error, attempts",
    [
        ("received unexpected HTTP status: 503", 3),
        ("unauthorized: access denied", 1),
        ("manifest unknown", 1),
    ],
)
def test_unverified_base_stops_before_workers(coordinator, monkeypatch, error, attempts):
    from unittest.mock import Mock

    import iib_workers
    import multi_arch_builder as mab

    builder, publisher = coordinator
    Path(builder.config.dockerfile_path).write_text("FROM registry.example/index:base")
    builder.config.max_parallel_builds = 1
    monkeypatch.setattr(iib_workers._read_base_manifest.retry, "sleep", lambda _: None)
    monkeypatch.setenv("TASKRUN_UID", "run")
    monkeypatch.setenv("SOURCE_ARTIFACT", "oci:example.org/catalog@sha256:" + "c" * 64)
    monkeypatch.setattr(builder, "read_inventory", dict)
    probe = Mock(side_effect=subprocess.CalledProcessError(1, ["skopeo"], stderr=error))
    monkeypatch.setattr(mab, "run_cmd", probe)
    worker = Mock()
    monkeypatch.setattr(mab, "build_attempt", worker)
    with pytest.raises(ValueError, match="registry.example/index:base"):
        builder.build_all(prepared=True)
    assert probe.call_count == attempts
    assert all(call.args[1]["check"] for call in probe.call_args_list)
    worker.assert_not_called()
    publisher.publish.assert_not_called()


@pytest.mark.parametrize(
    "digest, error", [("", "lacks Linux platforms"), ("0" * 64, "digest mismatch")]
)
def test_bad_base_index_is_terminal(tmp_path, build_config, mocker, digest, error):
    from iib_workers import parallel_recipe

    ref = "registry.example/index" + ("@sha256:" + digest if digest else ":base")
    recipe = tmp_path / "Dockerfile"
    recipe.write_text("FROM " + ref)
    build_config.dockerfile_path = str(recipe)
    probe = mocker.Mock(
        side_effect=lambda cmd, opts, msg: opts["stdout"].write(b'{"manifests":[]}')
    )
    with pytest.raises(ValueError, match=error):
        parallel_recipe(build_config, None, probe)
    probe.assert_called_once()


def test_unknown_inputs_select_serial_before_start(tmp_path, build_config):
    from iib_workers import parallel_recipe

    recipe = tmp_path / "index.Dockerfile"
    recipe.write_text("FROM scratch\nCOPY --from=$UNKNOWN /in /out\n")
    build_config.dockerfile_path = str(recipe)
    assert parallel_recipe(build_config, None, None) is None


def test_prepare_only_writes_inventory_without_publishing(
    metadata_build_context, monkeypatch, tmp_path
):
    import multi_arch_builder as mab

    path = tmp_path / "inventory.json"
    monkeypatch.setattr(mab, "INVENTORY_PATH", path, raising=False)
    monkeypatch.setattr(
        mab.MultiArchBuilder, "prepare", lambda self: {"configs": {}, "cache": {}}, raising=False
    )
    trust = []
    monkeypatch.setattr(
        mab.MultiArchBuilder, "_update_ca_trust", lambda self, path: trust.append(path)
    )
    monkeypatch.setattr("sys.argv", ["builder", "--prepare-only", "--ca-bundle", "/mnt/test-ca"])
    mab.main()
    assert trust == ["/mnt/test-ca"]
    assert "configs" in json.loads(path.read_text())


def test_missing_inventory_cannot_be_used_for_catalog(builder, tmp_path, monkeypatch):
    import multi_arch_builder as mab

    p = tmp_path / "inventory.json"
    p.write_text("{}")
    monkeypatch.setattr(mab, "INVENTORY_PATH", p, raising=False)
    with pytest.raises(ValueError, match="inventory"):
        builder.read_inventory()


def test_export_binds_built_id_and_platform(tmp_path):
    from iib_workers import IMAGE_MANIFEST, exported_image

    cfg = json.dumps(
        {"os": "linux", "architecture": "s390x", "rootfs": {"type": "layers", "diff_ids": []}}
    ).encode()
    iid = hashlib.sha256(cfg).hexdigest()
    (tmp_path / iid).write_bytes(cfg)
    manifest = {
        "schemaVersion": 2,
        "mediaType": IMAGE_MANIFEST,
        "config": {"digest": "sha256:" + iid, "size": len(cfg)},
        "layers": [],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    _, child = exported_image(tmp_path, iid, "s390x")
    assert child["descriptor"]["platform"]["architecture"] == "s390x"
    with pytest.raises(ValueError, match="unexpected platform"):
        exported_image(tmp_path, iid, "amd64")
    with pytest.raises(ValueError, match="built image ID"):
        exported_image(tmp_path, "0" * 64, "s390x")
    (tmp_path / iid).write_bytes(cfg[:-2])
    with pytest.raises(ValueError, match="corrupt"):
        exported_image(tmp_path, iid, "s390x")


def test_build_command_preserves_flags_and_uses_pinned_binary_once(build_config, tmp_path):
    from iib_workers import build_command

    build_config.binary_image = "example.org/base:mutable"
    cmd = build_command(
        build_config,
        "arm64",
        "example.org/catalog:x-arm64",
        tmp_path / "iid",
        ["--build-arg", "BINARY_IMAGE=example.org/base@fixed"],
    )
    assert cmd[:2] == ["buildah", "bud"]
    assert cmd[cmd.index("--arch") + 1] == cmd[cmd.index("--override-arch") + 1] == "arm64"
    assert cmd[cmd.index("--format") + 1] == "docker"
    assert cmd[cmd.index("--label") + 1] == "key=value"
    assert cmd.count("--build-arg") == 1 and "BINARY_IMAGE=example.org/base@fixed" in cmd
    assert cmd[cmd.index("-t") + 1] == "example.org/catalog:x-arm64"
    assert cmd[-1] == build_config.context_path
    assert "--no-cache" in cmd and "--tls-verify=true" in cmd


@pytest.fixture
def coordinator(builder, tmp_path, monkeypatch):
    from unittest.mock import Mock

    import multi_arch_builder as mab

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch")
    builder.config.dockerfile_path = str(dockerfile)
    builder.config.skip_opm_cache = True
    monkeypatch.setattr(builder, "_prepare_system", lambda: None)
    monkeypatch.setattr(mab, "registry_authfiles", list)
    pub = Mock()
    pub.publish.return_value = "sha256:" + "a" * 64
    monkeypatch.setattr(mab, "Publisher", lambda *args: pub)
    return builder, pub


def test_terminal_worker_failure_never_publishes(coordinator, monkeypatch):
    import multi_arch_builder as mab

    builder, pub = coordinator

    def fail(*args):
        raise ValueError("wrong directory mode")

    monkeypatch.setattr(mab, "build_attempt", fail)
    with pytest.raises(ValueError, match="wrong directory mode"):
        builder.build_all()
    pub.preflight.assert_called_once()
    pub.publish.assert_not_called()


def test_inconsistent_child_set_never_publishes(coordinator, monkeypatch):
    import multi_arch_builder as mab

    builder, pub = coordinator
    monkeypatch.setattr(
        mab,
        "build_attempt",
        lambda *args: {"descriptor": {"platform": {"os": "linux", "architecture": "arm64"}}},
    )
    with pytest.raises(mab.IIBError, match="Completed platforms"):
        builder.build_all()
    pub.publish.assert_not_called()


def test_transient_worker_failure_uses_fresh_attempt_and_publishes_once(coordinator, monkeypatch):
    import multi_arch_builder as mab

    builder, pub = coordinator
    attempts = []

    def worker(config, arch, work, isolated, *args):
        assert not isolated  # combined standalone invocation retains its local tags
        assert work.is_dir()
        attempts.append((arch, work))
        if len(attempts) == 1:
            raise mab.ExternalServiceError("temporary pull error")
        return {"descriptor": {"platform": {"os": "linux", "architecture": arch}}}

    monkeypatch.setattr(mab, "build_attempt", worker)
    monkeypatch.setattr(mab, "wait_exponential", lambda **kwargs: lambda state: 0)
    results = builder.build_all()
    assert [arch for arch, work in attempts] == ["amd64", "amd64", "arm64"]
    assert len({work for arch, work in attempts}) == 3
    assert results["digest"] == pub.publish.return_value
    assert results["platform_images"] == [
        f"{builder.config.image_name}-{a}" for a in results["platforms"]
    ]
    pub.publish.assert_called_once()


def test_short_base_names_do_not_use_different_registries(tmp_path, build_config):
    from iib_workers import parallel_recipe

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM team/base:v1")
    build_config.dockerfile_path = str(dockerfile)
    assert parallel_recipe(build_config, None, None) is None


def test_metadata_inside_staged_cache_is_protected(tmp_path, monkeypatch):
    import multi_arch_builder as mab

    context = tmp_path / "ctx"
    staged = context / "cache"
    staged.mkdir(parents=True)
    metadata = staged / "metadata.json"
    metadata.write_text('{"opm_version":"opm", "arches":["amd64"]}')
    monkeypatch.setenv("CONTEXT", str(context))
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "opm-output"))
    with pytest.raises(mab.IIBError, match="cache"):
        mab.load_config_from_env("cache/metadata.json")
    assert metadata.is_file()


def test_prepared_build_requires_both_tekton_provenance_fields(coordinator, monkeypatch):
    builder, pub = coordinator
    monkeypatch.delenv("TASKRUN_UID", raising=False)
    monkeypatch.setenv("SOURCE_ARTIFACT", "oci:example.org/catalog@sha256:" + "a" * 64)
    with pytest.raises(ValueError, match="TASKRUN_UID"):
        builder.build_all(prepared=True)
    pub.preflight.assert_not_called()


def test_interrupted_result_write_preserves_previous_file(tmp_path, monkeypatch):
    import multi_arch_builder as mab

    out = tmp_path / "results.json"
    out.write_text('{"previous":true}')

    def fail(fd):
        raise OSError("disk full")

    monkeypatch.setattr(mab.os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        mab.write_json(out, {"digest": "new"})
    assert json.loads(out.read_text()) == {"previous": True}
    assert list(tmp_path.iterdir()) == [out]


def test_one_prepared_arch_runs_same_path_as_four(coordinator, monkeypatch, tmp_path):
    import os
    from types import SimpleNamespace

    import multi_arch_builder as mab

    builder, pub = coordinator
    builder.config.platforms = ["s390x"]
    builder.config.max_parallel_builds = 4
    inventory_file = tmp_path / "inventory.json"
    inventory_file.write_text("{}")
    monkeypatch.setattr(mab, "INVENTORY_PATH", inventory_file)
    monkeypatch.setenv("SOURCE_ARTIFACT", "oci:example.org/catalog@sha256:" + "c" * 64)
    monkeypatch.setenv("TASKRUN_UID", "test-uid")
    monkeypatch.setattr(mab.os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY))
    original = mab.tempfile.mkdtemp

    def temp_dir(*, prefix, dir):
        return original(prefix=prefix, dir=tmp_path if dir == "/var/lib/containers" else dir)

    monkeypatch.setattr(mab.tempfile, "mkdtemp", temp_dir)
    calls = []

    def build(config, arch, work, isolated, authfile, inventory, pinned_args, run, check_cancelled):
        assert isolated
        calls.append(arch)
        return {"descriptor": {"platform": {"os": "linux", "architecture": arch}}}

    monkeypatch.setattr(mab, "build_attempt", build)
    result = builder.build_all(prepared=True)
    assert calls == result["platforms"] == ["s390x"]
    assert len(pub.publish.call_args.args[0]) == 1
    assert pub.publish.call_args.args[2]["taskrun_uid"] == "test-uid"


def test_worker_timeout_kills_and_reaps_child(mocker):
    import signal

    import multi_arch_builder as mab

    popen = mocker.patch("subprocess.Popen")
    child = popen.return_value
    child.pid = 1234
    child.communicate.side_effect = [subprocess.TimeoutExpired(["buildah"], 90), ("", "")]
    killpg = mocker.patch("os.killpg")
    with pytest.raises(subprocess.TimeoutExpired):
        mab.run_cmd(["buildah", "bud"], {"start_new_session": True, "timeout": 90})
    killpg.assert_called_once_with(1234, signal.SIGKILL)
    assert child.communicate.call_args_list == [mocker.call(timeout=90), mocker.call()]


def test_cancelled_worker_rejects_new_commands_but_allows_bounded_cleanup(mocker):
    import multi_arch_builder as mab
    from iib_workers import WorkerProcesses

    processes = WorkerProcesses()
    processes.cancel()
    popen = mocker.patch("subprocess.Popen")
    options = {"start_new_session": True, "timeout": 120}
    with pytest.raises(RuntimeError, match="cancelled"):
        mab.run_cmd(["buildah", "bud"], options, processes=processes)
    popen.assert_not_called()
    child = popen.return_value
    child.communicate.return_value = ("", "")
    child.returncode = 0
    mab.run_cmd(["buildah", "rm", "verification"], options, processes=processes)
    assert child.communicate.call_args.kwargs["timeout"] <= 5


def test_cancel_during_retry_stops_admission_and_publication(coordinator, monkeypatch, mocker):
    import iib_workers
    import multi_arch_builder as mab

    builder, publisher = coordinator
    backoff = threading.Event()
    worker = mocker.Mock(side_effect=mab.ExternalServiceError("temporary pull failure"))
    monkeypatch.setattr(mab, "build_attempt", worker)
    monkeypatch.setattr(mab, "before_sleep_log", lambda *_: lambda state: backoff.set())

    def terminate_while_waiting(*args, **kwargs):
        assert backoff.wait(timeout=5)
        raise SystemExit(143)

    monkeypatch.setattr(iib_workers, "wait", terminate_while_waiting)
    with pytest.raises(SystemExit) as exit:
        builder.build_all()
    assert exit.value.code == 143
    worker.assert_called_once()
    publisher.publish.assert_not_called()


def test_prepared_serial_override_pins_known_bases_once(coordinator, monkeypatch):
    import multi_arch_builder as mab

    builder, _ = coordinator
    builder.config.max_parallel_builds = 1
    monkeypatch.setenv("TASKRUN_UID", "run")
    monkeypatch.setenv("SOURCE_ARTIFACT", "oci:example.org/catalog@sha256:" + "c" * 64)
    monkeypatch.setattr(builder, "read_inventory", dict)

    def reached(config, authfile, run):
        raise RuntimeError("resolved before first worker")

    monkeypatch.setattr(mab, "parallel_recipe", reached)
    with pytest.raises(RuntimeError, match="resolved before first worker"):
        builder.build_all(prepared=True)


@pytest.mark.parametrize("fault", [None, "swapped", "truncated", "missing", "gzip-header", "media"])
def test_exported_layers_match_mounted_image_in_order(tmp_path, fault):
    import gzip

    from iib_workers import IMAGE_MANIFEST, exported_image

    descriptors = []
    diffs = []
    for payload in [b"base", b"catalog and cache"]:
        compressed = gzip.compress(payload)
        digest = hashlib.sha256(compressed).hexdigest()
        blob = tmp_path / digest
        blob.write_bytes(compressed)
        diffs.append("sha256:" + hashlib.sha256(payload).hexdigest())
        descriptors.append(
            {
                "size": len(compressed),
                "digest": "sha256:" + digest,
                "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
            }
        )
    if fault == "swapped":
        descriptors.reverse()
    elif fault == "truncated":
        blob.write_bytes(compressed[:-3])
    elif fault == "missing":
        blob.unlink()
    elif fault == "gzip-header":
        # Alter only the gzip timestamp. Uncompressed contents and size still match.
        header = bytearray(compressed)
        header[4] ^= 1
        blob.write_bytes(header)
    elif fault == "media":
        descriptors[0]["mediaType"] = "application/octet-stream"
    cfg = json.dumps(
        {"os": "linux", "architecture": "amd64", "rootfs": {"type": "layers", "diff_ids": diffs}}
    ).encode()
    iid = hashlib.sha256(cfg).hexdigest()
    (tmp_path / iid).write_bytes(cfg)
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": IMAGE_MANIFEST,
                "config": {"digest": "sha256:" + iid, "size": len(cfg)},
                "layers": descriptors,
            }
        )
    )
    if fault:
        with pytest.raises(ValueError, match="layer"):
            exported_image(tmp_path, iid, "amd64")
    else:
        assert exported_image(tmp_path, iid, "amd64")[1]["directory"] == tmp_path


def test_metadata_link_in_replaced_cache_is_protected(tmp_path, monkeypatch):
    import multi_arch_builder as mab

    staged = tmp_path / "cache"
    staged.mkdir()
    (tmp_path / "meta").write_text('{"opm_version":"opm", "arches":["amd64"]}')
    (staged / "meta").symlink_to("../meta")
    monkeypatch.setenv("CONTEXT", str(tmp_path))
    with pytest.raises(mab.IIBError, match="cache"):
        mab.load_config_from_env("cache/meta")


def test_dynamic_add_source_uses_serial_path(build_config, tmp_path):
    from iib_workers import parallel_recipe

    file = tmp_path / "dockerfile"
    file.write_text("FROM scratch\nARG SOURCE=https://example.org/data\nADD ${SOURCE} /data\n")
    build_config.dockerfile_path = str(file)
    assert parallel_recipe(build_config, None, None) is None


def test_standalone_scratch_cannot_be_copied_into_next_arch(coordinator, monkeypatch, tmp_path):
    import multi_arch_builder as mab

    builder, pub = coordinator
    builder.config.context_path = str(tmp_path)
    monkeypatch.setattr(mab.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mab, "build_attempt", lambda *args: pytest.fail("worker started"))
    with pytest.raises(ValueError, match="scratch"):
        builder.build_all()
    pub.publish.assert_not_called()


def test_cannot_write_results_over_build_metadata(metadata_build_context, monkeypatch):
    import multi_arch_builder as mab

    ctx = Path(metadata_build_context)
    output = ctx / ".iib-build-metadata.json"
    previous = output.read_bytes()
    monkeypatch.setattr(mab.MultiArchBuilder, "build_all", lambda *a, **kw: {})
    monkeypatch.setattr("sys.argv", ["builder", "--output", str(output)])
    with pytest.raises(SystemExit):
        mab.main()
    assert output.read_bytes() == previous


def test_native_auth_candidates_preserve_linux_default_and_split_files(monkeypatch, tmp_path):
    from iib_workers import registry_authfiles

    monkeypatch.delenv("REGISTRY_AUTH_FILE", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "docker"))
    import os

    native = Path(f"/run/containers/{os.getuid()}/auth.json")
    container_auth = tmp_path / "conf/containers/auth.json"
    docker_auth = tmp_path / "docker/config.json"
    paths = (native, container_auth, docker_auth)
    monkeypatch.setattr(Path, "is_file", lambda path: path in paths)
    assert registry_authfiles() == [str(p.resolve()) for p in paths]


def test_implicit_worker_auth_keeps_all_native_fallbacks(monkeypatch, tmp_path):
    from iib_workers import worker_environment

    monkeypatch.delenv("REGISTRY_AUTH_FILE", raising=False)
    runtime = tmp_path / "runtime"
    auth = runtime / "containers/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text('{"auths":{}}')
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    env = worker_environment(tmp_path / "arch", True, None)
    assert "REGISTRY_AUTH_FILE" not in env
    private_auth = Path(env["XDG_RUNTIME_DIR"]) / "containers/auth.json"
    assert private_auth.read_bytes() == auth.read_bytes()
    assert private_auth.is_symlink() and private_auth.samefile(auth)
