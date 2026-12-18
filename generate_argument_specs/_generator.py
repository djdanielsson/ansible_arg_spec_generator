"""
Core ArgumentSpecsGenerator class that orchestrates spec generation.
"""

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import yaml

from ._exceptions import (
    CollectionNotFoundError,
    ConfigError,
    GeneratorError,
    RoleNotFoundError,
    ValidationError,
)
from ._models import (
    ENTRY_FIELDS,
    OPTION_FIELDS,
    ArgumentSpec,
    ArgumentType,
    EntryPointSpec,
)
from ._nested_options import apply_nested_fields
from ._jinja_analysis import VariableUsage, may_return_undefined, template_expression
from ._role_yaml import (
    contains_vault,
    contains_template,
    dedicated_specs_path,
    find_role_file,
    load_role_yaml,
    resolve_role_source,
    role_example_values,
    template_strings,
)
from ._task_analysis import TaskAnalyzer, include_target, task_file_key, walk_tasks
from ._type_inference import TypeInferenceMixin
from ._variable_extraction import VariableExtractionMixin
from ._yaml_output import YamlOutputMixin


class ArgumentSpecsGenerator(
    VariableExtractionMixin,
    TypeInferenceMixin,
    YamlOutputMixin,
):
    """Main class for generating argument specs"""

    def __init__(
        self,
        collection_mode: bool = True,
        verbosity: int = 0,
        dry_run: bool = False,
        include_vars: bool = False,
        backup: bool = True,
        exclude_variables: Optional[List[str]] = None,
        schema_dir: Path | str | None = None,
        infer_nested_options: bool = False,
    ):
        self.entry_points: Dict[str, EntryPointSpec] = {}
        self.collection_mode = collection_mode
        self.processed_roles: List[str] = []
        self._role_specs: Dict[str, str] = {}
        self.variable_context: Dict[str, Dict[str, Any]] = {}
        self.verbosity = verbosity
        self.dry_run = dry_run
        self.include_vars = include_vars
        self.backup = backup
        self.exclude_variables = set(exclude_variables or [])
        self.schema_dir = Path(schema_dir).resolve() if schema_dir is not None else None
        self.infer_nested_options = infer_nested_options
        self.current_role = ""
        self.stats = {
            "roles_processed": 0,
            "roles_failed": 0,
            "total_variables": 0,
            "new_variables": 0,
            "existing_variables": 0,
            "entry_points_created": 0,
        }

    def add_entry_point(self, entry_point: EntryPointSpec):
        """Add an entry point to the specification"""
        for name in self.exclude_variables:
            entry_point.options.pop(name, None)
        self.entry_points[entry_point.name] = entry_point

    # ------------------------------------------------------------------ logging

    def log(self, level: int, message: str, role_prefix: bool = True):
        """Log a message if verbosity level is sufficient"""
        if self.verbosity >= level:
            prefix = (
                f"[{self.current_role}] " if role_prefix and self.current_role else ""
            )
            print(f"{prefix}{message}")

    def log_info(self, message: str, role_prefix: bool = True):
        """Log info level message (verbosity >= 1)"""
        self.log(1, message, role_prefix)

    def log_verbose(self, message: str, role_prefix: bool = True):
        """Log verbose message (verbosity >= 2)"""
        self.log(2, f"  {message}", role_prefix)

    def log_debug(self, message: str, role_prefix: bool = True):
        """Log debug message (verbosity >= 3)"""
        self.log(3, f"    {message}", role_prefix)

    def log_trace(self, message: str, role_prefix: bool = True):
        """Log trace message (verbosity >= 3)"""
        self.log(3, f"      {message}", role_prefix)

    def log_error(self, message: str, role_prefix: bool = True):
        """Log error message (shown unless quiet mode)."""
        if self.verbosity < 0:
            return
        prefix = f"[{self.current_role}] " if role_prefix and self.current_role else ""
        print(f"{prefix}{message}")

    def log_section(self, title: str):
        """Log a section header"""
        if self.verbosity >= 1:
            print(f"\n{'='*60}")
            print(f"  {title}")
            print("=" * 60)

    def log_summary(self):
        """Log final summary"""
        if self.verbosity < 0:
            return
        print(f"\n{'='*60}")
        print("  ARGUMENT SPECS GENERATION SUMMARY")
        print("=" * 60)
        print(f"Roles processed: {self.stats['roles_processed']}")
        if self.stats["roles_failed"] > 0:
            print(f"Roles failed: {self.stats['roles_failed']}")
        print(f"Entry points created: {self.stats['entry_points_created']}")
        print(f"Total variables: {self.stats['total_variables']}")
        print(f"  - New variables: {self.stats['new_variables']}")
        print(f"  - Existing variables: {self.stats['existing_variables']}")

        if self.processed_roles:
            print(f"\nProcessed roles: {', '.join(self.processed_roles)}")

        print("=" * 60)

    # ------------------------------------------------------------------ helpers

    def _safe_load_yaml_file(
        self, file_path: Path, description: str = ""
    ) -> Optional[Dict[str, Any]]:
        """Safely load a YAML file with proper error handling"""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
                if not content.strip():
                    return {}
                return load_role_yaml(content)
        except yaml.YAMLError as e:
            self.log_error(f"Invalid YAML in {file_path}: {e}")
            return None
        except (OSError, IOError) as e:
            self.log_error(f"Could not read {file_path}: {e}")
            return None
        except Exception as e:
            self.log_verbose(f"Could not parse {file_path}: {e}")
            return None

    def _load_yaml_mapping_dir(self, directory: Path) -> Dict[str, Any]:
        """Load Ansible's selected main file, or files beneath its main directory."""
        merged: Dict[str, Any] = {}
        root = directory.parent.resolve() / directory.name
        if resolve_role_source(directory, root) is None or not directory.is_dir():
            return merged
        main = next(
            (
                directory / name
                for name in ("main.yml", "main.yaml", "main.json", "main")
                if (directory / name).exists()
            ),
            None,
        )
        if main is None:
            return merged

        def mapping_files(path, ancestors=frozenset()):
            source = resolve_role_source(path, root)
            if source is None or source in ancestors:
                return
            if source.is_file():
                yield source
                return
            if not source.is_dir():
                return
            for child in sorted(source.iterdir()):
                if child.name.startswith(".") or child.name.endswith("~"):
                    continue
                if not child.suffix or (
                    child.suffix in {".yml", ".yaml", ".json"} and child.is_file()
                ):
                    yield from mapping_files(child, ancestors | {source})

        for yaml_file in mapping_files(main):
            data = self._safe_load_yaml_file(yaml_file)
            if isinstance(data, dict):
                merged.update(data)
            elif data is not None:
                self.log_verbose(
                    f"Ignoring non-mapping YAML in {yaml_file} (expected a dictionary)"
                )
        return merged

    def _extract_template_variables(self, role_dir: Path) -> Set[str]:
        """Find external Jinja names in templates referenced by role tasks."""
        return self.analyze_role_structure(str(role_dir))["template_vars"]

    def _lookup_known_value(self, var_name: str, analysis: Dict[str, Any]) -> Any:
        """Return a known value for typing from defaults or vars."""
        if var_name in analysis.get("defaults", {}):
            return analysis["defaults"][var_name]
        if var_name in analysis.get("vars", {}):
            return analysis["vars"][var_name]
        return None

    def _build_task_argument_spec(
        self,
        var_name: str,
        analysis: Dict[str, Any],
        existing_opt: Dict[str, Any],
        description: str,
    ) -> ArgumentSpec:
        """Build an ArgumentSpec for a task/template-discovered variable."""
        is_existing = bool(existing_opt.get("_existing", False))
        in_defaults = var_name in analysis.get("defaults", {})
        in_vars = var_name in analysis.get("vars", {})
        known_value = self._lookup_known_value(var_name, analysis)

        # Prefer curated existing fields when present
        if existing_opt.get("_existing"):
            version_added = existing_opt.get("version_added")
            no_log = existing_opt.get("no_log")
            if no_log is None and self._should_no_log(var_name):
                no_log = True
            return ArgumentSpec(
                name=var_name,
                type=existing_opt.get("type", "str"),
                required=existing_opt.get("required", False),
                default=(
                    analysis["defaults"][var_name]
                    if in_defaults
                    and not contains_template(known_value)
                    and not existing_opt.get("_prefer_existing_default")
                    else existing_opt.get("default")
                ),
                choices=existing_opt.get("choices"),
                description=existing_opt.get("description") or description,
                elements=existing_opt.get("elements"),
                options=existing_opt.get("options"),
                version_added=version_added,
                no_log=no_log,
            )

        if known_value is not None and (in_defaults or (self.include_vars and in_vars)):
            return self._infer_argument_spec(
                var_name,
                known_value,
                existing_opt.get("description") or description,
                existing_opt.get("version_added"),
                is_existing,
                analysis.get("version", "1.0.0"),
                existing_opt=existing_opt,
            )

        # Task/template-only: infer from known values; otherwise accept raw values.
        if known_value is not None:
            arg_spec = self._infer_argument_spec(
                var_name,
                known_value,
                existing_opt.get("description") or description,
                existing_opt.get("version_added"),
                is_existing,
                analysis.get("version", "1.0.0"),
                existing_opt=existing_opt,
            )
            # Value came from vars while include_vars is off — typing only
            arg_spec.default = None
            if "required" not in existing_opt:
                arg_spec.required = not in_vars and var_name not in analysis.get(
                    "optional_vars", set()
                )
            if existing_opt.get("description"):
                arg_spec.description = existing_opt["description"]
            else:
                arg_spec.description = description
            return arg_spec

        version_added = existing_opt.get("version_added")
        if version_added is None and not is_existing:
            version_added = analysis.get(
                "introduced_version", analysis.get("version", "1.0.0")
            )

        no_log = existing_opt.get("no_log")
        if no_log is None and self._should_no_log(var_name):
            no_log = True

        return ArgumentSpec(
            name=var_name,
            type=existing_opt.get("type", "raw"),
            required=existing_opt.get(
                "required",
                not (in_vars or var_name in analysis.get("optional_vars", set())),
            ),
            default=existing_opt.get("default"),
            choices=existing_opt.get("choices"),
            description=existing_opt.get("description") or description,
            elements=existing_opt.get("elements"),
            options=existing_opt.get("options"),
            version_added=version_added,
            no_log=no_log,
        )

    def is_collection_root(self, path: str = ".") -> bool:
        """Check if the current directory is a collection root"""
        path_obj = Path(path).resolve()
        roles = resolve_role_source(path_obj / "roles", path_obj)
        has_roles = roles is not None and roles.is_dir()
        has_galaxy = (path_obj / "galaxy.yml").is_file()

        return has_roles and (has_galaxy or any(roles.iterdir()))

    def find_roles(self, collection_path: str = ".") -> List[str]:
        """Find all roles in the collection"""
        collection = Path(collection_path).resolve()
        roles_dir = resolve_role_source(collection / "roles", collection)
        if roles_dir is None or not roles_dir.is_dir():
            return []

        roles = []
        for item in roles_dir.iterdir():
            source = resolve_role_source(item, roles_dir)
            if source is not None and source.is_dir() and not item.name.startswith("."):
                role_indicators = [
                    "tasks/",
                    "defaults/",
                    "meta/",
                    "handlers/",
                    "templates/",
                    "files/",
                ]
                if any((item / indicator).exists() for indicator in role_indicators):
                    roles.append(item.name)

        return sorted(roles)

    # ---------------------------------------------------- role structure analysis

    def analyze_role_structure(self, role_path: str) -> Dict[str, Any]:
        """Analyze a role's structure to understand its arguments"""
        role_dir = Path(role_path)

        if not role_dir.exists():
            raise FileNotFoundError(f"Role path does not exist: {role_path}")

        if not role_dir.is_dir():
            raise NotADirectoryError(f"Role path is not a directory: {role_path}")

        analysis = {
            "role_name": role_dir.name,
            "defaults": {},
            "vars": {},
            "task_vars": set(),
            "template_vars": set(),
            "variables": {},
            "has_entry_points": False,
            "entry_points": {
                "main": {
                    "variables": {},
                    "description": "",
                    "short_description": "",
                }
            },
            "included_files": set(),
            "all_task_files": set(),
            "file_variables": {},
            "authors": [],
            "meta_description": [],
            "meta_short_description": "",
            "meta_info": {},
            "dependency_vars": set(),
            "version_info": {},
            "version": "1.0.0",
            "is_collection": False,
        }

        version_info = self._detect_version_info(role_dir)
        analysis["version"] = version_info["version"]
        analysis["is_collection"] = version_info["is_collection"]
        analysis["version_info"] = version_info
        if version_info["version"] != "1.0.0":
            self.log_debug(
                f"Detected version: {version_info['version']} ({'collection' if version_info['is_collection'] else 'role'})"
            )
        else:
            self.log_trace(f"Using default version: {version_info['version']}")

        # Analyze defaults/*.yml and vars/*.yml
        analysis["defaults"] = self._load_yaml_mapping_dir(role_dir / "defaults")
        analysis["vars"] = self._load_yaml_mapping_dir(role_dir / "vars")
        if self.infer_nested_options:
            analysis["examples"] = role_example_values(role_dir)

        # Analyze meta/main.yml for author information
        meta_file = find_role_file(role_dir / "meta", "main")
        if meta_file is not None:
            meta_file = resolve_role_source(meta_file, role_dir.resolve() / "meta")
        if meta_file is not None:
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:
                        meta_data = load_role_yaml(content)
                        if isinstance(meta_data, dict):
                            analysis["dependency_vars"] = self._dependency_variables(
                                role_dir, meta_data
                            )
                            authors = self._extract_authors_from_meta(meta_data)
                            analysis["authors"] = authors
                            if authors:
                                self.log_verbose(
                                    f"Found {len(authors)} author(s): {', '.join(authors)}"
                                )

                            descriptions = self._extract_descriptions_from_meta(
                                meta_data
                            )
                            analysis["meta_description"] = descriptions.get(
                                "description", []
                            )
                            analysis["meta_short_description"] = descriptions.get(
                                "short_description", ""
                            )
                            if descriptions.get("description") or descriptions.get(
                                "short_description"
                            ):
                                self.log_verbose(
                                    f"Found description from meta/main.yml"
                                )
                    else:
                        analysis["authors"] = []
                        analysis["meta_description"] = []
                        analysis["meta_short_description"] = ""
            except yaml.YAMLError as e:
                self.log_verbose(f"Invalid YAML in {meta_file}: {e}")
                analysis["authors"] = []
                analysis["meta_description"] = []
                analysis["meta_short_description"] = ""
            except (OSError, IOError) as e:
                self.log_verbose(f"Could not read {meta_file}: {e}")
                analysis["authors"] = []
                analysis["meta_description"] = []
                analysis["meta_short_description"] = ""
            except Exception as e:
                self.log_verbose(f"Could not parse {meta_file}: {e}")
                analysis["authors"] = []
                analysis["meta_description"] = []
                analysis["meta_short_description"] = ""

        # Analyze task files
        self._analyze_task_files(role_dir, analysis)

        # Populate fields expected by tests
        analysis["meta_info"] = {
            "authors": analysis["authors"],
            "description": analysis["meta_description"],
            "short_description": analysis["meta_short_description"],
        }

        # Combine all variables into the 'variables' field expected by tests (as dict)
        all_variables = {}

        if analysis.get("defaults"):
            for var_name, default_value in analysis["defaults"].items():
                if not self._is_valid_role_variable(
                    var_name, role_dir.name
                ) or contains_vault(default_value):
                    continue
                all_variables[var_name] = {
                    "type": "str",
                    "default": default_value,
                    "required": False,
                    "description": f"Variable from defaults: {var_name}",
                }

        if self.include_vars and analysis.get("vars"):
            for var_name, var_value in analysis["vars"].items():
                if (
                    var_name not in all_variables
                    and self._is_valid_role_variable(var_name, role_dir.name)
                    and not contains_vault(var_value)
                ):
                    all_variables[var_name] = {
                        "type": "str",
                        "required": False,
                        "description": f"Variable from vars: {var_name}",
                    }

        for var_name in analysis.get("task_vars", set()):
            if var_name not in all_variables:
                all_variables[var_name] = {
                    "type": "str",
                    "required": any(
                        var_name in usage.required
                        for usage in analysis.get("entry_point_usage", {}).values()
                    )
                    and var_name not in analysis.get("vars", {}),
                    "description": f"Variable used in tasks: {var_name}",
                }

        for var_name in analysis.get("template_vars", set()):
            if var_name not in all_variables:
                all_variables[var_name] = {
                    "type": "str",
                    "required": True,
                    "description": f"Variable used in templates: {var_name}",
                }

        analysis["variables"] = all_variables

        analysis["entry_points"]["main"]["variables"] = all_variables.copy()

        return analysis

    def _detect_version_info(self, role_dir: Path) -> Dict[str, Any]:
        """Detect version information from collection or role metadata"""
        version_info = {"version": "1.0.0", "is_collection": False, "source": "default"}

        current_dir = role_dir
        collection_root = None

        for _ in range(3):
            current_dir = current_dir.parent
            galaxy_file = resolve_role_source(
                current_dir / "galaxy.yml", current_dir.resolve()
            )
            if galaxy_file is not None and galaxy_file.is_file():
                collection_root = current_dir
                break

        if collection_root:
            try:
                with open(collection_root / "galaxy.yml", "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:
                        galaxy_data = yaml.safe_load(content)
                        if isinstance(galaxy_data, dict) and "version" in galaxy_data:
                            version_info["version"] = str(galaxy_data["version"])
                            version_info["is_collection"] = True
                            version_info["source"] = "collection"
                            return version_info
            except Exception as e:
                self.log_verbose(f"Could not parse galaxy.yml: {e}")

        meta_file = resolve_role_source(
            role_dir / "meta" / "main.yml", role_dir.resolve() / "meta"
        )
        if meta_file is not None:
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:
                        meta_data = yaml.safe_load(content)
                        if isinstance(meta_data, dict):
                            version_fields = [
                                "version",
                                "galaxy_info.version",
                                "galaxy_info.role_version",
                            ]

                            for field in version_fields:
                                version = self._get_nested_value(meta_data, field)
                                if version:
                                    version_info["version"] = str(version)
                                    version_info["is_collection"] = False
                                    version_info["source"] = "role"
                                    return version_info
            except Exception as e:
                self.log_verbose(f"Could not parse meta/main.yml for version: {e}")

        return version_info

    def _extract_authors_from_meta(self, meta_data: Dict[str, Any]) -> List[str]:
        """Extract author information from meta/main.yml data"""
        authors = []

        author_fields = [
            "author",
            "authors",
            "galaxy_info.author",
            "galaxy_info.authors",
        ]

        for field in author_fields:
            value = self._get_nested_value(meta_data, field)
            if value:
                if isinstance(value, str):
                    authors.append(value.strip())
                elif isinstance(value, list):
                    for author in value:
                        if isinstance(author, str) and author.strip():
                            authors.append(author.strip())
                break

        unique_authors = []
        for author in authors:
            if author not in unique_authors:
                unique_authors.append(author)

        return unique_authors

    def _extract_descriptions_from_meta(
        self, meta_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Extract description information from meta/main.yml data"""
        descriptions = {"description": [], "short_description": ""}

        description_fields = [
            "description",
            "galaxy_info.description",
            "galaxy_info.role_description",
        ]

        short_description_fields = [
            "short_description",
            "galaxy_info.short_description",
            "galaxy_info.summary",
        ]

        for field in description_fields:
            value = self._get_nested_value(meta_data, field)
            if value:
                if isinstance(value, str):
                    descriptions["description"] = value.strip()
                elif isinstance(value, list):
                    desc_lines = []
                    for line in value:
                        if isinstance(line, str) and line.strip():
                            desc_lines.append(line.strip())
                    descriptions["description"] = desc_lines
                break

        for field in short_description_fields:
            value = self._get_nested_value(meta_data, field)
            if value and isinstance(value, str):
                descriptions["short_description"] = value.strip()
                break

        return descriptions

    def _get_nested_value(self, data: Dict[str, Any], path: str) -> Any:
        """Get a nested value from a dictionary using dot notation"""
        keys = path.split(".")
        current = data

        for key in keys:
            if isinstance(current, dict) and key in current:
                current = current[key]
            else:
                return None

        return current

    def _dependency_variables(self, role_dir: Path, meta_data: dict) -> set[str]:
        """Find defaults and vars supplied by unconditional local role dependencies."""
        role_dir = role_dir.resolve()
        roles_dir = role_dir.parent
        galaxy = find_role_file(roles_dir.parent, "galaxy")
        galaxy = resolve_role_source(galaxy, roles_dir.parent) if galaxy else None
        collection = self._safe_load_yaml_file(galaxy) if galaxy else None
        namespace = (
            (collection.get("namespace"), collection.get("name"))
            if isinstance(collection, dict)
            else ()
        )
        seen = {role_dir}

        def visit(metadata):
            supplied = set()
            dependencies = metadata.get("dependencies")
            for dependency in dependencies if isinstance(dependencies, list) else ():
                name = dependency
                if isinstance(dependency, dict):
                    if dependency.get("when", True) is not True:
                        continue
                    name = dependency.get("role")
                if not isinstance(name, str):
                    continue
                parts = name.split(".")
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", parts[-1]):
                    continue
                if len(parts) != 1 and tuple(parts[:-1]) != namespace:
                    continue
                source = resolve_role_source(roles_dir / parts[-1], roles_dir)
                if source is None or source in seen or not source.is_dir():
                    continue
                seen.add(source)
                for directory in ("defaults", "vars"):
                    supplied.update(self._load_yaml_mapping_dir(source / directory))
                meta = find_role_file(source / "meta", "main")
                meta = resolve_role_source(meta, source / "meta") if meta else None
                data = self._safe_load_yaml_file(meta) if meta else None
                if isinstance(data, dict):
                    supplied.update(visit(data))
            return supplied

        return visit(meta_data)

    def _analyze_task_files(self, role_dir: Path, analysis: Dict[str, Any]):
        """Discover includes by full path, then analyze each entry point in context."""
        role_dir = role_dir.resolve()
        tasks_dir = role_dir / "tasks"
        analyzer = TaskAnalyzer(self, role_dir)
        known_defaults = analysis.get("defaults", {})
        internal = set(analysis.get("dependency_vars", ())) - known_defaults.keys()
        paths = {}
        suffix_priority = {".yml": 0, ".yaml": 1, ".json": 2, "": 3}
        if resolve_role_source(tasks_dir, tasks_dir) is not None and tasks_dir.is_dir():
            for path in sorted(tasks_dir.rglob("*")):
                if any(
                    part.startswith(".") or part.endswith("~")
                    for part in path.relative_to(tasks_dir).parts
                ):
                    continue
                if (
                    path.suffix not in {".yml", ".yaml", ".json"}
                    and path.name != "main"
                ):
                    continue
                if not path.is_file():
                    continue
                key = task_file_key(path, tasks_dir)
                if (
                    key not in paths
                    or suffix_priority[path.suffix] < suffix_priority[paths[key].suffix]
                ):
                    paths[key] = path
        analysis["tasks_dir"] = tasks_dir
        analysis["file_includes_map"] = {}
        all_included = set()
        sources = {}
        for key, path in paths.items():
            source = resolve_role_source(path, tasks_dir)
            if source is not None and isinstance(analyzer.load(source)[1], list):
                sources[key] = source
        role_vars = internal | (
            set()
            if self.include_vars
            else analysis.get("vars", {}).keys() - analysis.get("defaults", {}).keys()
        )
        keys_by_source = {}
        for key, source in sources.items():
            keys_by_source.setdefault(source, set()).add(key)
        for key, source in sources.items():
            analysis["all_task_files"].add(key)
            _, tasks = analyzer.load(source)
            includes = set()
            for task in walk_tasks(tasks):
                target = include_target(task)
                resolved = analyzer.resolve_include(target, source.parent)
                if resolved is not None:
                    includes.update(keys_by_source.get(resolved, ()))
            all_included.update(includes)
            analysis["file_includes_map"][key] = includes
            analysis["file_variables"][key] = analyzer.analyze_file(
                source, bound=role_vars, follow_includes=False
            ).names
        analysis["included_files"] = all_included
        self._determine_entry_points(
            [paths[key] for key in sources], all_included, analysis
        )

        analyzer.template_usage = VariableUsage()
        entry_usage = {}
        for name in analysis["entry_points"]:
            entry_usage[name] = (
                analyzer.analyze_file(sources[name], bound=role_vars)
                if name in sources
                else VariableUsage()
            )
        analysis["entry_point_usage"] = entry_usage
        handler_usage = VariableUsage()
        handlers_dir = role_dir / "handlers"
        handler_path = find_role_file(handlers_dir, "main")
        if handler_path is not None:
            handler_path = resolve_role_source(handler_path, handlers_dir)
        if handler_path is not None:
            handler_analyzer = TaskAnalyzer(self, role_dir, tasks_dir=handlers_dir)
            if isinstance(handler_analyzer.load(handler_path)[1], list):
                handler_usage = handler_analyzer.analyze_file(
                    handler_path, bound=role_vars
                )
                handler_usage.required.clear()
                handler_usage.required_fields.clear()
                analyzer.template_usage.update(handler_analyzer.template_usage)
        analysis["handler_usage"] = handler_usage
        analysis["task_vars"] = (
            set().union(*(usage.names for usage in entry_usage.values()))
            | handler_usage.names
        )
        # Templates have already been analyzed at their call sites with the task
        # scope. Do not reintroduce their bound names through the legacy fallback.
        analysis["template_vars"] = analyzer.template_usage.names
        default_usages = {}
        values = analysis.get("vars", {}) | known_defaults
        available = values.keys() | internal
        potentially_undefined = set()
        vaulted = {name for name, value in values.items() if contains_vault(value)}
        expressions = {}
        for name, value in values.items():
            usage = VariableUsage()
            templates = tuple(template_strings(value))
            expressions[name] = tuple(
                template_expression(template) for template in templates
            )
            for template in templates:
                usage.update(analyzer.value_usage(template))
            default_usages[name] = usage
            if usage.filtered(analyzer.is_role_variable).required - available:
                potentially_undefined.add(name)
        while True:

            def unavailable(name):
                return analyzer.is_role_variable(name) and (
                    name not in available or name in potentially_undefined
                )

            unsafe = {
                name
                for name, usage in default_usages.items()
                if usage.required & potentially_undefined
                or any(
                    may_return_undefined(expr, unavailable)
                    for expr in expressions[name]
                )
            } - potentially_undefined
            encrypted = {
                name for name, usage in default_usages.items() if usage.names & vaulted
            } - vaulted
            if not unsafe and not encrypted:
                break
            potentially_undefined.update(unsafe)
            vaulted.update(encrypted)
        analysis["default_usages"] = default_usages
        analysis["unsafe_defaults"] = potentially_undefined
        analysis["vaulted_defaults"] = vaulted

    def _determine_entry_points(
        self, task_files: List[Path], all_included_files: set, analysis: Dict[str, Any]
    ):
        """Determine which task files are entry points"""
        standalone_files = set()
        for task_file in task_files:
            tasks_dir = analysis.get("tasks_dir", task_file.parent)
            name = task_file_key(task_file, tasks_dir)
            if name != "main" and name not in all_included_files:
                standalone_files.add(name)

        if "main" not in analysis["entry_points"]:
            analysis["entry_points"]["main"] = {
                "variables": {},
                "description": "",
                "short_description": "",
            }

        if standalone_files:
            for file_name in sorted(standalone_files):
                if file_name not in analysis["entry_points"]:
                    analysis["entry_points"][file_name] = {
                        "variables": {},
                        "description": f"Entry point for {file_name}",
                        "short_description": f"Standalone task file: {file_name}",
                    }
            analysis["has_entry_points"] = True
            self.log_debug(
                f"Found standalone entry points: {', '.join(sorted(standalone_files))}"
            )
            if all_included_files:
                self.log_debug(
                    f"Files included by others (not entry points): {', '.join(sorted(all_included_files))}"
                )
        else:
            self.log_debug(f"Only 'main' entry point found")
            if all_included_files:
                self.log_debug(
                    f"All other files are included: {', '.join(sorted(all_included_files))}"
                )

    # -------------------------------------------- collection / role processing

    def process_collection(self, collection_path: str = "."):
        """Process all roles in a collection"""
        self.log_section("PROCESSING ANSIBLE COLLECTION")

        if not self.is_collection_root(collection_path):
            raise CollectionNotFoundError(
                f"{collection_path} does not appear to be an Ansible collection root. "
                "Expected to find a 'roles/' directory and preferably 'galaxy.yml'"
            )

        roles = self.find_roles(collection_path)
        if not roles:
            raise CollectionNotFoundError(f"No roles found in {collection_path}/roles/")

        self.processed_roles.clear()
        self._role_specs.clear()
        self.stats = dict.fromkeys(self.stats, 0)

        self.log_info(
            f"Found {len(roles)} roles in collection: {', '.join(roles)}", False
        )

        for role_name in roles:
            self.current_role = role_name
            self.log_info(f"Processing role: {role_name}", False)
            role_path = Path(collection_path) / "roles" / role_name

            try:
                self.process_single_role(str(role_path), role_name)
                if not self.collection_mode:
                    if not self.validate_specs():
                        raise ValidationError(f"Validation failed for {role_name}")
                    self._role_specs[role_name] = self.generate_yaml()
                self.processed_roles.append(role_name)
                self.stats["roles_processed"] += 1
            except Exception as e:
                self.log_error(f"Error processing role {role_name}: {e}", False)
                self.stats["roles_failed"] += 1
                continue

        self.current_role = ""
        self.log_summary()

        if self.stats["roles_failed"] > 0:
            raise GeneratorError(
                f"{self.stats['roles_failed']} role(s) failed during processing"
            )

    def _merge_included_variables(
        self,
        entry_point: EntryPointSpec,
        entry_point_name: str,
        analysis: Dict[str, Any],
        existing_options: Dict[str, Dict[str, Any]] = None,
    ):
        """Merge variables from included task files into the entry point (recursive)."""
        if existing_options is None:
            existing_options = {}

        included_files = analysis.get("file_includes_map", {}).get(
            entry_point_name, set()
        )
        file_variables = analysis.get("file_variables", {})

        def collect_recursive_variables(file_name: str, visited: set):
            if file_name in visited:
                return
            visited.add(file_name)

            if file_name in file_variables:
                for var_name in file_variables[file_name]:
                    if var_name in entry_point.options:
                        continue
                    existing_opt = existing_options.get(var_name, {})
                    description = existing_opt.get("description") or (
                        f"Variable used in included task file: {file_name}.yml"
                    )
                    arg_spec = self._build_task_argument_spec(
                        var_name, analysis, existing_opt, description
                    )
                    entry_point.options[var_name] = arg_spec
                    req_status = "required" if arg_spec.required else "optional"
                    self.log_debug(
                        f"Added {req_status} variable from {file_name}.yml: {var_name}"
                    )

            for sub_included in analysis.get("file_includes_map", {}).get(
                file_name, set()
            ):
                collect_recursive_variables(sub_included, visited)

        visited_files = set()
        for included_file in included_files:
            collect_recursive_variables(included_file, visited_files)

    def _add_entry_point_variables(
        self,
        entry_point: EntryPointSpec,
        entry_point_name: str,
        analysis: Dict[str, Any],
        existing_options: Dict[str, Dict[str, Any]] = None,
    ):
        """Add variables found directly in the entry point file itself"""
        if existing_options is None:
            existing_options = {}

        file_variables = analysis.get("file_variables", {})
        entry_point_vars = file_variables.get(entry_point_name, set())

        self.log_debug(
            f"Adding variables from entry point file '{entry_point_name}': "
            f"{sorted(entry_point_vars) if entry_point_vars else 'none'}"
        )

        for var_name in entry_point_vars:
            if var_name in entry_point.options:
                continue
            existing_opt = existing_options.get(var_name, {})
            description = existing_opt.get("description") or (
                f"Variable used in {entry_point_name} entry point"
            )
            arg_spec = self._build_task_argument_spec(
                var_name, analysis, existing_opt, description
            )
            entry_point.options[var_name] = arg_spec
            req_status = "required" if arg_spec.required else "optional"
            self.log_debug(
                f"Added {req_status} variable from entry point {entry_point_name}: {var_name}"
            )

    def _create_entry_point_spec(
        self,
        entry_point_name: str,
        role_name: str,
        analysis: Dict[str, Any],
        existing_specs: Dict[str, Any] = None,
    ) -> EntryPointSpec:
        """Create an entry point specification from analysis data, preserving existing descriptions"""
        if existing_specs is None:
            existing_specs = {}

        self.log_debug(f"Creating specs for entry point: {entry_point_name}")

        if "description" in existing_specs:
            description = existing_specs["description"]
            self.log_trace(f"Using existing description for entry point")
        elif analysis.get("meta_description"):
            description = analysis["meta_description"]
            self.log_trace(f"Using description from meta/main.yml")
        else:
            description_lines = [
                f"Automatically generated argument specification for the {role_name} role.",
                f"Entry point: {entry_point_name}",
            ]

            included_files = analysis.get("file_includes_map", {}).get(
                entry_point_name, set()
            )
            if included_files:
                description_lines.append(
                    f"Includes task files: {', '.join(sorted(included_files))}"
                )

            description = description_lines

        if "short_description" in existing_specs:
            short_description = existing_specs["short_description"]
            self.log_trace(f"Using existing short_description for entry point")
        elif analysis.get("meta_short_description"):
            short_description = analysis["meta_short_description"]
            self.log_trace(f"Using short_description from meta/main.yml")
        else:
            short_description = f"Auto-generated specs for {role_name} role - {entry_point_name} entry point"

        if "author" in existing_specs:
            author = existing_specs["author"]
            self.log_trace(f"Using existing author for entry point")
        else:
            author = analysis.get("authors", [])
            if author:
                self.log_trace(
                    f"Using author(s) from meta/main.yml: {', '.join(author)}"
                )

        entry_point = EntryPointSpec(
            name=entry_point_name,
            short_description=short_description,
            description=description,
            author=author,
            extra_fields={
                key: value
                for key, value in existing_specs.items()
                if key not in ENTRY_FIELDS
            },
        )

        # Preserve conditionals from existing specs
        entry_point.required_if = existing_specs.get("required_if") or None
        entry_point.required_one_of = existing_specs.get("required_one_of") or None
        entry_point.mutually_exclusive = (
            existing_specs.get("mutually_exclusive") or None
        )
        entry_point.required_together = existing_specs.get("required_together") or None

        existing_options = existing_specs.get("options", {})
        if existing_options:
            self.log_trace(
                f"Existing options for entry point: {list(existing_options.keys())}"
            )

        task_usage = analysis.get("entry_point_usage", {}).get(
            entry_point_name, VariableUsage()
        )
        handler_usage = analysis.get("handler_usage")
        if handler_usage is not None:
            task_usage = VariableUsage()
            task_usage.update(
                analysis.get("entry_point_usage", {}).get(
                    entry_point_name, VariableUsage()
                )
            )
            task_usage.update(handler_usage)
        defaults = {
            name: value
            for name, value in analysis["defaults"].items()
            if entry_point_name == "main" or name in task_usage.names
        }
        default_usage = VariableUsage()
        analyzed_values = defaults.keys()
        if self.include_vars:
            analyzed_values = analyzed_values | {
                name
                for name in analysis["vars"]
                if entry_point_name == "main" or name in task_usage.names
            }
        for name in analyzed_values:
            default_usage.update(
                analysis.get("default_usages", {}).get(name, VariableUsage())
            )
        internal = (
            analysis["defaults"].keys()
            | analysis.get("vars", {}).keys()
            | analysis.get("dependency_vars", set())
        )
        default_usage = default_usage.filtered(
            lambda name: name not in internal
            and self._is_valid_role_variable(name, analysis.get("role_name", ""))
        )
        usage = VariableUsage()
        usage.update(task_usage)
        default_usage.required.clear()
        usage.update(default_usage)
        version = analysis.get("introduced_version", analysis["version"])

        for var_name, var_value in defaults.items():
            if not self._is_valid_role_variable(
                var_name, analysis.get("role_name", "")
            ):
                continue
            existing_opt = existing_options.get(var_name, {})
            existing_desc = existing_opt.get("description")
            existing_version = existing_opt.get("version_added")
            is_existing = existing_opt.get("_existing", False)

            self.log_trace(
                f"Processing default variable '{var_name}': existing={is_existing}, "
                f"has_existing_version={bool(existing_version)}"
            )

            arg_spec = self._infer_argument_spec(
                var_name,
                var_value,
                existing_desc,
                existing_version,
                is_existing,
                version,
                existing_opt=existing_opt,
            )
            entry_point.options[var_name] = arg_spec

        if self.include_vars:
            for var_name, var_value in analysis["vars"].items():
                if not self._is_valid_role_variable(
                    var_name, analysis.get("role_name", "")
                ):
                    continue
                if entry_point_name != "main" and var_name not in usage.names:
                    continue
                if var_name in entry_point.options:
                    continue
                existing_opt = existing_options.get(var_name, {})
                existing_desc = existing_opt.get("description")
                existing_version = existing_opt.get("version_added")
                is_existing = existing_opt.get("_existing", False)
                arg_spec = self._infer_argument_spec(
                    var_name,
                    var_value,
                    existing_desc,
                    existing_version,
                    is_existing,
                    version,
                    existing_opt=existing_opt,
                )
                if not existing_desc:
                    arg_spec.description = f"{arg_spec.description} (defined in vars)"
                # Value from vars becomes the default; keep optional unless curated otherwise
                if "required" not in existing_opt:
                    arg_spec.required = False
                entry_point.options[var_name] = arg_spec

        if "entry_point_usage" in analysis:
            scoped_analysis = dict(analysis, optional_vars=usage.names - usage.required)
            for var_name in sorted(usage.names):
                if var_name not in entry_point.options:
                    entry_point.options[var_name] = self._build_task_argument_spec(
                        var_name,
                        scoped_analysis,
                        existing_options.get(var_name, {}),
                        self._generate_smart_description(var_name, None, "raw"),
                    )
        else:
            self._add_entry_point_variables(
                entry_point, entry_point_name, analysis, existing_options
            )
            self._merge_included_variables(
                entry_point, entry_point_name, analysis, existing_options
            )

        # Older analysis dictionaries do not carry template call-site usage.
        if entry_point_name == "main" and "entry_point_usage" not in analysis:
            for var_name in analysis.get("template_vars", set()):
                if var_name in entry_point.options:
                    continue
                existing_opt = existing_options.get(var_name, {})
                description = existing_opt.get("description") or (
                    f"Variable used in templates: {var_name}"
                )
                entry_point.options[var_name] = self._build_task_argument_spec(
                    var_name, analysis, existing_opt, description
                )

        # Keep manually curated options that were not rediscovered
        for opt_name, opt_data in existing_options.items():
            if opt_name in entry_point.options:
                continue
            if not isinstance(opt_data, dict):
                continue
            entry_point.options[opt_name] = ArgumentSpec.from_existing_dict(
                opt_name, opt_data
            )
            self.log_debug(f"Preserved existing option not rediscovered: {opt_name}")

        for name, spec in entry_point.options.items():
            if spec.options and spec.type == "list" and spec.elements is None:
                spec.elements = "dict"
            if name in existing_options:
                original = existing_options[name]
                spec.required_explicit = "required" in original
                spec.extra_fields = {
                    key: value
                    for key, value in original.items()
                    if key not in OPTION_FIELDS
                    and key not in {"_existing", "_prefer_existing_default"}
                }
                continue
            hints = usage.types.get(name, ())
            if len(hints) == 1 and (
                contains_template(defaults.get(name))
                or (name not in defaults and spec.type == "raw")
            ):
                spec.type = next(iter(hints))
            if (
                spec.type == "list"
                and spec.elements is None
                and name in usage.list_of_dicts
            ):
                spec.elements = "dict"

        fields_by_option = {}
        required_by_option = {}
        open_by_option = {}
        for observed, grouped in (
            (task_usage.fields, fields_by_option),
            (task_usage.required_fields, required_by_option),
            (task_usage.open_fields, open_by_option),
        ):
            for name, *path in observed:
                grouped.setdefault(name, set()).add(tuple(path))
        for name, fields in fields_by_option.items():
            spec = entry_point.options.get(name)
            if spec is None:
                continue
            if name in existing_options and (
                not self.infer_nested_options
                or spec.type not in {"list", "dict"}
                or "options" in existing_options[name]
            ):
                continue
            existing_opt = existing_options.get(name, {})
            existing_default = existing_opt.get("default")
            apply_nested_fields(
                spec,
                fields,
                required_by_option.get(name, set()),
                open_by_option.get(name, set()),
                self._lookup_known_value(name, analysis),
                analysis.get("examples", {}).get(name, ()),
                self.infer_nested_options,
                extra_samples=(
                    (existing_default,) if existing_default is not None else ()
                ),
            )

        # Ansible eagerly resolves declared option values from task vars during
        # validation. Omit vault-backed options, and omit unsafe computed defaults
        # that are only referenced conditionally (skipped tasks must not evaluate
        # them); keep unconditionally used options declarable without a default so
        # callers can still override them as role parameters.
        unsafe_defaults = analysis.get("unsafe_defaults", ())
        for values in (analysis["defaults"], analysis["vars"]):
            for name, value in values.items():
                if name in existing_options:
                    continue
                if (
                    contains_vault(value)
                    or name in analysis.get("vaulted_defaults", ())
                    or (name in unsafe_defaults and name not in task_usage.required)
                ):
                    entry_point.options.pop(name, None)

        return entry_point

    def process_single_role(self, role_path: str, role_name: str = None):
        """Process a single role to generate argument specs"""
        role_dir = Path(role_path)
        if role_name is None:
            role_name = role_dir.name

        self.current_role = role_name

        self.log_verbose("Analyzing role structure...")
        self.variable_context.clear()

        analysis = self.analyze_role_structure(role_path)

        existing_specs = self.load_existing_specs(role_path, strict=True)
        analysis["introduced_version"] = analysis["version"] if existing_specs else None
        schema_specs, exclusions, infer = self._load_schema(role_name)
        if infer:
            for key, schema_entry in schema_specs.items():
                existing = existing_specs.get(key, {})
                existing_options = existing.get("options", {})
                schema_options = schema_entry.get("options", {})
                merged_options = {}
                for option_name in (*existing_options, *schema_options):
                    existing_option = existing_options.get(option_name)
                    schema_option = schema_options.get(option_name)
                    if isinstance(existing_option, dict) and isinstance(
                        schema_option, dict
                    ):
                        merged_options[option_name] = {
                            **existing_option,
                            **schema_option,
                        }
                    else:
                        merged_options[option_name] = (
                            schema_option
                            if schema_option is not None
                            else existing_option
                        )
                existing_specs[key] = {
                    **existing,
                    **schema_entry,
                    "options": merged_options,
                }
        else:
            existing_specs = schema_specs
        if existing_specs:
            self.log_verbose(
                f"Loaded existing specs for entry points: {list(existing_specs.keys())}"
            )
        else:
            self.log_verbose("No existing argument specs found")

        self.entry_points.clear()

        inferred_entries = analysis["entry_points"] if infer else ()
        entry_names = dict.fromkeys((*inferred_entries, *existing_specs))
        for entry_point_name in entry_names:
            existing_entry_specs = existing_specs.get(entry_point_name, {})
            if existing_entry_specs:
                existing_options_count = len(existing_entry_specs.get("options", {}))
                self.log_debug(
                    f"Entry point '{entry_point_name}' has {existing_options_count} existing options"
                )
            else:
                self.log_debug(
                    f"Entry point '{entry_point_name}' has no existing specs"
                )

            if entry_point_name in inferred_entries:
                entry_point = self._create_entry_point_spec(
                    entry_point_name, role_name, analysis, existing_entry_specs
                )
            else:
                entry_point = EntryPointSpec.from_existing_dict(
                    entry_point_name, existing_entry_specs
                )
            for name in exclusions:
                entry_point.options.pop(name, None)
            self.add_entry_point(entry_point)

        if self.collection_mode:
            if not self.validate_specs():
                raise ValidationError(f"Validation failed for {role_name}")
            self.save_role_specs(role_path, role_name, clear_existing=not infer)

        self.stats["entry_points_created"] += len(entry_names)

        self.log_verbose(f"Generated specs for {len(entry_names)} entry point(s)")
        self.log_verbose(f"Found {len(analysis['defaults'])} default variables")

        total_vars = 0
        new_vars = 0
        existing_vars = 0

        for entry_point_name in entry_names:
            if entry_point_name in self.entry_points:
                entry_point = self.entry_points[entry_point_name]
                prior_options = existing_specs.get(entry_point_name, {}).get(
                    "options", {}
                )
                for var_name in entry_point.options:
                    total_vars += 1
                    if var_name in prior_options:
                        existing_vars += 1
                    else:
                        new_vars += 1

        self.stats["total_variables"] += total_vars
        self.stats["new_variables"] += new_vars
        self.stats["existing_variables"] += existing_vars

        if total_vars > 0:
            self.log_verbose(
                f"Option tracking: {new_vars} new variables, {existing_vars} existing variables"
            )

    def _load_schema(self, role_name):
        if self.schema_dir is None:
            return {}, (), True
        if not self.schema_dir.is_dir():
            raise ConfigError(f"Schema directory does not exist: {self.schema_dir}")
        path = self.schema_dir / f"{role_name}.yml"
        if not path.exists():
            return {}, (), True
        if resolve_role_source(path, self.schema_dir) is None:
            raise ConfigError(f"Schema file is outside the schema directory: {path}")
        try:
            with path.open(encoding="utf-8") as stream:
                document = load_role_yaml(stream)
            self._parse_specs_document(document)
            exclusions = document.get("exclude_variables", [])
            if not isinstance(exclusions, list) or not all(
                isinstance(name, str) for name in exclusions
            ):
                raise ValueError("exclude_variables must be a list of names")
            infer = document.get("infer", True)
            if not isinstance(infer, bool):
                raise ValueError("infer must be a boolean")
            entries = self._mark_existing_options(document)
            if infer:
                for entry in entries.values():
                    for option in entry["options"].values():
                        if "default" in option:
                            option["_prefer_existing_default"] = True
            return entries, exclusions, infer
        except (OSError, UnicodeError, yaml.YAMLError, ValueError) as error:
            raise ConfigError(f"Could not load schema from {path}: {error}") from error

    def _read_role_specs(self, role_dir: Path):
        """Read the argument specs Ansible will use, if the role defines any."""
        dedicated = dedicated_specs_path(role_dir)
        path = dedicated or find_role_file(role_dir / "meta", "main")
        if path is None:
            return None, None
        source = resolve_role_source(path, role_dir.resolve() / "meta")
        if source is None:
            raise ConfigError(
                f"Spec source is outside the role's meta directory: {path}"
            )
        with source.open(encoding="utf-8") as stream:
            document = load_role_yaml(stream)
        if not isinstance(document, dict) or "argument_specs" not in document:
            if dedicated is not None:
                raise ConfigError(f"Expected an argument_specs mapping in {path}")
            return None, None
        return path, document

    def load_existing_specs(
        self, role_path: str, *, strict: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """Read curated entry points and options with their original metadata."""
        try:
            path, document = self._read_role_specs(Path(role_path))
            if path is None:
                return {}
            self._parse_specs_document(document)
        except (
            OSError,
            UnicodeError,
            yaml.YAMLError,
            ValueError,
            ConfigError,
        ) as error:
            message = f"Could not load existing specs for {role_path}: {error}"
            if strict:
                raise ConfigError(message) from error
            self.log_verbose(message)
            return {}

        return self._mark_existing_options(document)

    @staticmethod
    def _mark_existing_options(document):
        return {
            name: {
                **entry,
                "options": {
                    option: {**data, "_existing": True}
                    for option, data in entry.get("options", {}).items()
                },
            }
            for name, entry in document["argument_specs"].items()
        }

    def load_role_specs_for_validation(self, role_path: str) -> Path | None:
        """Load the same role metadata that generation reads."""
        try:
            path, document = self._read_role_specs(Path(role_path))
            self.entry_points = (
                self._parse_specs_document(document) if path is not None else {}
            )
        except (
            OSError,
            UnicodeError,
            yaml.YAMLError,
            ValueError,
            ConfigError,
        ) as error:
            raise ConfigError(
                f"Could not load specs for {role_path}: {error}"
            ) from error
        return path

    # ---------------------------------------------------------------- interactive mode

    def interactive_mode(self):
        """Interactive mode to create argument specs"""
        print("=== Ansible Argument Specs Generator ===")
        print("Interactive mode - Press Ctrl+C to exit\n")

        try:
            entry_name = input("Entry point name (default: main): ").strip() or "main"
            short_desc = input("Short description: ").strip()

            print("\nLong description (press Enter on empty line to finish):")
            description = []
            while True:
                line = input()
                if not line:
                    break
                description.append(line)

            print("\nAuthor(s) (press Enter on empty line to finish):")
            authors = []
            while True:
                line = input().strip()
                if not line:
                    break
                authors.append(line)

            entry_point = EntryPointSpec(
                name=entry_name,
                short_description=short_desc,
                description=description,
                author=authors,
            )

            print(f"\n=== Adding arguments for '{entry_name}' entry point ===")
            while True:
                print("\nAdd new argument? (y/n): ", end="")
                if input().lower() != "y":
                    break

                arg_spec = self._get_argument_interactive()
                if arg_spec:
                    entry_point.options[arg_spec.name] = arg_spec

            self._get_conditionals_interactive(entry_point)

            self.add_entry_point(entry_point)

        except KeyboardInterrupt:
            print("\nExiting...")
            sys.exit(0)

    def _get_argument_interactive(self) -> Optional[ArgumentSpec]:
        """Get argument specification interactively"""
        try:
            name = input("Argument name: ").strip()
            if not name:
                return None

            print(f"Available types: {', '.join([t.value for t in ArgumentType])}")
            arg_type = input("Type (default: str): ").strip() or "str"

            description = input("Description: ").strip()

            required = input("Required? (y/n, default: n): ").lower().startswith("y")

            default_val = input("Default value (press Enter for none): ").strip()
            if default_val:
                if arg_type == "bool":
                    default_val = default_val.lower() in ["true", "yes", "1", "on"]
                elif arg_type == "int":
                    default_val = int(default_val)
                elif arg_type == "float":
                    default_val = float(default_val)
                elif arg_type in ["list", "dict"]:
                    try:
                        default_val = json.loads(default_val)
                    except json.JSONDecodeError:
                        print("Warning: Could not parse as JSON, using as string")
            else:
                default_val = None

            choices = None
            if input("Has choices? (y/n): ").lower().startswith("y"):
                choices_str = input("Choices (comma-separated): ")
                choices = [c.strip() for c in choices_str.split(",") if c.strip()]

            elements = None
            if arg_type in ["list", "dict"]:
                elements = (
                    input(f"Element type for {arg_type} (default: str): ").strip()
                    or "str"
                )

            version_added = None
            version_input = input("Version added (press Enter for none): ").strip()
            if version_input:
                version_added = version_input

            return ArgumentSpec(
                name=name,
                type=arg_type,
                required=required,
                default=default_val,
                choices=choices,
                description=description,
                elements=elements,
                version_added=version_added,
            )

        except (ValueError, KeyboardInterrupt) as e:
            print(f"Error: {e}")
            return None

    def _get_conditionals_interactive(self, entry_point: EntryPointSpec):
        """Get conditional requirements interactively"""
        print("\n=== Conditional Requirements ===")

        if input("Add required_if conditions? (y/n): ").lower().startswith("y"):
            entry_point.required_if = []
            while True:
                condition = input("Condition (param,value,required_params): ").strip()
                if not condition:
                    break
                try:
                    parts = [p.strip() for p in condition.split(",")]
                    if len(parts) >= 3:
                        param = parts[0]
                        value = parts[1]
                        required = parts[2:]
                        entry_point.required_if.append([param, value, required])
                except Exception as e:
                    print(f"Error parsing condition: {e}")

        if input("Add required_one_of groups? (y/n): ").lower().startswith("y"):
            entry_point.required_one_of = []
            while True:
                group = input("Group (comma-separated params): ").strip()
                if not group:
                    break
                params = [p.strip() for p in group.split(",")]
                entry_point.required_one_of.append(params)

        if input("Add mutually_exclusive groups? (y/n): ").lower().startswith("y"):
            entry_point.mutually_exclusive = []
            while True:
                group = input("Group (comma-separated params): ").strip()
                if not group:
                    break
                params = [p.strip() for p in group.split(",")]
                entry_point.mutually_exclusive.append(params)

        if input("Add required_together groups? (y/n): ").lower().startswith("y"):
            entry_point.required_together = []
            while True:
                group = input("Group (comma-separated params): ").strip()
                if not group:
                    break
                params = [p.strip() for p in group.split(",")]
                entry_point.required_together.append(params)

    # --------------------------------------------------------- from file loaders

    def from_defaults_file(self, defaults_file: str, entry_name: str = "main"):
        """Generate specs from a defaults/main.yml file"""
        if not os.path.exists(defaults_file):
            raise ConfigError(f"Defaults file not found: {defaults_file}")

        with open(defaults_file, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                self.log_verbose(f"Warning: Defaults file is empty: {defaults_file}")
                defaults = {}
            else:
                defaults = load_role_yaml(content)
                if not isinstance(defaults, dict):
                    self.log_verbose(
                        f"Warning: Defaults file does not contain a dictionary: {defaults_file}"
                    )
                    defaults = {}

        entry_point = EntryPointSpec(
            name=entry_name,
            short_description=f"Auto-generated from {defaults_file}",
        )

        for var_name, var_value in defaults.items():
            if not self._is_valid_role_variable(var_name) or contains_vault(var_value):
                continue
            arg_spec = self._infer_argument_spec(
                var_name, var_value, None, None, False, "1.0.0"
            )
            entry_point.options[var_name] = arg_spec

        self.add_entry_point(entry_point)
        self.log_info(
            f"Generated specs for {len(entry_point.options)} variables from {defaults_file}",
            role_prefix=False,
        )

    def from_config_file(self, config_file: str):  # noqa: C901
        """Generate specs from a configuration file (JSON or YAML)"""
        if not os.path.exists(config_file):
            raise ConfigError(f"Config file not found: {config_file}")

        with open(config_file, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                raise ConfigError(f"Config file is empty: {config_file}")

            if config_file.endswith(".json"):
                config = json.loads(content)
            else:
                config = yaml.safe_load(content)

        if not isinstance(config, dict):
            raise ConfigError(f"Config file must contain a dictionary: {config_file}")

        if "entry_points" not in config:
            raise ConfigError(
                f"Config file must contain 'entry_points' section: {config_file}"
            )

        for entry_name, entry_config in config.get("entry_points", {}).items():
            if not isinstance(entry_config, dict):
                self.log_verbose(
                    f"Warning: Skipping invalid entry point '{entry_name}' - must be a dictionary"
                )
                continue

            entry_point = EntryPointSpec(
                name=entry_name,
                short_description=entry_config.get("short_description", ""),
                description=entry_config.get("description", []),
                author=entry_config.get("author", []),
            )

            for arg_name, arg_config in entry_config.get("arguments", {}).items():
                if not isinstance(arg_config, dict):
                    self.log_verbose(
                        f"Warning: Skipping invalid argument '{arg_name}' - must be a dictionary"
                    )
                    continue

                arg_spec = ArgumentSpec(
                    name=arg_name,
                    type=arg_config.get("type", "str"),
                    required=arg_config.get("required", False),
                    default=arg_config.get("default"),
                    choices=arg_config.get("choices"),
                    description=arg_config.get("description"),
                    elements=arg_config.get("elements"),
                    version_added=arg_config.get("version_added"),
                    no_log=arg_config.get("no_log"),
                    options=arg_config.get("options"),
                )
                entry_point.options[arg_name] = arg_spec

            entry_point.required_if = entry_config.get("required_if", [])
            entry_point.required_one_of = entry_config.get("required_one_of", [])
            entry_point.mutually_exclusive = entry_config.get("mutually_exclusive", [])
            entry_point.required_together = entry_config.get("required_together", [])

            self.add_entry_point(entry_point)

        self.log_info(
            f"Generated specs from config file: {config_file}", role_prefix=False
        )

    # --------------------------------------------------------------- validation

    @staticmethod
    def _parse_specs_document(data):
        if not isinstance(data, dict) or not isinstance(
            data.get("argument_specs"), dict
        ):
            raise ValueError("Expected an argument_specs mapping")
        return {
            name: EntryPointSpec.from_existing_dict(name, value)
            for name, value in data["argument_specs"].items()
        }

    def load_specs_for_validation(self, specs_file: str) -> None:
        """Strictly load a spec document supplied by path."""
        try:
            with open(specs_file, "r", encoding="utf-8") as stream:
                self.entry_points = self._parse_specs_document(load_role_yaml(stream))
        except (OSError, UnicodeError, yaml.YAMLError, ValueError) as error:
            raise ConfigError(
                f"Could not load specs from {specs_file}: {error}"
            ) from error

    def _validate_option(
        self, arg_name: str, arg_spec: ArgumentSpec, valid_types: set
    ) -> bool:
        """Validate a single option; returns True when valid."""
        ok = True

        if not isinstance(arg_spec.type, str) or arg_spec.type not in valid_types:
            self.log_error(f"Invalid type '{arg_spec.type}' for argument '{arg_name}'")
            ok = False

        if not isinstance(arg_spec.required, bool):
            self.log_error(f"Argument '{arg_name}' required must be a boolean")
            ok = False

        if arg_spec.required and arg_spec.default is not None:
            self.log_error(
                f"Argument '{arg_name}' cannot be both required and have a default"
            )
            ok = False

        if arg_spec.choices is not None and not isinstance(arg_spec.choices, list):
            self.log_error(f"Argument '{arg_name}' choices must be a list")
            ok = False

        if arg_spec.elements is not None:
            if arg_spec.type != "list":
                self.log_error(f"Argument '{arg_name}' elements require type list")
                ok = False
            if (
                not isinstance(arg_spec.elements, str)
                or arg_spec.elements not in valid_types
            ):
                self.log_error(
                    f"Invalid elements type '{arg_spec.elements}' for argument '{arg_name}'"
                )
                ok = False

        if arg_spec.type == "list" and not arg_spec.elements:
            self.log_verbose(
                f"No elements type specified for {arg_spec.type} argument '{arg_name}'"
            )

        if arg_spec.options is not None:
            if arg_spec.type != "dict" and not (
                arg_spec.type == "list" and arg_spec.elements == "dict"
            ):
                self.log_error(
                    f"Argument '{arg_name}' options require dict or list elements of type dict"
                )
                ok = False
            if not isinstance(arg_spec.options, dict):
                self.log_error(
                    f"Argument '{arg_name}' options must be a dictionary of nested specs"
                )
                ok = False
            else:
                for nested_name, nested_data in arg_spec.options.items():
                    if isinstance(nested_data, ArgumentSpec):
                        nested_spec = nested_data
                    elif isinstance(nested_data, dict):
                        nested_spec = ArgumentSpec.from_existing_dict(
                            nested_name, nested_data
                        )
                    else:
                        self.log_error(
                            f"Nested option '{arg_name}.{nested_name}' must be a mapping"
                        )
                        ok = False
                        continue
                    if not self._validate_option(
                        f"{arg_name}.{nested_name}", nested_spec, valid_types
                    ):
                        ok = False

        return ok

    def validate_specs(self) -> bool:
        """Validate the generated argument specs"""
        valid = True
        valid_types = {t.value for t in ArgumentType} | {
            "bits",
            "bytes",
            "json",
            "jsonarg",
        }

        for entry_name, entry_point in self.entry_points.items():
            self.log_info(f"Validating entry point: {entry_name}")

            if not entry_point.short_description:
                self.log_verbose(f"No short_description for {entry_name}")

            for arg_name, arg_spec in entry_point.options.items():
                if not self._validate_option(arg_name, arg_spec, valid_types):
                    valid = False

            all_args = set(entry_point.options.keys())

            for condition_type, conditions in [
                ("required_if", entry_point.required_if),
                ("required_one_of", entry_point.required_one_of),
                ("mutually_exclusive", entry_point.mutually_exclusive),
                ("required_together", entry_point.required_together),
            ]:
                if conditions is None:
                    continue
                if not isinstance(conditions, list):
                    self.log_error(
                        f"{condition_type} for '{entry_name}' must be a list"
                    )
                    valid = False
                    continue

                for condition in conditions:
                    if not isinstance(condition, (list, tuple)):
                        self.log_error(
                            f"{condition_type} entry for '{entry_name}' must be a list"
                        )
                        valid = False
                        continue

                    if condition_type == "required_if":
                        if len(condition) < 3:
                            self.log_error(
                                f"required_if for '{entry_name}' must be "
                                f"[param, value, required_params, ...]"
                            )
                            valid = False
                            continue

                        param = condition[0]
                        required_params = (
                            condition[2]
                            if isinstance(condition[2], list)
                            else [condition[2]]
                        )

                        if not isinstance(param, str) or param not in all_args:
                            self.log_error(
                                f"{condition_type} references unknown argument '{param}'"
                            )
                            valid = False

                        for req_param in required_params:
                            if (
                                not isinstance(req_param, str)
                                or req_param not in all_args
                            ):
                                self.log_error(
                                    f"{condition_type} references unknown argument '{req_param}'"
                                )
                                valid = False
                    else:
                        if len(condition) < 2:
                            self.log_error(
                                f"{condition_type} for '{entry_name}' needs at least 2 parameters"
                            )
                            valid = False
                            continue
                        for param in condition:
                            if not isinstance(param, str) or param not in all_args:
                                self.log_error(
                                    f"{condition_type} references unknown argument '{param}'"
                                )
                                valid = False

        return valid
