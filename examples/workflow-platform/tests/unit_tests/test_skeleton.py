"""Skeleton checks: the package and every subpackage import cleanly."""

import importlib

import pytest

import workflow_platform

MODULES = [
    "workflow_platform",
    "workflow_platform.limits",
    "workflow_platform.ir",
    "workflow_platform.compiler",
    "workflow_platform.executor",
    "workflow_platform.server",
    "workflow_platform.storage",
]


@pytest.mark.parametrize("module_name", MODULES)
def test_module_imports(module_name: str) -> None:
    module = importlib.import_module(module_name)
    assert module.__name__ == module_name


def test_package_version() -> None:
    assert workflow_platform.__version__ == "0.1.0"
