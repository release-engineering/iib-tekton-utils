"""Emit an offline overlay qualification TaskRun for the checked-in Task."""

import json
import re
import sys
from pathlib import Path

import yaml


def overlay_taskrun(task):
    spec = task["spec"]
    build = next(step for step in spec["steps"] if step["name"] == "build-multi-arch")
    if not re.search(r"@sha256:[0-9a-f]{64}$", build["image"]):
        raise ValueError("The build-multi-arch step requires a digest-pinned builder image")
    driver = next(p["default"] for p in spec["params"] if p["name"] == "STORAGE_DRIVER")
    fixture = Path(__file__).with_name("test_linux_images.py").read_text()
    # Run the packaged workers against the same writable graphroot and read-only
    # tool cache as the Task. This fixture needs no source or registry credentials.
    mounts = [
        m for m in build["volumeMounts"] if m["name"] in {"varlibcontainers", "blob-info-cache"}
    ]
    step = {
        "name": "verify-overlay",
        "image": build["image"],
        "securityContext": build["securityContext"],
        "computeResources": build["computeResources"],
        "volumeMounts": mounts,
        "env": [
            {"name": "STORAGE_DRIVER", "value": driver},
            {"name": "IIB_TEST_LINUX_BUILDS", "value": "1"},
            {"name": "IIB_TEST_TEKTON_OVERLAY", "value": "1"},
            {"name": "PYTHONPATH", "value": "/usr/local/bin"},
        ],
        "script": "#!/bin/bash\nexec python3 - LinuxCatalogImages.test_task_overlay -v <<'PYTEST'\n"
        + fixture
        + "\nPYTEST\n",
    }
    return {
        "apiVersion": "tekton.dev/v1",
        "kind": "TaskRun",
        "metadata": {"generateName": "iib-overlay-verification-"},
        "spec": {
            "taskSpec": {
                "steps": [step],
                "volumes": [v for v in spec["volumes"] if v["name"] in {m["name"] for m in mounts}],
            }
        },
    }


if __name__ == "__main__":
    json.dump(overlay_taskrun(yaml.safe_load(sys.stdin)), sys.stdout)
