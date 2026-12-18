"""Turn statically known member paths into role argument documentation or validation."""

from ._models import ArgumentSpec


def _display_path(path):
    return "".join("[]" if part is None else f".{part}" for part in path).lstrip(".")


def _nested_schema(fields, required, samples):
    """Derive container shapes from field paths, allowing keys seen in role defaults."""
    children = {path[0] for path in fields if path}
    if not children:
        return "raw", None
    if None in children:
        if len(children) != 1 or any(
            not isinstance(sample, list) for sample in samples
        ):
            return "raw", None
        kind, prefix = "list", (None,)
        samples = [item for sample in samples for item in sample]
    else:
        kind, prefix = "dict", ()
    if any(not isinstance(sample, dict) for sample in samples):
        return "raw", None
    paths = {path[len(prefix) :] for path in fields if len(path) > len(prefix)}
    keys = {path[0] for path in paths}
    if not keys or None in keys:
        return "raw", None
    # A literal default is also evidence of fields the role accepts.
    keys.update(key for sample in samples for key in sample if isinstance(key, str))
    options = {}
    for key in sorted(keys):
        child_prefix = (*prefix, key)
        child_fields = {path[1:] for path in paths if path[0] == key and len(path) > 1}
        child_required = {
            path[len(child_prefix) :]
            for path in required
            if path[: len(child_prefix)] == child_prefix
            and len(path) > len(child_prefix)
        }
        child_type, nested = _nested_schema(
            child_fields,
            child_required,
            [sample[key] for sample in samples if key in sample],
        )
        options[key] = ArgumentSpec(
            name=key,
            type=child_type,
            required=child_prefix in required,
            elements="dict" if child_type == "list" else None,
            options=nested,
        )
    return kind, options


def apply_nested_fields(spec, fields, required, known_value, strict):
    """Keep mappings open unless the caller requests strict inferred validation."""
    if not fields or spec.options:
        return
    if strict:
        # A null default is not evidence against a mapped input.
        samples = [known_value] if known_value is not None else []
        kind, options = _nested_schema(fields, required, samples)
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
