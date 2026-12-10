import pytest


@pytest.fixture(scope="module")
def spec(task):
    return task["spec"]


@pytest.fixture(scope="module")
def steps_by_name(spec):
    return {step["name"]: step for step in spec["steps"]}
