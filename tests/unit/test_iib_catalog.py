"""OPM input and output modes as observed on disk and in a mounted image."""

import json
import os
import shutil
import stat
from pathlib import Path

import iib_catalog
import pytest


@pytest.fixture
def layout(build_config, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    configs = source / "configs"
    (configs / "package" / "empty").mkdir(parents=True)
    (configs / "package" / "catalog.json").write_text("{}")
    configs.chmod(0o2770)
    (configs / "package").chmod(0o2750)
    (configs / "package" / "empty").chmod(0o700)
    (configs / "package" / "catalog.json").chmod(0o660)
    work = tmp_path / "generated"
    work.mkdir()
    work.chmod(0o2777)
    build_config.context_path = str(source)
    build_config.dockerfile_path = str(source / "Dockerfile")
    build_config.cache_dir = str(work)
    return build_config


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def opm_fixture(*, base_dir, fbc_dir, local_cache_path, opm_version):
    assert Path(fbc_dir) == Path(base_dir) / "configs"
    assert opm_version == "v1.40.0"
    configs = Path(fbc_dir)
    assert mode(configs) == 0o755
    assert mode(configs / "package") == 0o755
    assert mode(configs / "package" / "empty") == 0o755
    assert mode(configs / "package" / "catalog.json") == 0o644
    work = Path(local_cache_path)
    assert mode(work) == 0o755
    (work / "regular").touch()
    assert mode(work / "regular") == 0o644
    (work / "restricted").mkdir()
    (work / "restricted" / "cache.json").write_bytes(b"cached")
    (work / "restricted" / "cache.json").chmod(0o640)
    (work / "restricted").chmod(0o1750)


def test_preparation_records_actual_modes_and_replaces_stale_staging(layout):
    source = Path(layout.context_path)
    (source / "cache").mkdir()
    (source / "cache" / "stale").touch()
    outer_umask = os.umask(0o027)
    try:
        inventory = iib_catalog.prepare_catalog(layout, opm_fixture)
        assert os.umask(0o027) == 0o027
    finally:
        os.umask(outer_umask)
    assert json.loads(json.dumps(inventory)) == {
        "configs": {
            ".": ["directory", 0o755],
            "package": ["directory", 0o755],
            "package/empty": ["directory", 0o755],
            "package/catalog.json": ["file", 0o644],
        },
        "cache": {
            ".": ["directory", 0o755],
            "regular": ["file", 0o644],
            "restricted": ["directory", 0o1750],
            "restricted/cache.json": ["file", 0o640],
        },
    }
    assert mode(source / "cache" / "restricted") == 0o1750
    assert mode(source / "cache" / "restricted" / "cache.json") == 0o640
    assert (source / "cache" / "restricted" / "cache.json").read_bytes() == b"cached"
    assert not (source / "cache" / "stale").exists()


def test_setgid_mount_and_generated_setgid_modes(layout):
    if mode(Path(layout.cache_dir)) != 0o2777:
        pytest.skip("host filesystem clears setgid")

    def generate(**options):
        opm_fixture(**options)
        (Path(options["local_cache_path"]) / "restricted").chmod(0o2750)

    inventory = iib_catalog.prepare_catalog(layout, generate)
    assert inventory["cache"]["restricted"] == ["directory", 0o2750]
    assert mode(Path(layout.context_path) / "cache" / "restricted") == 0o2750


def test_reference_catalog_snapshot_precedes_opm_and_cache_snapshot_follows_it(layout):
    def generate(**options):
        opm_fixture(**options)
        (Path(options["fbc_dir"]) / "package").chmod(0o700)
        Path(options["local_cache_path"]).chmod(0o750)

    inventory = iib_catalog.prepare_catalog(layout, generate)
    assert inventory["configs"]["package"] == ["directory", 0o755]
    assert inventory["cache"]["."] == ["directory", 0o750]
    assert mode(Path(layout.context_path) / "cache") == 0o750


def test_bad_copy_fails_staging(layout, monkeypatch):
    original = shutil.copytree

    def bad_copy(src, dst, *args, **kwargs):
        result = original(src, dst, *args, **kwargs)
        if Path(src) == Path(layout.cache_dir):
            (Path(dst) / "restricted").chmod(0o750)
        return result

    monkeypatch.setattr(shutil, "copytree", bad_copy)
    with pytest.raises(ValueError, match=r"restricted.*1750.*0750"):
        iib_catalog.prepare_catalog(layout, opm_fixture)


def test_opm_error_restores_umask(layout):
    def fail(**kwargs):
        raise RuntimeError("OPM failed")

    outer = os.umask(0o027)
    try:
        with pytest.raises(RuntimeError, match="OPM failed"):
            iib_catalog.prepare_catalog(layout, fail)
        assert os.umask(0o027) == 0o027
    finally:
        os.umask(outer)
    assert not (Path(layout.context_path) / "cache").exists()


def test_regenerate_skips_filesystem_and_opm(build_config):
    build_config.skip_opm_cache = True
    assert iib_catalog.prepare_catalog(build_config, pytest.fail) == {}
    iib_catalog.verify_image_modes(Path("/nonexistent"), {}, {}, "s390x")


@pytest.mark.parametrize("relative", [".", "..", "cache", "cache/inside", "configs", "unrelated"])
def test_overlap_rejected_before_changing_modes(layout, relative):
    source = Path(layout.context_path)
    before = mode(source / "configs")
    layout.cache_dir = str(source / relative)
    with pytest.raises(ValueError, match="overlap"):
        iib_catalog.prepare_catalog(layout, pytest.fail)
    assert mode(source / "configs") == before


@pytest.mark.parametrize(
    "location",
    [
        "configs",
        "configs/package/catalog.json",
        "configs/linked-dir",
        "cache",
        "generated",
        "generated/alias",
    ],
)
def test_symlinks_cannot_redirect_chmod_or_generation(layout, tmp_path, location):
    source = Path(layout.context_path)
    external = tmp_path / "sentinel"
    external.mkdir()
    protected = external / "private"
    protected.touch()
    protected.chmod(0o600)
    external.chmod(0o700)
    base = tmp_path if location.startswith("generated") else source
    link = base / location
    if link.is_dir():
        shutil.rmtree(link)
    elif link.exists():
        link.unlink()
    link.symlink_to(protected if location.endswith(".json") else external)
    with pytest.raises(ValueError, match="symlink"):
        iib_catalog.prepare_catalog(layout, pytest.fail)
    assert mode(external) == 0o700
    assert mode(protected) == 0o600


@pytest.fixture
def mounted(layout, tmp_path):
    inventory = iib_catalog.prepare_catalog(layout, opm_fixture)
    root = tmp_path / "mount"
    shutil.copytree(Path(layout.context_path) / "configs", root / "data" / "operators")
    shutil.copytree(Path(layout.context_path) / "cache", root / "run" / "cache")
    config = {
        "config": {
            "WorkingDir": "/data",
            "Entrypoint": ["/bin/opm"],
            "Cmd": ["serve", "--port", "50051", "operators", "--cache-dir", "/run/cache"],
        }
    }
    return root, config, json.loads(json.dumps(inventory))


def test_verification_resolves_paths_from_effective_opm_command(mounted):
    root, config, inventory = mounted
    iib_catalog.verify_image_modes(root, config, inventory, "s390x")
    config["config"].update(
        Entrypoint=None, Cmd=["opm", "serve", "/data/operators", "--cache-dir=/run/cache"]
    )
    iib_catalog.verify_image_modes(root, config, inventory, "arm64")


def test_binaryless_index_uses_iib_cache_and_fbc_label(mounted):
    root, _, inventory = mounted
    (root / "tmp").mkdir()
    (root / "run" / "cache").rename(root / "tmp" / "cache")
    config = {
        "config": {"Labels": {"operators.operatorframework.io.index.configs.v1": "/data/operators"}}
    }
    iib_catalog.verify_image_modes(root, config, inventory, "amd64")


@pytest.mark.parametrize(
    ("path", "change", "expected", "observed"),
    [
        ("data/operators", "mode", "0755", "0770"),
        ("run/cache/restricted", "mode", "1750", "0770"),
        ("run/cache/restricted/cache.json", "mode", "0640", "0770"),
        ("data/operators/package/empty", "remove", "0755", "missing"),
        ("data/operators/package/catalog.json", "type", "file 0644", "directory"),
        ("run/cache/unexpected", "extra", "missing", "file"),
    ],
)
def test_mismatch_reports_arch_image_path_and_modes(mounted, path, change, expected, observed):
    root, config, inventory = mounted
    target = root / path
    if change == "mode":
        target.chmod(0o770)
    elif change == "remove":
        target.rmdir()
    elif change == "type":
        target.unlink()
        target.mkdir()
    else:
        target.touch()
    with pytest.raises(ValueError) as error:
        iib_catalog.verify_image_modes(root, config, inventory, "ppc64le")
    for message in ["ppc64le", f"/{path}", expected, observed]:
        assert message in str(error.value)


@pytest.mark.parametrize("symlink_path", ["data", "data/operators", "data/operators/package"])
def test_mounted_image_cannot_redirect_verification(mounted, tmp_path, symlink_path):
    root, config, inventory = mounted
    path = root / symlink_path
    external = tmp_path / "external"
    path.rename(external)
    path.symlink_to(external)
    with pytest.raises(ValueError, match="s390x.*symlink"):
        iib_catalog.verify_image_modes(root, config, inventory, "s390x")


@pytest.mark.parametrize(
    "args",
    [
        ["serve", "/../../somewhere", "--cache-dir=/run/cache"],
        ["serve", "/data/operators", "--cache-dir"],
        ["serve", "/data/operators"],
        ["serve", "/data/operators", "/ignore", "--cache-dir=/run/cache"],
    ],
)
def test_unverifiable_image_args_fail_closed(mounted, args):
    root, config, inventory = mounted
    config["config"]["Cmd"] = args
    with pytest.raises(ValueError, match="arm64"):
        iib_catalog.verify_image_modes(root, config, inventory, "arm64")


@pytest.mark.parametrize("cache", ["staged", "generated"])
def test_replacement_cannot_remove_build_recipe(layout, cache):
    directory = Path(layout.context_path) / "cache" if cache == "staged" else Path(layout.cache_dir)
    directory.mkdir(exist_ok=True)
    recipe = directory / "Dockerfile"
    recipe.write_text("FROM scratch")
    layout.dockerfile_path = str(recipe)
    with pytest.raises(ValueError, match="overlap"):
        iib_catalog.prepare_catalog(layout, pytest.fail)
    assert recipe.read_text() == "FROM scratch"


def test_empty_cache_override_cannot_clear_cwd(layout, tmp_path, monkeypatch):
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    layout.cache_dir = ""
    with pytest.raises(ValueError, match="cache directory"):
        iib_catalog.prepare_catalog(layout, pytest.fail)


def test_prepare_detaches_hardlinks_before_normalizing(layout, tmp_path):
    outside = tmp_path / "restored.yaml"
    outside.write_bytes(b"schema: olm.package\n")
    outside.chmod(0o640)
    original = outside.stat()
    catalog = Path(layout.context_path) / "configs"
    for name in ("first.yaml", "second.yaml"):
        os.link(outside, catalog / name)

    def generate(**options):
        for name in ("first.yaml", "second.yaml"):
            entry = catalog / name
            assert mode(entry) == 0o644
            assert not entry.samefile(outside)
            assert entry.read_bytes() == outside.read_bytes()
            assert entry.stat().st_mtime_ns == original.st_mtime_ns
            assert (entry.stat().st_uid, entry.stat().st_gid) == (original.st_uid, original.st_gid)
        opm_fixture(**options)

    inventory = iib_catalog.prepare_catalog(layout, generate)
    assert inventory["configs"]["first.yaml"] == ["file", 0o644]
    assert outside.stat().st_ino == original.st_ino
    assert mode(outside) == 0o640
    assert outside.read_bytes() == b"schema: olm.package\n"


def test_failed_hardlink_replacement_preserves_both_names(layout, tmp_path, monkeypatch):
    outside = tmp_path / "restored.yaml"
    outside.write_bytes(b"original")
    outside.chmod(0o640)
    alias = Path(layout.context_path) / "configs" / "linked.yaml"
    os.link(outside, alias)
    before = set(alias.parent.iterdir())

    def fail_replace(src, dst):
        assert Path(src).parent == alias.parent
        raise OSError("replacement failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replacement failed"):
        iib_catalog.prepare_catalog(layout, pytest.fail)
    assert alias.samefile(outside)
    assert alias.read_bytes() == b"original" and mode(outside) == 0o640
    assert set(alias.parent.iterdir()) == before


def test_stale_staged_directory_links_do_not_remove_external_contents(layout, tmp_path):
    staged = Path(layout.context_path) / "cache"
    staged.mkdir()
    external = tmp_path / "persistent"
    external.mkdir()
    (external / "state").write_text("preserved")
    (staged / "link").symlink_to(external)
    iib_catalog.prepare_catalog(layout, opm_fixture)
    assert (external / "state").read_text() == "preserved"
    assert not (staged / "link").exists()


@pytest.mark.parametrize(
    "image_config",
    [
        {"config": {"Labels": []}},
        {"config": {"Labels": "no catalog path"}},
        {
            "config": {
                "Entrypoint": ["/bin/opm"],
                "Cmd": ["serve", "dir", "--cache-dir=cache"],
                "WorkingDir": 7,
            }
        },
    ],
)
def test_invalid_config_fails_with_architecture(mounted, image_config):
    root, _, inventory = mounted
    with pytest.raises(ValueError, match="amd64"):
        iib_catalog.verify_image_modes(root, image_config, inventory, "amd64")


@pytest.mark.parametrize(
    "image, error, message",
    [
        ({}, ValueError, "amd64 missing image configuration"),
        ({"config": []}, TypeError, "amd64 image configuration must be a JSON object"),
    ],
)
def test_missing_or_malformed_config(mounted, image, error, message):
    root, _, inventory = mounted
    with pytest.raises(error, match=message):
        iib_catalog.verify_image_modes(root, image, inventory, "amd64")


def test_relative_symlinks_preserve_link_modes_and_literal_targets(layout, tmp_path):
    configs = Path(layout.context_path) / "configs"
    (configs / "alias.json").symlink_to("package/catalog.json")
    generated = Path(layout.cache_dir)

    def generate(**options):
        opm_fixture(**options)
        (generated / "alias").symlink_to("restricted")
        (generated / "restricted" / "data").symlink_to("../regular")

    inventory = iib_catalog.prepare_catalog(layout, generate)
    assert inventory["configs"]["alias.json"] == [
        "symlink",
        mode(configs / "alias.json"),
        "package/catalog.json",
    ]
    staged = configs.parent / "cache"
    assert (staged / "alias").is_symlink()
    assert os.readlink(staged / "alias") == "restricted"
    assert os.readlink(staged / "restricted" / "data") == "../regular"
    assert "alias/cache.json" not in inventory["cache"]

    root = tmp_path / "mount"
    shutil.copytree(configs, root / "configs", symlinks=True)
    shutil.copytree(staged, root / "tmp" / "cache", symlinks=True)
    config = {
        "config": {"Entrypoint": ["opm"], "Cmd": ["serve", "/configs", "--cache-dir=/tmp/cache"]}
    }
    iib_catalog.verify_image_modes(root, config, inventory, "amd64")
    alias = root / "tmp" / "cache" / "alias"
    alias.unlink()
    alias.symlink_to("regular")
    with pytest.raises(ValueError, match="amd64.*alias.*restricted.*regular"):
        iib_catalog.verify_image_modes(root, config, inventory, "amd64")


@pytest.mark.parametrize("target", ["broken", "alias", "../../generated", "/nonexistent"])
def test_invalid_relative_symlinks_fail_preparation(layout, target):
    (Path(layout.context_path) / "configs" / "alias").symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        iib_catalog.prepare_catalog(layout, pytest.fail)


def test_recipe_symlink_hopping_through_staged_cache_survives_rejected_prepare(layout):
    context = Path(layout.context_path)
    staged = context / "cache"
    staged.mkdir(exist_ok=True)
    (context / "recipe").write_text("FROM scratch")
    (staged / "alias").symlink_to("../recipe")
    dockerfile = context / "linked-recipe"
    dockerfile.symlink_to("cache/alias")
    layout.dockerfile_path = str(dockerfile)
    with pytest.raises(ValueError, match="overlap"):
        iib_catalog.prepare_catalog(layout, pytest.fail)
    assert dockerfile.read_text() == "FROM scratch"
