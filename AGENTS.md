# iib-tekton-utils

Tekton task for building multi-architecture Operator Index Images (IIB) using Python orchestration with buildah.

## What This Does

Builds container images for OLM file-based catalogs across multiple architectures (amd64, arm64, ppc64le, s390x), generates OPM cache, and pushes multi-arch manifest lists.

## Tech Stack

- Python 3.12+ (orchestration)
- Tekton Tasks (Kubernetes CI/CD)
- Buildah (container builds)
- OPM (Operator Package Manager)
- pytest (testing)

## Key Files

- `task/iib-image-builder-oci-ta/iib-image-builder-oci-ta.yaml` - Tekton Task definition
- `task/iib-image-builder-oci-ta/multi-arch-builder.py` - Python build orchestrator (coordinator)
- `task/iib-image-builder-oci-ta/iib_catalog.py` - Catalog preparation, symlink safety checks, OPM cache verification
- `task/iib-image-builder-oci-ta/iib_publish.py` - Registry publication, manifest list creation and push
- `task/iib-image-builder-oci-ta/iib_workers.py` - Worker process management, parallel builds via ThreadPoolExecutor
- `Containerfile.iib-build-task` - Container image for the build task
- `pyproject.toml` - Project config and test dependencies
- `tox.ini` - Test and lint orchestration (pytest, ruff, yamllint, bandit, hadolint)

## Directory Structure

```
task/iib-image-builder-oci-ta/
  iib-image-builder-oci-ta.yaml      # Tekton Task definition
  multi-arch-builder.py              # Coordinator: config, CLI, orchestration
  iib_catalog.py                     # Catalog prep, mode normalization, image verification
  iib_publish.py                     # Registry publish, manifest list, digest verification
  iib_workers.py                     # Worker processes, parallel builds, export verification
tests/
  conftest.py                        # Shared fixtures, module loader for hyphenated filename
  unit/
    test_multi_arch_builder.py       # Unit tests for coordinator
    test_iib_catalog.py              # Unit tests for catalog preparation
    test_iib_publish.py              # Unit tests for registry publication
    test_iib_workers.py              # Unit tests for worker processes
  integration/
    test_linux_images.py             # Offline Buildah + OPM qualification
    test_worker_processes.py         # Process-group and namespace-helper checks
  tekton/
    test_iib_image_builder_task.py   # YAML structure validation
.github/workflows/                   # CI workflows
```

## Commands

```bash
# Install test dependencies
pip install ".[test]"

# Run all checks (tests, ruff, yamllint) — same as CI
pip install tox && tox

# Run individual tox environments
tox -e unit          # unit tests
tox -e tekton        # Tekton YAML validation tests
tox -e process       # Linux worker process integration tests
tox -e ruff          # Python lint
tox -e ruff-format   # Python format check
tox -e yamllint      # YAML lint
tox -e bandit        # Python security scan
tox -e hadolint      # Containerfile lint

# Run all tests (without tox)
pytest

# Run unit tests only
pytest tests/unit/

# Run Tekton task validation tests only
pytest tests/tekton/

# Run integration tests (requires Linux)
pytest tests/integration/test_worker_processes.py

# Single-file lint (fast feedback)
ruff check task/iib-image-builder-oci-ta/multi-arch-builder.py

# Single-file type check
mypy task/iib-image-builder-oci-ta/multi-arch-builder.py

# Build container image
buildah build -f Containerfile.iib-build-task -t iib-build-task:latest .

# Setup pre-commit hooks
pip install pre-commit && pre-commit install
```

## Pattern References

- **Adding a new Tekton parameter**: Follow pattern in `task/iib-image-builder-oci-ta/iib-image-builder-oci-ta.yaml` params section (starts at line 16)
- **Adding retry logic**: See `build()` closure with tenacity `@retry` in `MultiArchBuilder.build_all()`, or `_read_base_manifest()` in `iib_workers.py` for standalone retry
- **Adding a new test class**: Follow `TestRunCmd` pattern in `tests/unit/test_multi_arch_builder.py`
- **Adding a worker function**: Follow `build_attempt()` in `iib_workers.py` for the per-architecture build pattern
- **Adding registry operations**: Follow `Publisher` class pattern in `iib_publish.py`

## Architecture Notes

### Coordinator/Worker Pattern

`MultiArchBuilder` in `multi-arch-builder.py` is the coordinator. It delegates to three specialized modules:

- **`iib_catalog.py`** — `prepare_catalog()` normalizes file modes, runs OPM cache generation, and inventories the catalog and cache trees. `verify_image_modes()` runs inside a worker's mount namespace to compare the built image's filesystem against the prepared inventory.
- **`iib_publish.py`** — `Publisher` class handles registry interactions: preflight tag checks, child manifest upload via skopeo, manifest list construction and push via ORAS, and digest-level verification after each write. Uses retry with exponential backoff for transient registry errors.
- **`iib_workers.py`** — `WorkerProcesses` manages subprocess lifecycle with `start_new_session` for process-group isolation and signal-based cancellation (SIGTERM → SIGKILL). `build_platforms()` uses `ThreadPoolExecutor` to run up to `MAX_PARALLEL_BUILDS` (1-4) workers concurrently, admitting queued architectures as slots free. `build_attempt()` performs the full per-architecture cycle: environment setup, buildah build, skopeo export, layer-by-layer verification, and optional catalog mode verification.

### Build Flow

1. **Prepare** (`MultiArchBuilder.prepare()`) — Validate Dockerfile, run `prepare_catalog()` to normalize catalog modes and generate OPM cache
2. **Build** (`MultiArchBuilder.build_all()`) — Optionally runs in two-phase mode (`--prepare-only` / `--build-prepared`). Resolves base image digests via `parallel_recipe()`, runs `build_platforms()` with per-arch `build_attempt()` workers
3. **Publish** (`Publisher.publish()`) — Upload child manifests, construct and push manifest list, verify all digests, tag commit and image references

### Key Design Decisions

- Process isolation: workers use `start_new_session=True` so buildah subprocesses form their own process group, enabling clean signal-based cancellation
- Two-phase build: `--prepare-only` prepares catalog and writes inventory to `/shared/catalog-inventory.json`; `--build-prepared` reads it back, enabling Tekton step separation
- Retry logic via tenacity for buildah operations (in `build_all()`) and base image inspection (in `iib_workers.py`)
- Exception hierarchy: `IIBBaseException` > `IIBError`, `ExternalServiceError`; `RegistryError` in `iib_publish.py`
- Tests use `conftest.py` to load hyphenated `multi-arch-builder.py` via importlib

## Test Coverage

- Unit tests mock all subprocess/filesystem calls (no container runtime needed)
- Tekton tests validate YAML structure with pyyaml (no cluster needed)
- Integration tests (`tests/integration/`) validate worker process behavior on Linux with real child processes
- Key fixtures: `build_config`, `builder`, `sample_iib_metadata`, `metadata_build_context` (in `conftest.py`)
