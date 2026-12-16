# iib-tekton-utils

Tekton tasks and supporting tooling for building multi-architecture Operator Index Images using [IIB](https://github.com/release-engineering/iib) and [buildah](https://buildah.io/).

## Repository layout

```
.
├── Containerfile.iib-build-task          # Container image used by the Tekton task
├── pyproject.toml                        # Project metadata and test dependencies
├── task/
│   └── iib-image-builder-oci-ta/
│       ├── iib-image-builder-oci-ta.yaml # Tekton Task definition
│       ├── multi-arch-builder.py         # Coordinator: config, CLI, orchestration
│       ├── iib_catalog.py               # Catalog prep, mode normalization, OPM cache
│       ├── iib_publish.py               # Registry publish, manifest list via ORAS
│       ├── iib_workers.py               # Worker processes, parallel builds
│       └── README.md                     # Task-specific usage docs
└── tests/
    ├── conftest.py                        # Shared fixtures and module loader
    ├── unit/
    │   ├── test_multi_arch_builder.py    # Unit tests for coordinator
    │   ├── test_iib_catalog.py           # Unit tests for catalog preparation
    │   ├── test_iib_publish.py           # Unit tests for registry publication
    │   └── test_iib_workers.py           # Unit tests for worker processes
    ├── integration/
    │   ├── test_linux_images.py          # Offline Buildah + OPM qualification
    │   └── test_worker_processes.py      # Process-group and namespace checks
    └── tekton/
        └── test_iib_image_builder_task.py # Structural tests for the Tekton task YAML
```

## Task overview

`iib-image-builder-oci-ta` builds Operator Index Images from a Trusted Artifact. It:

1. Extracts the source from a Trusted Artifact (`use-trusted-artifact` step)
2. Loads build settings from `.iib-build-metadata.json` (`opm_version`, `arches`, `labels`, `binary_image`)
3. Generates an OPM cache from the file-based catalog under `configs/`
4. Builds container images for each target architecture via `buildah bud`
5. Creates and pushes a multi-architecture manifest list

Index build settings come from the IIB build metadata file in the source tree. Tekton parameters (`IMAGE`, `COMMIT_SHA`, `CONTEXT`, `DOCKERFILE`, …) control where and how the build runs.

See [`task/iib-image-builder-oci-ta/README.md`](task/iib-image-builder-oci-ta/README.md) for parameter reference, metadata format, and TaskRun examples.

---

## Running the tests

### Prerequisites

- Python 3.9 or later
- `pip`

### Install dependencies

```bash
pip install pytest pytest-mock pyyaml tenacity
```

Or, if your `pip` supports the `pyproject.toml` extras syntax:

```bash
pip install ".[test]"
```

### Run all tests

```bash
pytest
```

`pytest` discovers `tests/` automatically because `pyproject.toml` sets `testpaths = ["tests"]`.

### Run with verbose output

```bash
pytest -v
```

### Run only unit tests

```bash
pytest tests/unit/
```

### Run only Tekton task tests

```bash
pytest tests/tekton/
```

### Run a single test class or test

```bash
# All tests in a class
pytest tests/unit/test_multi_arch_builder.py::TestRunCmd

# A single test
pytest tests/unit/test_multi_arch_builder.py::TestRunCmd::test_buildah_network_403_raises_external_service_error
```

### Stop on first failure

```bash
pytest -x
```

### Show local variables in tracebacks

```bash
pytest -l
```

---

## Test structure

### `tests/conftest.py`

`multi-arch-builder.py` uses a hyphenated filename that cannot be imported with the standard `import` statement. `conftest.py` loads it via `importlib.util` at session start and registers it in `sys.modules` as `multi_arch_builder`, so every test module can simply:

```python
import multi_arch_builder as mab
```

Shared fixtures:

| Fixture | Description |
|---|---|
| `build_config` | A minimal, valid `BuildConfig` instance |
| `builder` | A `MultiArchBuilder` instance backed by `build_config` |
| `sample_iib_metadata` | Example IIB build metadata JSON object |
| `metadata_build_context` | Temp directory with `.iib-build-metadata.json` and Tekton env vars set |

### `tests/unit/`

Unit tests exercise all Python modules. Each source module has a dedicated test file:

| Test file | Module under test |
|---|---|
| `test_multi_arch_builder.py` | `multi-arch-builder.py` — coordinator orchestration |
| `test_iib_catalog.py` | `iib_catalog.py` — catalog preparation and mode verification |
| `test_iib_publish.py` | `iib_publish.py` — registry publication and manifest list |
| `test_iib_workers.py` | `iib_workers.py` — worker processes and parallel builds |

Run all unit tests with `pytest tests/unit`.

### `tests/integration/`

Integration tests validate worker process behavior on Linux with real child processes:

| Test file | What is covered |
|---|---|
| `test_linux_images.py` | Offline Buildah and OPM qualification |
| `test_worker_processes.py` | Process-group isolation and namespace-helper checks |

Run with `pytest tests/integration/test_worker_processes.py` (requires Linux).

### `tests/tekton/test_iib_image_builder_task.py`

Structural validation of `iib-image-builder-oci-ta.yaml` using `pyyaml`. No Kubernetes or Tekton cluster is needed.

| Test class | What is covered |
|---|---|
| `TestTaskStructure` | `apiVersion`, `kind`, `name`, description, annotations, labels |
| `TestTaskParameters` | Required params (`IMAGE`, `SOURCE_ARTIFACT`), optional defaults including `IIB_BUILD_METADATA_FILE_PATH` |
| `TestTaskResults` | `IMAGE_DIGEST`, `IMAGE_REF`, `IMAGE_URL` present and described |
| `TestTaskVolumes` | All five volumes present, `trusted-ca` uses ConfigMap with `optional: true`, others are `emptyDir` |
| `TestStepTemplate` | Memory limit, CPU request, env vars (`IMAGE`, `COMMIT_SHA`, `IIB_BUILD_METADATA_FILE_PATH`, `CACHE_DIR`), `shared` and `workdir` volume mounts |
| `TestTaskSteps` | Both steps present, `use-trusted-artifact` references `SOURCE_ARTIFACT`, `build-multi-arch` script invokes the Python builder with `--iib-build-metadata-file-path`, extracts all three results, mounts `varlibcontainers` and `trusted-ca`, runs as root with `SETFCAP`, passes `--ca-bundle`, uses `set -euo pipefail` |

---

## Building the container image

The `Containerfile.iib-build-task` builds the image used inside the Tekton task:

```bash
buildah build -f Containerfile.iib-build-task -t iib-build-task:latest .
```

The image is based on `quay.io/konflux-ci/buildah-task` and bundles:

- Multiple OPM versions (v1.26.4, v1.28.0, v1.40.0, v1.44.0, v1.48.0,
  v1.50.0, v1.57.0, v1.61.0, v1.67.0, v1.69.0, v1.73.0, v1.74.0)
- `skopeo`, ORAS, `jq`, `python3` and required Python packages
- `multi-arch-builder.py` and its sibling modules in `/usr/local/bin/`

After a builder change merges to `main`, CI publishes the image and reports its digest in the workflow summary. Use that digest when updating the Task to invoke the new CLI modes.

## Contributing

1. Fork the repository and create a feature branch.
2. Make your changes.
3. Run the full test suite (`pytest -v`) and ensure all tests pass.
4. Open a pull request against `main`.
