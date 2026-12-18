"""Read role YAML without resolving encrypted values."""

from pathlib import Path

import yaml

_EXTENSIONS = (".yml", ".yaml", ".json")
VAULT_VALUE = object()


class RoleLoader(yaml.SafeLoader):
    """Recognize encrypted scalars while keeping their contents opaque."""


def _load_vault(loader, node):
    loader.construct_scalar(node)
    return VAULT_VALUE


RoleLoader.add_constructor("!vault", _load_vault)


def load_role_yaml(stream):
    return yaml.load(stream, Loader=RoleLoader)


def role_example_values(role_dir):
    """Read conventional role input fixtures as examples without evaluating them."""
    examples = {}
    tests_dir = role_dir.resolve() / "tests"
    for name in ("configs", "vars"):
        directory = tests_dir / name
        if resolve_role_source(directory, directory) is None:
            continue
        for path in sorted(directory.rglob("*")):
            if path.suffix not in _EXTENSIONS or not path.is_file():
                continue
            if any(part.startswith(".") for part in path.relative_to(directory).parts):
                continue
            source = resolve_role_source(path, directory)
            if source is None:
                continue
            try:
                with source.open(encoding="utf-8") as stream:
                    data = load_role_yaml(stream)
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
            if isinstance(data, dict):
                for key, value in data.items():
                    if isinstance(key, str):
                        examples.setdefault(key, []).append(value)
    return examples


def contains_vault(value, seen=None):
    if value is VAULT_VALUE:
        return True
    if not isinstance(value, (dict, list)):
        return False
    if seen is None:
        seen = set()
    if id(value) in seen:
        return False
    seen.add(id(value))
    children = (*value, *value.values()) if isinstance(value, dict) else value
    return any(contains_vault(child, seen) for child in children)


def contains_template(value, seen=None):
    """Recognize computed Ansible defaults, including nested YAML values."""
    return any(template_strings(value, seen))


def template_strings(value, seen=None):
    if isinstance(value, str):
        if any(marker in value for marker in ("{{", "{%", "{#")):
            yield value
        return
    if not isinstance(value, (dict, list)):
        return
    if seen is None:
        seen = set()
    if id(value) in seen:
        return
    seen.add(id(value))
    children = (*value, *value.values()) if isinstance(value, dict) else value
    for child in children:
        yield from template_strings(child, seen)


def resolve_role_source(path: Path, root: Path) -> Path | None:
    """Resolve a discovered path only if it stays under the selected root."""
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_relative_to(root) else None


def find_role_file(directory: Path, name: str, extensions=(*_EXTENSIONS, "")):
    return next(
        (path for ext in extensions if (path := directory / f"{name}{ext}").is_file()),
        None,
    )


def dedicated_specs_path(role_dir: Path):
    meta = role_dir / "meta"
    # Ansible checks for a known extension before resolving an explicit name.
    if find_role_file(meta, "argument_specs", _EXTENSIONS) is None:
        return None
    return find_role_file(meta, "argument_specs", ("", *_EXTENSIONS))
