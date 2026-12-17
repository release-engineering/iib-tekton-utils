"""Exercise the parallel Task definition without a cluster."""

import hashlib
import json
import os
import re
import subprocess

import pytest

DIGEST = f"sha256:{hashlib.sha256(b'test image').hexdigest()}"
IMAGE = "example.test:5000/catalog:index"
RESULTS = {
    "IMAGE_DIGEST": DIGEST,
    "IMAGE_URL": IMAGE,
    "IMAGE_REF": f"{IMAGE}@{DIGEST}",
}


def test_task_prepares_before_build_with_same_pinned_builder(steps_by_name):
    assert list(steps_by_name) == [
        "use-trusted-artifact",
        "prepare-build-context",
        "build-multi-arch",
    ]
    prepare = steps_by_name["prepare-build-context"]
    build = steps_by_name["build-multi-arch"]
    assert build["image"] == prepare["image"]
    assert re.search(r"@sha256:[0-9a-f]{64}$", build["image"])
    assert "--prepare-only" in prepare["script"]
    assert "--build-prepared" in build["script"]
    for step in (prepare, build):
        assert step["securityContext"]["runAsUser"] == 0
        assert "--ca-bundle /mnt/trusted-ca/ca-bundle.crt" in step["script"]


def test_each_step_owns_only_its_required_mounts(spec, steps_by_name):
    expected = {
        "use-trusted-artifact": {"workdir": ("/var/workdir", False)},
        "prepare-build-context": {
            "workdir": ("/var/workdir", False),
            "cache": ("/var/workdir/cache", False),
            "shared": ("/shared", False),
            "trusted-ca": ("/mnt/trusted-ca", True),
        },
        "build-multi-arch": {
            "workdir": ("/var/workdir", True),
            "cache": ("/var/workdir/cache", True),
            "shared": ("/shared", False),
            "varlibcontainers": ("/var/lib/containers", False),
            "blob-info-cache": ("/var/lib/containers/cache", True),
            "trusted-ca": ("/mnt/trusted-ca", True),
        },
    }
    volumes = {vol["name"]: vol for vol in spec["volumes"]}
    assert volumes.get("blob-info-cache") == {"name": "blob-info-cache", "emptyDir": {}}
    for name, mounts in expected.items():
        inherited = spec["stepTemplate"].get("volumeMounts", [])
        effective = inherited + steps_by_name[name].get("volumeMounts", [])
        for volume, entry in mounts.items():
            assert [
                (m["mountPath"], m.get("readOnly", False)) for m in effective if m["name"] == volume
            ] == [entry]


def test_build_gets_worker_limit_and_provenance(spec, steps_by_name):
    limit = next(p for p in spec["params"] if p["name"] == "MAX_PARALLEL_BUILDS")
    assert (limit["type"], limit["default"]) == ("string", "4")
    env = {
        e["name"]: e["value"]
        for e in spec["stepTemplate"]["env"] + steps_by_name["build-multi-arch"].get("env", [])
    }
    assert env["MAX_PARALLEL_BUILDS"] == "$(params.MAX_PARALLEL_BUILDS)"
    assert env["TASKRUN_UID"] == "$(context.taskRun.uid)"
    assert env["SOURCE_ARTIFACT"] == "$(params.SOURCE_ARTIFACT)"


def run_build_step(steps_by_name, tmp_path, result):
    # Run the real step script, substituting Tekton's result destinations and
    # a successful builder process. Registry/build behavior has its own tests.
    result_file = tmp_path / "build-results.json"
    if result is not None:
        result_file.write_text(json.dumps(result))
    builder = tmp_path / "multi-arch-builder.py"
    builder.write_text(
        "import sys\n"
        "assert '--build-prepared' in sys.argv\n"
        f"assert sys.argv[sys.argv.index('--output') + 1] == {str(result_file)!r}\n"
    )
    script = steps_by_name["build-multi-arch"]["script"]
    script = script.replace("/usr/local/bin/multi-arch-builder.py", str(builder))
    script = script.replace("/shared/build-results.json", str(result_file))
    for name in RESULTS:
        script = script.replace(f"$(results.{name}.path)", str(tmp_path / name))
    return subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "IMAGE": IMAGE, "IIB_BUILD_METADATA_FILE_PATH": "metadata file.json"},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def valid_result():
    return {
        "image_name": IMAGE,
        "digest": DIGEST,
        "platforms": ["s390x"],
        "platform_images": [f"{IMAGE}-s390x"],
        "opm_version": "v1.48.0",
    }


def test_read_and_write_all_verified_results(steps_by_name, tmp_path, valid_result):
    proc = run_build_step(steps_by_name, tmp_path, valid_result)
    assert proc.returncode == 0, proc.stderr
    assert {name: (tmp_path / name).read_text() for name in RESULTS} == RESULTS


@pytest.mark.parametrize(
    "fields", [None, {}, {"digest": ""}, {"digest": "sha256:1"}, {"image_name": "other"}]
)
def test_missing_or_invalid_results_fail_before_any_writes(
    steps_by_name, tmp_path, valid_result, fields
):
    result = {**valid_result, **fields} if fields else fields
    assert run_build_step(steps_by_name, tmp_path, result).returncode != 0
    assert not any((tmp_path / name).exists() for name in RESULTS)


def test_result_write_error_fails_step(steps_by_name, tmp_path, valid_result):
    (tmp_path / "IMAGE_REF").mkdir()
    assert run_build_step(steps_by_name, tmp_path, valid_result).returncode != 0
