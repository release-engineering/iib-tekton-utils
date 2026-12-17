"""Prepare the OPM inputs once and compare their modes with each finished image."""

import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)


def path_uses_directory(path, directories):
    """A cache replacement can break an intermediate symlink even if its target survives."""
    path = Path(path).absolute()
    current = Path(path.anchor)
    pending = list(reversed(path.parts[1:]))
    hops = 0
    while pending:
        part = pending.pop()
        current = current.parent if part == ".." else current / part
        if any(current.is_relative_to(directory) for directory in directories):
            return True
        if current.is_symlink():
            hops += 1
            if hops > 40:
                raise ValueError(f"Too many symlinks resolving {path}")
            target = current.readlink()
            current = Path(target.anchor) if target.is_absolute() else current.parent
            pending.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    return False


def _check_path(path, operation):
    """Reject symlinks in every component before using this path on the host."""
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError(f"{operation} encountered symlink at {component}")
    return path.resolve()


def _entry_type(mode):
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "symlink"
    return "special file"


def _normalize_hardlink(path, attributes, mode):
    # Keep the restored inode intact until its private replacement is ready.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        replacement = Path(temp.name)
    try:
        shutil.copyfile(path, replacement)
        owner = replacement.stat()
        if (owner.st_uid, owner.st_gid) != (attributes.st_uid, attributes.st_gid):
            os.chown(replacement, attributes.st_uid, attributes.st_gid)
        shutil.copystat(path, replacement)
        replacement.chmod(mode)
        os.replace(replacement, path)
    finally:
        replacement.unlink(missing_ok=True)


def _inventory(root, *, normalize=False, preparing=False):
    """Inventory roots, files and empty directories without following symlinks."""
    entries = {}
    pending = [root]
    while pending:
        path = pending.pop()
        attributes = path.lstat()
        kind = _entry_type(attributes.st_mode)
        relative = path.relative_to(root).as_posix()
        bits = stat.S_IMODE(attributes.st_mode)
        if kind == "symlink":
            target = os.readlink(path)
            if preparing:
                try:
                    internal = path.resolve(strict=True).is_relative_to(root)
                except (OSError, RuntimeError):
                    internal = False
                if path == root or os.path.isabs(target) or not internal:
                    raise ValueError(f"Unsafe symlink at {path} pointing to {target}")
            entries[relative] = [kind, bits, target]
            continue
        if preparing and kind not in {"directory", "file"}:
            raise ValueError(f"Cannot prepare {kind} at {path}")

        if normalize:
            target = 0o755 if kind == "directory" else 0o644
            if bits != target:
                # Avoid changing other names of an inode outside the catalog.
                if kind == "file" and attributes.st_nlink > 1:
                    _normalize_hardlink(path, attributes, target)
                else:
                    os.chmod(path, target, follow_symlinks=False)
                bits = stat.S_IMODE(path.lstat().st_mode)
                if bits != target:
                    raise ValueError(f"{path} expected mode {target:04o}, observed {bits:04o}")

        entries[relative] = [kind, bits]
        if kind == "directory":
            pending.extend(path.iterdir())
    return entries


def _description(entry):
    if entry is None:
        return "missing"
    kind, bits, *targets = entry
    return f"{kind} {bits:04o}" + (f" -> {targets[0]}" if targets else "")


def _compare(expected, observed, location, operation):
    if expected != observed:
        for key in sorted(expected.keys() | observed.keys()):
            before = expected.get(key)
            after = observed.get(key)
            if before != after:
                raise ValueError(
                    f"{operation} {location / key} expected {_description(before)}, "
                    f"observed {_description(after)}"
                )


def prepare_catalog(config, generate_cache):
    """Return the catalog modes at OPM invocation and cache modes at OPM exit."""
    if config.skip_opm_cache:
        return {}

    if not config.cache_dir:
        raise ValueError("Generated cache directory is empty")
    context = _check_path(Path(config.context_path).absolute(), "Build context")
    generated = _check_path(Path(config.cache_dir).absolute(), "Generated cache")
    catalog = _check_path(context / "configs", "Catalog")
    staged = _check_path(context / "cache", "Staged cache")
    if generated.is_relative_to(context) or context.is_relative_to(generated):
        raise ValueError(f"Generated cache {generated} overlaps build context {context}")
    dockerfile = Path(config.dockerfile_path).absolute()
    if path_uses_directory(dockerfile, (staged, generated)):
        raise ValueError(f"Cache replacement overlaps Dockerfile {dockerfile}")
    if not catalog.is_dir():
        raise ValueError(f"Catalog directory not found at {catalog}")

    # The callback clears the existing contents but preserves the cache mount itself.
    if generated.exists():
        if not generated.is_dir():
            raise ValueError(f"Generated cache must be a directory at {generated}")
        _inventory(generated, preparing=True)
    else:
        generated.mkdir(parents=True)
    os.chmod(generated, 0o755, follow_symlinks=False)
    logger.info("Normalizing catalog permissions and recording the config inventory")
    configs = _inventory(catalog, normalize=True, preparing=True)
    previous_umask = os.umask(0o022)
    try:
        generate_cache(
            base_dir=str(context),
            fbc_dir=str(catalog),
            local_cache_path=str(generated),
            opm_version=config.opm_version,
        )
    finally:
        os.umask(previous_umask)
    logger.info("Staging the generated OPM cache and checking its permissions")
    cache = _inventory(generated, preparing=True)
    if staged.exists():
        shutil.rmtree(staged)
    shutil.copytree(generated, staged, symlinks=True)
    _compare(cache, _inventory(staged), staged, "Staged cache")
    return {"configs": configs, "cache": cache}


def _opm_paths(config, arch):
    """Read the executable form of the image's command, including entrypoint args."""
    command = []
    for key in ("Entrypoint", "Cmd"):
        args = config.get(key)
        if args is not None:
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError(f"{arch} invalid image {key}")
            command.extend(args)

    if not command:
        # IIB's FROM scratch recipe has no executable. Consumers use its FBC
        # location label and the /tmp/cache directory from that recipe.
        labels = config.get("Labels") or {}
        if not isinstance(labels, dict):
            raise ValueError(f"{arch} invalid image Labels")
        catalog = labels.get("operators.operatorframework.io.index.configs.v1")
        if isinstance(catalog, str) and catalog:
            return catalog, "/tmp/cache"
    if len(command) < 2 or PurePosixPath(command[0]).name != "opm" or command[1] != "serve":
        raise ValueError(f"{arch} cannot determine catalog paths from the image command")

    positionals = []
    cache = None
    arguments = iter(command[2:])
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        if flag == "--":
            positionals.extend(arguments)
            break
        if flag == "--cache-dir":
            cache = value if separator else next(arguments, None)
        elif flag in {"--port", "-p", "--pprof-addr", "--termination-log", "-t"}:
            if not separator and next(arguments, None) is None:
                raise ValueError(f"{arch} missing OPM value for {flag}")
        elif flag.startswith("-"):
            # Other serve flags are booleans or name=value options. An
            # ambiguous extra positional argument is caught below.
            continue
        else:
            positionals.append(argument)
    if len(positionals) != 1 or not positionals[0] or not cache:
        raise ValueError(
            f"{arch} cannot determine catalog and cache paths from opm serve arguments"
        )
    return positionals[0], cache


def verify_image_modes(root: Path, image_config: dict, inventory: dict, arch: str) -> None:
    """Compare OPM's expected trees with the filesystem mounted by the image worker."""
    if not inventory:
        return
    if inventory.keys() != {"configs", "cache"}:
        raise ValueError(f"{arch} incomplete prepared inventory")
    config = image_config.get("config")
    if config is None:
        raise ValueError(f"{arch} missing image configuration")
    if not isinstance(config, dict):
        raise TypeError(f"{arch} image configuration must be a JSON object")
    catalog, cache = _opm_paths(config, arch)
    working_dir = config.get("WorkingDir") or "/"
    if not isinstance(working_dir, str) or not working_dir.startswith("/"):
        raise ValueError(f"{arch} invalid image WorkingDir")
    root = _check_path(root.absolute(), f"{arch} mounted image")
    for key, arg in (("configs", catalog), ("cache", cache)):
        location = PurePosixPath(working_dir) / arg
        if not location.is_absolute() or ".." in location.parts:
            raise ValueError(f"{arch} invalid OPM {key} path {location}")
        path = root.joinpath(*location.parts[1:])
        # Check ancestors independently. A symlink at the leaf is recorded by
        # lstat and reported as a mismatch against the expected root directory.
        if path != root:
            _check_path(path.parent, f"{arch} inspecting {location}")
        try:
            observed = _inventory(path)
        except (FileNotFoundError, NotADirectoryError):
            observed = {}
        expected = inventory[key]
        if not isinstance(expected, dict) or "." not in expected:
            raise ValueError(f"{arch} incomplete prepared {key} inventory")
        _compare(expected, observed, location, arch)


if __name__ == "__main__":
    # Both Buildah calls and the filesystem walk share this worker's namespace.
    container, arch = sys.argv[1:]
    payload = json.load(sys.stdin)
    root = Path(subprocess.check_output(["buildah", "mount", container], text=True).strip())
    try:
        if not root.is_absolute() or root == Path("/"):
            sys.exit(f"{arch} mount returned an invalid root")
        verify_image_modes(root, payload["image"], payload["inventory"], arch)
    except (TypeError, ValueError, OSError) as exc:
        sys.exit(str(exc))
    finally:
        subprocess.run(["buildah", "umount", container], check=True)
