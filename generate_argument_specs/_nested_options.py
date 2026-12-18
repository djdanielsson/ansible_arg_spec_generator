"""Turn statically known member paths into role argument documentation or validation."""

from ._models import ArgumentSpec
from ._role_yaml import contains_template


def _display_path(path):
    return "".join("[]" if part is None else f".{part}" for part in path).lstrip(".")


def _relative_paths(paths, prefix):
    size = len(prefix)
    return {path[size:] for path in paths if path[:size] == prefix}


def _nested_schema(fields, required, open_fields, samples, examples):
    """Derive container shapes from field paths, allowing keys seen in role defaults."""
    children = {path[0] for path in fields if path}
    if not children:
        return "raw", None
    if () in open_fields:
        return "raw", None
    if None in children:
        if len(children) != 1 or any(
            not isinstance(sample, list) for sample in samples
        ):
            return "raw", None
        kind, prefix = "list", (None,)
        samples = [item for sample in samples for item in sample]
        examples = [
            item
            for example in examples
            if isinstance(example, list)
            for item in example
        ]
    else:
        kind, prefix = "dict", ()
    if prefix in open_fields:
        return "raw", None
    if any(not isinstance(sample, dict) for sample in samples):
        return "raw", None
    paths = {path[len(prefix) :] for path in fields if len(path) > len(prefix)}
    keys = {path[0] for path in paths}
    if not keys or None in keys:
        return "raw", None
    # Defaults and examples can show extra keys without making them required.
    example_mappings = [example for example in examples if isinstance(example, dict)]
    keys.update(
        key
        for mapping in samples + example_mappings
        for key in mapping
        if isinstance(key, str) and key and not contains_template(key)
    )
    options = {}
    for key in sorted(keys):
        child_prefix = (*prefix, key)
        child_fields = {path[1:] for path in paths if path[0] == key and len(path) > 1}
        child_type, nested = _nested_schema(
            child_fields,
            _relative_paths(required, child_prefix),
            _relative_paths(open_fields, child_prefix),
            [sample[key] for sample in samples if key in sample],
            [example[key] for example in example_mappings if key in example],
        )
        options[key] = ArgumentSpec(
            name=key,
            type=child_type,
            required=child_prefix in required,
            elements="dict" if child_type == "list" else None,
            options=nested,
        )
    return kind, options


def apply_nested_fields(
    spec,
    fields,
    required,
    open_fields,
    known_value,
    examples,
    strict,
    extra_samples=(),
):
    """Keep mappings open unless the caller requests strict inferred validation."""
    if not fields or spec.options:
        return
    if strict:
        # A null default is not evidence against a mapped input.
        samples = [
            value for value in (known_value, *extra_samples) if value is not None
        ]
        kind, options = _nested_schema(fields, required, open_fields, samples, examples)
        if (
            options
            and spec.type in (kind, "raw")
            and (kind != "list" or spec.elements in (None, "dict"))
        ):
            spec.type = kind
            spec.elements = "dict" if kind == "list" else None
            spec.options = options
        return
    labels = [
        f"{_display_path(path)} ({'required' if path in required else 'optional'})"
        for path in sorted(fields, key=_display_path)
    ]
    details = f"Fields read by this role include {', '.join(labels)}."
    spec.description = f"{spec.description} {details}" if spec.description else details
