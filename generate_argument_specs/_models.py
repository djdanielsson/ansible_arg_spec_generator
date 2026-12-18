"""
Data models: ArgumentType enum, ArgumentSpec and EntryPointSpec dataclasses.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from ._constants import _SECRET_NAME_MARKERS
from ._role_yaml import contains_vault

OPTION_FIELDS = {
    "description",
    "type",
    "required",
    "default",
    "choices",
    "elements",
    "options",
    "version_added",
    "no_log",
}
ENTRY_FIELDS = {
    "short_description",
    "description",
    "author",
    "options",
    "required_if",
    "required_one_of",
    "mutually_exclusive",
    "required_together",
}


def is_secret_name(name):
    if not isinstance(name, str):
        return False
    name = name.lower()
    if (name.startswith("assign_") and "_credentials_to_" in name) or name.endswith(
        (
            "_secure_logging",
            "_async_delay",
            "_async_retries",
            "_async_timeout",
            "_loop_delay",
        )
    ):
        return False
    return any(marker in name for marker in _SECRET_NAME_MARKERS)


def redact_default_description(description, value):
    """Remove the previous generator's literal default suffix."""
    if isinstance(description, str) and isinstance(value, (str, int, float)):
        literal = f"'{value}'" if isinstance(value, str) else str(value)
        return description.replace(f" (default: {literal})", "")
    return description


def contains_secret_fields(value, options=None, seen=None):
    """Detect sensitive values inside a list or mapping default."""
    if not isinstance(value, (dict, list)):
        return False
    if seen is None:
        seen = set()
    identity = id(value), id(options)
    if identity in seen:
        return False
    seen.add(identity)
    if isinstance(value, list):
        return any(contains_secret_fields(item, options, seen) for item in value)
    for name, child in value.items():
        option = options.get(name) if isinstance(options, dict) else None
        if isinstance(option, ArgumentSpec):
            no_log, nested = option.no_log, option.options
        elif isinstance(option, dict):
            no_log, nested = option.get("no_log"), option.get("options")
        else:
            no_log, nested = None, None
        if (
            is_secret_name(name)
            or no_log is True
            or contains_secret_fields(child, nested, seen)
        ):
            return True
    return False


def _serialize_nested_options(options):
    result = {}
    for name, option in options.items():
        if isinstance(option, ArgumentSpec):
            option = option.to_dict()
        elif isinstance(option, dict):
            option = dict(option)
            secret = is_secret_name(name) or option.get("no_log") is True
            default = option.get("default")
            if (
                secret
                or contains_vault(default)
                or contains_secret_fields(default, option.get("options"))
            ):
                default = option.pop("default", None)
                if "description" in option:
                    option["description"] = redact_default_description(
                        option["description"], default
                    )
            if isinstance(option.get("options"), dict):
                option["options"] = _serialize_nested_options(option["options"])
        result[name] = option
    return result


class ArgumentType(Enum):
    """Supported argument types in Ansible"""

    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    LIST = "list"
    DICT = "dict"
    PATH = "path"
    RAW = "raw"


@dataclass
class ArgumentSpec:
    """Represents a single argument specification"""

    name: str
    type: str = "str"
    required: bool = False
    default: Optional[Any] = None
    choices: Optional[List[str]] = None
    description: Optional[str] = None
    elements: Optional[str] = None
    options: Optional[Dict[str, Any]] = None
    version_added: Optional[str] = None
    no_log: Optional[bool] = None
    required_explicit: bool = False
    extra_fields: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary format for YAML output"""
        result = dict(self.extra_fields)
        secret = is_secret_name(self.name) or self.no_log is True
        description = (
            redact_default_description(self.description, self.default)
            if secret
            else self.description
        )

        if description:
            result["description"] = description

        result["type"] = self.type

        if self.required or self.required_explicit:
            result["required"] = self.required

        if (
            self.default is not None
            and not secret
            and not contains_vault(self.default)
            and not contains_secret_fields(self.default, self.options)
        ):
            result["default"] = self.default

        if self.choices is not None:
            result["choices"] = self.choices

        if self.elements:
            result["elements"] = self.elements

        if self.options:
            result["options"] = _serialize_nested_options(self.options)

        if self.version_added:
            result["version_added"] = self.version_added

        if self.no_log is not None:
            result["no_log"] = self.no_log
        elif secret:
            result["no_log"] = True

        return result

    @classmethod
    def from_existing_dict(cls, name: str, data: Dict[str, Any]) -> "ArgumentSpec":
        """Build an ArgumentSpec from a previously written option dict."""
        if not isinstance(data, dict):
            return cls(name=name, description=str(data) if data else None)

        return cls(
            name=name,
            type=data.get("type", "str"),
            required=data.get("required", False),
            default=data.get("default"),
            choices=data.get("choices"),
            description=data.get("description"),
            elements=data.get("elements"),
            options=data.get("options"),
            version_added=data.get("version_added"),
            no_log=data.get("no_log"),
            required_explicit="required" in data,
            extra_fields={
                key: value
                for key, value in data.items()
                if key not in OPTION_FIELDS
                and key not in {"_existing", "_prefer_existing_default"}
            },
        )


@dataclass
class EntryPointSpec:
    """Represents an entry point specification"""

    name: str = "main"
    short_description: str = ""
    description: List[str] = None
    author: List[str] = None
    options: Dict[str, ArgumentSpec] = None
    required_if: List[List[str]] = None
    required_one_of: List[List[str]] = None
    mutually_exclusive: List[List[str]] = None
    required_together: List[List[str]] = None
    extra_fields: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.description is None:
            self.description = []
        if self.author is None:
            self.author = []
        if self.options is None:
            self.options = {}

    @classmethod
    def from_existing_dict(cls, name: str, data: Dict[str, Any]) -> "EntryPointSpec":
        """Load all supported fields without dropping validation constraints."""
        if not isinstance(data, dict):
            raise ValueError(f"Entry point '{name}' must be a mapping")
        options = data.get("options", {})
        if not isinstance(options, dict):
            raise ValueError(f"Options for '{name}' must be a mapping")
        for option, value in options.items():
            if not isinstance(value, dict):
                raise ValueError(f"Option '{name}.{option}' must be a mapping")
        return cls(
            name=name,
            short_description=data.get("short_description", ""),
            description=data.get("description", []),
            author=data.get("author", []),
            options={
                key: ArgumentSpec.from_existing_dict(key, value)
                for key, value in options.items()
            },
            required_if=data.get("required_if"),
            required_one_of=data.get("required_one_of"),
            mutually_exclusive=data.get("mutually_exclusive"),
            required_together=data.get("required_together"),
            extra_fields={
                key: value for key, value in data.items() if key not in ENTRY_FIELDS
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary format for YAML output"""
        result = dict(self.extra_fields)

        if self.short_description:
            result["short_description"] = self.short_description

        if self.description:
            if isinstance(self.description, list):
                result["description"] = list(self.description)
            else:
                result["description"] = [self.description]

        if self.author:
            result["author"] = (
                list(self.author) if isinstance(self.author, list) else [self.author]
            )

        if self.options:
            result["options"] = {
                name: spec.to_dict() for name, spec in sorted(self.options.items())
            }

        if self.required_if:
            result["required_if"] = self.required_if

        if self.required_one_of:
            result["required_one_of"] = self.required_one_of

        if self.mutually_exclusive:
            result["mutually_exclusive"] = self.mutually_exclusive

        if self.required_together:
            result["required_together"] = self.required_together

        return result
