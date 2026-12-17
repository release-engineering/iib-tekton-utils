# iib-image-builder-oci-ta task

Tekton task that builds multi-architecture Operator Index Images from a Trusted Artifact using Python orchestration and buildah. It is designed for file-based catalogs (FBC) and follows the same build settings model as [IIB](https://github.com/release-engineering/iib).

## Task execution

1. `use-trusted-artifact` restores the digest-addressed input under `/var/workdir/source`.
2. `prepare-build-context` loads the metadata, normalizes FBC modes, runs the selected OPM, stages its cache and records both inventories in `/shared/catalog-inventory.json`. A `package_name` entry skips catalog and cache preparation.
3. `build-multi-arch` mounts the workdir **and its nested cache volume read-only**. It uses `/var/lib/containers` for private build state. An empty read-only volume at `/var/lib/containers/cache` makes the root-only containers/image blob-info cache fall back to process-local memory. Eligible Dockerfiles build in parallel up to the configured limit. Unsupported recipes and writable source mounts select serial execution. For a recognized multi-architecture recipe, the builder pins each external base once, even with a worker limit of one. Timeouts and transient registry errors get up to three inspection attempts. If the base cannot be verified for every requested architecture, the build stops before workers start. For each FBC platform, the builder checks catalog and cache modes in the finished image against the OPM inventories.
4. After all requested architectures succeed, the coordinator verifies each uploaded image and the Docker schema 2 manifest list by digest. It logs an `IIB_PUBLICATION_RECORD`, publishes and verifies the destination tags, then atomically writes `/shared/build-results.json`. Consume the three Tekton results only from a successful TaskRun.

## Destination tags and retries

`IMAGE` is the full output reference, such as `quay.io/myorg/my-index:v1.0.0`. With `COMMIT_SHA=abc123`, the builder publishes the same manifest list under `:abc123` first and `:v1.0.0` second. If `IMAGE` is already `quay.io/myorg/my-index:abc123`, there is only one destination tag.

Before building, the publisher records each tag’s digest or absence. Two tags may start at different digests. Before updating either, it rechecks both against their own starting values. A tag already pointing to the new build’s digest needs no write. If this check detects an unexpected change, the TaskRun fails before it writes either tag. The publisher also checks each tag immediately before its write. A conflict detected after the first write can leave the first tag updated. Serialize runs that share a destination tag.

Once a failed run has stopped, retry with the same `IMAGE` and `COMMIT_SHA`. This also works if the first run published one or both tags and failed before reporting Tekton results. The retry rebuilds the requested architectures and may produce a different digest for the same Git commit. To finish publishing the original digest, see [Recover an interrupted publication](#recover-an-interrupted-publication).

## Expected source layout

The Trusted Artifact should contain at least:

```
.
├── .iib-build-metadata.json   # IIB build settings (see below)
├── configs/                   # file-based catalog (JSON or YAML)
└── Dockerfile                 # index image Dockerfile (or path via DOCKERFILE param)
```

During preparation, OPM writes a cache under `/var/workdir/cache`. The builder copies it into `<CONTEXT>/cache` and preserves its modes for the Dockerfile.

## IIB build metadata

Place a JSON file in the build context (default: `.iib-build-metadata.json`). Relative paths in `IIB_BUILD_METADATA_FILE_PATH` are resolved against `CONTEXT`.

| Field | Required | Description |
|---|---|---|
| `opm_version` | yes* | OPM version for cache generation. Accepts `v1.48.0`, `opm-v1.48.0`, or IIB's default `opm` (see [opm_version normalization](#opm_version-normalization) below). Must not be empty. *Not required for regenerate-bundle requests (see below). |
| `arches` | yes | Nonempty, ordered list of distinct target architectures from `["amd64", "arm64", "ppc64le", "s390x"]` |
| `labels` | no | Object of label key/value pairs applied to built images |
| `binary_image` | no | Passed to the Dockerfile as `BINARY_IMAGE` build arg |
| `package_name` | no | When present, signals a **regenerate-bundle** request. OPM cache generation, `configs/` directory, and `opm_version` are not required — the build proceeds directly from the Dockerfile. |

Example:

```json
{
  "opm_version": "opm-v1.48.0",
  "arches": ["amd64", "arm64"],
  "labels": {
    "com.redhat.index.delivery.version": "v4.19",
    "com.redhat.index.delivery.distribution_scope": "prod"
  },
  "binary_image": "quay.io/operator-framework/upstream-registry-builder@sha256:7c8068817855b55e60ff5c2591c494130c2d105e0cc062836a5438a42935f8f8"
}
```

Supported OPM versions are bundled in the task image: `v1.26.4`, `v1.28.0`,
`v1.40.0`, `v1.44.0`, `v1.48.0`, `v1.50.0`, `v1.57.0`, `v1.61.0`,
`v1.67.0`, `v1.69.0`, `v1.73.0`, and `v1.74.0`.

### opm_version normalization

The builder resolves `opm_version` from metadata as follows:

| Metadata value | Result |
|---|---|
| Key missing | Build fails: `opm_version is required` |
| `""` or whitespace only | Build fails: `value must not be empty` |
| `"opm"` (IIB `iib_default_opm`) | Uses configured default version (`v1.48.0`) with a warning in the log |
| `"opm-v1.48.0"` | Strips the `opm-` prefix → `v1.48.0` |
| `"v1.48.0"` | Used as-is |

IIB often writes `"opm"` when no OCP-to-OPM mapping is configured. The task image has no unversioned `opm` binary in `PATH`; only versioned binaries under `/usr/bin/opm-<version>` are available. Prefer an explicit version in metadata when you know which OPM release the index requires.

## Parameters

| Name | Description | Default | Required |
|---|---|---|---|
| `IMAGE` | Full destination image reference, including its tag | — | yes |
| `SOURCE_ARTIFACT` | Digest-addressed Trusted Artifact URI containing the build source | — | yes |
| `COMMIT_SHA` | Git commit SHA used as a tag in the `IMAGE` repository | `""` | yes at runtime* |
| `CONTEXT` | Build context directory (relative to extracted source) | `.` | no |
| `DOCKERFILE` | Path to the Dockerfile (relative to extracted source) | `./Dockerfile` | no |
| `IIB_BUILD_METADATA_FILE_PATH` | Path to IIB build metadata JSON (relative to `CONTEXT` unless absolute) | `.iib-build-metadata.json` | no |
| `MAX_PARALLEL_BUILDS` | Maximum simultaneous builds, from 1 through 4. A single requested architecture starts one worker at the default. | `"4"` | no |
| `STORAGE_DRIVER` | buildah storage driver | `overlay` | no |
| `caTrustConfigMapName` | ConfigMap containing the CA bundle | `trusted-ca` | no |
| `caTrustConfigMapKey` | Key in the ConfigMap with CA bundle data | `ca-bundle.crt` | no |

\* `COMMIT_SHA` has an empty Tekton default but `multi-arch-builder.py` fails the build if it is not set.

## Results

| Name | Description |
|---|---|
| `IMAGE_DIGEST` | Digest of the pushed multi-arch manifest |
| `IMAGE_REF` | Full image reference with digest (`name:tag@sha256:…`) |
| `IMAGE_URL` | Image repository and tag (`name:tag`) |

## Resource requirements

| Step | CPU request | Memory request | Memory limit |
|---|---:|---:|---:|
| `use-trusted-artifact` | `250m` | `512Mi` | `2Gi` |
| `prepare-build-context` | `1` | `4Gi` | `15Gi` |
| `build-multi-arch` | `1` | `4Gi` | `15Gi` |

The Task does not specify CPU limits. The preparation and build steps have the same resource requests and limits. Size requests from the admitted pod and the observed CPU, memory and ephemeral-storage peaks on representative inputs. Worker count does not change the TaskRun resource requests.

## Usage

### Basic TaskRun

```yaml
apiVersion: tekton.dev/v1
kind: TaskRun
metadata:
  name: build-multi-arch-index
spec:
  taskRef:
    name: iib-image-builder-oci-ta
  params:
    - name: IMAGE
      value: "quay.io/myorg/my-index:v1.0.0"
    - name: COMMIT_SHA
      value: "abc123def456"
    - name: SOURCE_ARTIFACT
      value: "oci:quay.io/myorg/build-artifacts@sha256:<source-digest-hex>"
```

Follow the example TaskRun’s build step in the current namespace with this command.

```bash
tkn taskrun logs build-multi-arch-index --step build-multi-arch --follow
```

Worker messages include the platform, such as `[linux/arm64]`, so you can follow its build, export, and verification alongside the other workers. The publisher logs which tags it creates, updates, or skips and the digest it verifies.

### Custom context, Dockerfile, and metadata path

```yaml
apiVersion: tekton.dev/v1
kind: TaskRun
metadata:
  name: build-multi-arch-index-advanced
spec:
  taskRef:
    name: iib-image-builder-oci-ta
  params:
    - name: IMAGE
      value: "quay.io/myorg/my-index:v1.0.0"
    - name: COMMIT_SHA
      value: "abc123def456"
    - name: SOURCE_ARTIFACT
      value: "oci:quay.io/myorg/build-artifacts@sha256:<source-digest-hex>"
    - name: CONTEXT
      value: "./operator"
    - name: DOCKERFILE
      value: "./operator/index.Dockerfile"
    - name: IIB_BUILD_METADATA_FILE_PATH
      value: ".iib-build-metadata.json"
```

## Release and benchmark

Pipelines resolve `task/iib-image-builder-oci-ta/iib-image-builder-oci-ta.yaml` at a Git commit. When a change requires a new builder image:

1. Merge the builder changes to `main`. The image publishing workflow reports the registry digest in its job summary.
2. In a follow-up commit, update the `image` references for both `prepare-build-context` and `build-multi-arch` in the Task YAML to that digest.
3. Advance each consuming pipeline’s Task Git ref to the follow-up commit. To roll back, restore its previous ref.

### Verifying a release

On Linux, `tox -e process` exercises worker timeouts and cancellation through the Task’s build step. On cancellation the coordinator stops admitting architectures, sends TERM to active command groups, escalates to KILL after at most two seconds, and joins the workers before exiting.

To run the four-worker fixture in a disposable Linux build environment with Buildah, Skopeo and ORAS installed, run the following command from the repository root.

```bash
PYTHONPATH=task/iib-image-builder-oci-ta IIB_TEST_LINUX_BUILDS=1 python3 tests/integration/test_linux_images.py -v
```

To qualify overlay storage on Tekton, generate a test TaskRun from the checked-in Task YAML at the digest-pin commit. The generator uses PyYAML and copies the build step's pinned image, security context, resource requests, and storage mounts. The fixture checks the actual driver and private store for each worker, verifies four catalog images, injects a directory-mode mismatch, and checks container cleanup on both outcomes.

```bash
python3 tests/integration/render_overlay_taskrun.py < task/iib-image-builder-oci-ta/iib-image-builder-oci-ta.yaml > overlay-test.json
run=$(oc -n "$TEST_NAMESPACE" create -f overlay-test.json -o name)
tkn -n "$TEST_NAMESPACE" taskrun logs "${run##*/}" -f
oc -n "$TEST_NAMESPACE" wait --for=condition=Succeeded "$run" --timeout=10m
```

Use a test repository and record each successful run’s digest so that repeated trials can use the same destination tags.

| Check | Procedure |
|---|---|
| Baseline and pod budget | Before rollout, run the deployed serial Task on the same small and large FBC source digests and pinned bases. Include a regenerate-bundle source. Save `oc get taskrun "$RUN" -o json`, pod YAML, node type, TaskRun timeout, and `oc get limitrange,resourcequota -o yaml` for the test namespace. Record allocatable node ephemeral storage and admitted pod requests and limits. |
| Storage and registry smoke test | Run a two-architecture build on a representative OpenShift worker with production-equivalent registry auth, CA and storage driver. In a disposable copy of the Task, prepend probes to the build step that try to create a file in each of `/var/workdir/source` and `/var/workdir/cache`. Require both writes to fail with a read-only filesystem. Verify both platform descriptors and pulls by digest. Repeat with only `s390x` and omit the worker limit. Expect one build and a one-child list. |
| FBC equivalence | For each requested platform, pull each run’s child by digest. Mount its merged filesystem, compare catalog/cache file checksums, relative paths, entry types and permission bits (including roots and empty directories), then compare image labels, entrypoint and command. Exercise the packaged cache with matching OPM on native hardware or qualified emulation. For regenerate-bundle, compare the bundle payload. |
| Permission and publication faults | Start preparation with a `2777` cache mount and umask `0027`. Include an OPM fixture that emits a narrower mode and verify it survives staging. In another test Dockerfile, change a nested catalog directory mode in the finished image. Verify that the failure leaves both tags at their pre-build values. In a test repository, interrupt publication between tag writes, then rerun with the same tags and verify that both resolve to the reported digest. |
| Performance | Alternate repeated cold runs at limits `"1"`, `"2"`, and `"4"` under comparable node and registry load. Use step start/finish timestamps for restore and total TaskRun wall time, plus builder logs for preparation, build/export, verification and upload. Collect CPU usage/throttling, peak memory, peak storage for all stores and exports, retries, evictions and registry errors. Compare both end-to-end and per-stage times against the deployed serial and new one-worker paths. |

## Recover an interrupted publication

For ordinary retries, rerun the pipeline with its original parameters. Use the steps below only when you need to finish publishing the exact digest from the interrupted run.

1. Confirm the original TaskRun has terminated. Retain exclusive ownership of both tags while investigating and recovering. Locate the line starting with or containing `IIB_PUBLICATION_RECORD ` in its `build-multi-arch` step logs, using retained logs if the pod has gone. Save the JSON after the marker as `record.json` in a private working directory. Match `taskrun_uid`, `source_artifact`, `source_artifact_digest`, `repository`, `commit_tag`, `image_tag` and requested platforms against the original run. Keep the original failed TaskRun status and record the reconciliation separately.
2. Authenticate to the recorded repository using the same trust policy and registry credentials. Fetch the exact list bytes by digest. Compare the digest, media type and ordered descriptors with the record. Pull every child by digest to verify reachability of its config and layers. The following Bash commands use ORAS 1.2, Skopeo, jq and GNU coreutils. Set `AUTHFILE` to a private mode-0600 registry auth file readable by both tools. ORAS requires a credential entry keyed by the registry host. For a Konflux auth file with repository-scoped entries, use the Konflux `select-oci-auth` helper to select credentials for the recorded repository, or provision equivalent repository-specific credentials keyed by that host in the private auth file. [ORAS manifest fetch](https://oras.land/docs/1.2/commands/oras_manifest_fetch/)

```bash
set -euo pipefail
repo=$(jq -er '.repository' record.json)
digest=$(jq -er '.digest' record.json)
list_type=application/vnd.docker.distribution.manifest.list.v2+json
oras manifest fetch --registry-config "$AUTHFILE" --media-type "$list_type" \
  --output list.json "$repo@$digest"
printf '%s  list.json\n' "${digest#sha256:}" | sha256sum --check
jq -e --arg mt "$list_type" --slurpfile r record.json \
  '.schemaVersion == 2 and .mediaType == $mt and .manifests == $r[0].descriptors' list.json

jq -c '.manifests[]' list.json > descriptors.jsonl
while IFS= read -r descriptor; do
  child=$(jq -er '.digest' <<<"$descriptor")
  dir=${child#sha256:}
  skopeo copy --src-authfile "$AUTHFILE" --preserve-digests "docker://$repo@$child" "dir:$dir"
  printf '%s  %s/manifest.json\n' "$dir" "$dir" | sha256sum --check
  test "$(wc -c < "$dir/manifest.json")" -eq "$(jq -er '.size' <<<"$descriptor")"
  jq -e --argjson d "$descriptor" '.mediaType == $d.mediaType' "$dir/manifest.json"
  cfg=$(jq -er '.config.digest' "$dir/manifest.json")
  config="$dir/${cfg#sha256:}"
  printf '%s  %s\n' "${cfg#sha256:}" "$config" | sha256sum --check
  test "$(wc -c < "$config")" -eq "$(jq -er '.config.size' "$dir/manifest.json")"
  jq -e --argjson p "$(jq '.platform' <<<"$descriptor")" \
    '.os == $p.os and .architecture == $p.architecture and (.variant // "") == ($p.variant // "")' "$config"
done < descriptors.jsonl
```

3. Resolve **both** recorded tags before writing either. Use the following read for each full tagged reference set as `tag`. An existing descriptor must match the list’s digest, size and media type. For a missing tag, confirm an explicit registry `MANIFEST_UNKNOWN` or `NAME_UNKNOWN` for that destination using authenticated `skopeo inspect --raw`. A generic HTTP 404, denied credentials, timeout, or any other ambiguous response calls for investigation. Stop if either tag conflicts, if the record is unavailable, or if any required descriptor, content or ownership check fails.

```bash
oras manifest fetch --registry-config "$AUTHFILE" --media-type "$list_type" \
  --descriptor "$tag" > tag-descriptor.json
jq -e --arg d "$digest" --arg mt "$list_type" --argjson size "$(wc -c < list.json)" \
  '.digest == $d and .size == $size and .mediaType == $mt' tag-descriptor.json
```

4. Work in commit-tag then image-tag order, once for coincident tags. Resolve each tag again immediately before its write. Accept a matching descriptor. For a confirmed missing tag only, use the verified `list.json` from step 2 and the command below. Check the returned descriptor and independently read the tag as in step 3. If the response is lost, resolve the tag before any retry. A match means the write completed. Confirmed absence permits a bounded retry of the same bytes. Stop on a conflict or persistent ambiguity. Finally read both distinct tags again. [ORAS manifest push](https://oras.land/docs/1.2/commands/oras_manifest_push/)

```bash
oras manifest push --registry-config "$AUTHFILE" --media-type "$list_type" \
  --descriptor "$tag" list.json > push-descriptor.json
jq -e --arg d "$digest" --arg mt "$list_type" --argjson size "$(wc -c < list.json)" \
  '.digest == $d and .size == $size and .mediaType == $mt' push-descriptor.json
```

## Related documentation

- [Operator Lifecycle Manager (OLM)](https://olm.operatorframework.io/)
- [File-based catalogs](https://olm.operatorframework.io/docs/concepts/olm-architecture/operator-catalog/creating-a-catalog/#file-based-catalogs)
- [OPM (Operator Package Manager)](https://github.com/operator-framework/operator-registry)
- [Buildah](https://buildah.io/)
- [Repository README](../../README.md) — tests, container image build, and repository layout
