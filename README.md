# iib-tekton-utils

Tekton tasks and supporting tooling for building multi-architecture Operator Index Images using [IIB](https://github.com/release-engineering/iib) and [buildah](https://buildah.io/).

## Repository layout

```
.
├── Containerfile.iib-build-task          # Container image used by the Tekton task
├── pyproject.toml                        # Project metadata and test dependencies
├── task/
│   └── iib-image-builder-oci-ta/
│       ├── iib-image-builder-oci-ta.yaml # Tekton Task with a digest-pinned builder
│       ├── multi-arch-builder.py         # Python orchestration script (runs inside the task)
│       └── README.md                     # Task-specific usage docs
└── tests/
    ├── conftest.py                        # Shared fixtures and module loader
    ├── unit/
    │   └── test_multi_arch_builder.py    # Unit tests for multi-arch-builder.py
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

The Task prepares the catalog once before building the requested architectures. Workers share a read-only source tree and use private Buildah stores. The coordinator publishes and verifies the complete list by digest before updating public tags. The Task defaults to at most four simultaneous builds and accepts `MAX_PARALLEL_BUILDS` from 1 through 4.

Index build settings come from the IIB build metadata file in the source tree. Tekton parameters (`IMAGE`, `COMMIT_SHA`, `CONTEXT`, `DOCKERFILE`, …) control where and how the build runs.

The task guide includes the parameter reference, metadata format, TaskRun examples, benchmark procedure, release instructions and interrupted-publication recovery. [Task guide](task/iib-image-builder-oci-ta/README.md)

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

### `tests/unit/test_multi_arch_builder.py`

Unit tests exercise environment and metadata parsing, catalog preparation, worker isolation and publication. Run all unit tests with `pytest tests/unit`.

### `tests/tekton/`

The structural checks load the checked-in Task YAML and verify that both builder steps use the same immutable image, that builds see read-only source and cache mounts, and that the steps receive the expected provenance and run in order. They run the build step's result-handling script with controlled JSON, including missing results, digest mismatches and failed result writes.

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

After a builder change merges to `main`, CI publishes the image and reports its digest in the workflow summary. A follow-up commit pins that digest in both builder steps of the checked-in Task. Pipelines adopt the release by advancing their Task Git ref to the pin commit. [Release and benchmark procedure](task/iib-image-builder-oci-ta/README.md#release-and-benchmark)

## Contributing

1. Fork the repository and create a feature branch.
2. Make your changes.
3. Run the full test suite (`pytest -v`) and ensure all tests pass.
4. Open a pull request against `main`.
