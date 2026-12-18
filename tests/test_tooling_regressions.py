"""Regression tests for repository tooling and release workflow fixes."""

import importlib.util
import sys
import types
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_python_version_updater_preserves_non_version_classifiers(
    tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    packaging = types.ModuleType("packaging")
    packaging.version = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "packaging", packaging)
    module = load_module(
        "check_python_versions", ROOT / "scripts/check_python_versions.py"
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """[project]
classifiers = [
    "License :: OSI Approved :: MIT License",
    "Programming Language :: Python :: 3 :: Only",
    "Programming Language :: Python :: 3.11",
    "Programming Language :: Python :: Implementation :: CPython",
]
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "PYPROJECT_PATH", pyproject)
    assert module.update_pyproject_toml(["3.11", "3.12"])
    content = pyproject.read_text(encoding="utf-8")
    assert '"Programming Language :: Python :: 3 :: Only",' in content
    assert '"Programming Language :: Python :: Implementation :: CPython",' in content
    assert '"Programming Language :: Python :: 3.11",' in content
    assert '"Programming Language :: Python :: 3.12",' in content


def test_test_runner_discovers_all_test_modules_except_itself():
    module = load_module("test_runner_module", ROOT / "tests/test_runner.py")
    modules = module.discover_test_modules(ROOT / "tests")
    assert "test_clean_generation.py" in modules
    assert "test_validation_regressions.py" in modules
    assert "test_variable_scopes.py" in modules
    assert "test_runner.py" not in modules
    assert len(modules) > 10


def test_publish_workflow_does_not_interpolate_release_inputs_into_shell():
    workflow_path = ROOT / ".github/workflows/publish-to-pypi.yml"
    text = workflow_path.read_text(encoding="utf-8")
    yaml.safe_load(text)
    assert "sed -i" not in text
    assert "RELEASE_TAG: ${{ github.event.release.tag_name }}" in text
    assert "RELEASE_TARGET: ${{ github.event.release.target_commitish }}" in text
    assert 'git checkout "$RELEASE_TARGET"' in text
    assert "git checkout ${{" not in text
    assert 'VERSION="${{ github.event.release.tag_name }}"' not in text
    assert 'git commit -m "Update version to ${{' not in text
