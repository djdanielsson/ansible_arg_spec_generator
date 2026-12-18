"""Follow task execution order and the scopes passed to included task files."""

import re
import shlex
from pathlib import Path

import yaml
from jinja2 import TemplateSyntaxError, nodes

from ._jinja_analysis import (
    VariableUsage,
    analyze_jinja,
    expression_guards,
    loop_inputs,
    template_expression,
)
from ._role_yaml import load_role_yaml, resolve_role_source

_INCLUDE_MODULES = {"include_tasks", "import_tasks", "include", "import_playbook"}
_ROLE_INCLUDE_MODULES = {"include_role", "import_role"}
_BLOCKS = {"block", "rescue", "always"}
_CONDITIONS = {"when", "until", "changed_when", "failed_when"}


def module_name(name):
    return name.rsplit(".", 1)[-1] if isinstance(name, str) else ""


def walk_tasks(tasks):
    """Walk actual task lists, including block/rescue/always sections."""
    if not isinstance(tasks, list):
        return
    for task in tasks:
        if not isinstance(task, dict):
            continue
        yield task
        for section in _BLOCKS:
            yield from walk_tasks(task.get(section))


def _module_options(value, args, free_form=None):
    options = dict(args) if isinstance(args, dict) else {}
    if isinstance(value, dict):
        options.update(value)
    elif isinstance(value, str):
        value = value.strip()
        if re.match(r"^[a-zA-Z_][a-zA-Z_0-9]*=", value):
            try:
                options.update(dict(word.split("=", 1) for word in shlex.split(value)))
            except ValueError:
                pass
        elif value and free_form is not None:
            options.setdefault(free_form, value)
    return options


def _literal_path(value):
    return (
        isinstance(value, str)
        and value
        and not any(marker in value for marker in ("{{", "{%", "{#"))
    )


def include_target(task):
    for key, value in task.items():
        if module_name(key) in _INCLUDE_MODULES:
            target = _module_options(value, task.get("args"), "file").get("file")
            if _literal_path(target):
                return target.strip()
    return None


def task_file_key(path, tasks_dir):
    relative = path.relative_to(tasks_dir)
    if relative.suffix in {".yml", ".yaml", ".json"}:
        relative = relative.with_suffix("")
    return relative.as_posix()


def _loop_keys(task):
    return [
        key
        for key in task
        if key == "loop" or (isinstance(key, str) and key.startswith("with_"))
    ]


def _loop_expression(task):
    if "loop" in task:
        return task.get("loop")
    for key in _loop_keys(task):
        return task.get(key)
    return None


def _static_nonempty_loop(task):
    keys = _loop_keys(task)
    return bool(keys) and all(
        isinstance(task[key], (list, tuple)) and bool(task[key]) for key in keys
    )


def _static_empty_loop(task):
    keys = _loop_keys(task)
    return any(
        isinstance(task[key], (list, tuple, dict, str)) and not len(task[key])
        for key in keys
    )


class TaskAnalyzer:
    def __init__(self, generator, role_dir=None, *, task_root=None, tasks_dir=None):
        self.generator = generator
        self.role_dir = role_dir.resolve() if role_dir is not None else None
        if tasks_dir is not None:
            self.tasks_dir = Path(tasks_dir).resolve()
        else:
            self.tasks_dir = (
                self.role_dir / "tasks" if self.role_dir is not None else task_root
            )
        self.templates_dir = (
            self.role_dir / "templates" if self.role_dir is not None else None
        )
        self.cache = {}
        self.template_usage = VariableUsage()

    def is_role_variable(self, name):
        return self.generator._is_valid_role_variable(
            name, self.role_dir.name if self.role_dir is not None else ""
        )

    def load(self, path):
        if path not in self.cache:
            try:
                with open(path, "r", encoding="utf-8") as stream:
                    content = stream.read()
                try:
                    tasks = load_role_yaml(content)
                except yaml.YAMLError:
                    tasks = None
                if isinstance(tasks, list) and not all(
                    isinstance(task, dict) for task in tasks
                ):
                    tasks = None
                if self.role_dir is None or isinstance(tasks, list):
                    self.generator._analyze_variable_usage_context(content, path)
                self.cache[path] = (content, tasks)
            except (OSError, UnicodeError) as error:
                self.generator.log_verbose(f"Could not read task file {path}: {error}")
                self.cache[path] = ("", None)
        return self.cache[path]

    def resolve_include(self, target, parent):
        """Resolve paths relative to the including file, then its task ancestors."""
        if not target:
            return None
        candidates = [parent / target]
        if self.tasks_dir is not None:
            for directory in parent.parents:
                if directory == self.tasks_dir or self.tasks_dir in directory.parents:
                    candidates.append(directory / target)
                if directory == self.tasks_dir:
                    break
            candidates.append(self.tasks_dir / target)
        for candidate in candidates:
            paths = [candidate]
            if not candidate.suffix:
                paths = [
                    candidate.with_suffix(".yml"),
                    candidate.with_suffix(".yaml"),
                    candidate.with_suffix(".json"),
                    candidate,
                ]
            for path in paths:
                resolved = resolve_role_source(path, self.tasks_dir or parent)
                if resolved is not None and resolved.is_file():
                    return resolved
        return None

    def value_usage(
        self,
        value,
        bound=(),
        optional=(),
        expression=False,
        assertion=False,
        template_loader=None,
        local_vars=None,
        resolving=frozenset(),
        field_sources=None,
    ):
        usage = VariableUsage()
        if isinstance(value, str):
            try:
                usage.update(
                    analyze_jinja(
                        value,
                        bound,
                        optional,
                        expression=expression,
                        require_defined=assertion,
                        template_loader=template_loader,
                        field_sources=field_sources,
                    )
                )
            except TemplateSyntaxError as error:
                self.generator.log_verbose(f"Could not parse Jinja expression: {error}")
                # One malformed interpolation must not hide independent valid
                # references elsewhere in the same YAML scalar.
                for fragment in re.findall(r"\{\{.*?\}\}", value, re.DOTALL):
                    try:
                        usage.update(
                            analyze_jinja(
                                fragment, bound, optional, field_sources=field_sources
                            )
                        )
                    except TemplateSyntaxError:
                        continue
            if local_vars:
                self._resolve_local_usage(
                    usage, bound, optional, local_vars, resolving, field_sources
                )
        elif isinstance(value, dict):
            for key, child in value.items():
                usage.update(
                    self.value_usage(
                        key,
                        bound,
                        optional,
                        local_vars=local_vars,
                        resolving=resolving,
                        field_sources=field_sources,
                    )
                )
                usage.update(
                    self.value_usage(
                        child,
                        bound,
                        optional,
                        expression,
                        assertion,
                        local_vars=local_vars,
                        resolving=resolving,
                        field_sources=field_sources,
                    )
                )
        elif isinstance(value, (list, tuple)):
            for child in value:
                usage.update(
                    self.value_usage(
                        child,
                        bound,
                        optional,
                        expression,
                        assertion,
                        local_vars=local_vars,
                        resolving=resolving,
                        field_sources=field_sources,
                    )
                )
        return usage

    def _resolve_local_usage(
        self, usage, bound, optional, local_vars, resolving, field_sources=None
    ):
        # Local definitions are lazy. Follow a definition only where it is used.
        references = usage.names.intersection(local_vars).difference(resolving)
        required = usage.required.intersection(references)
        usage.names.difference_update(references)
        usage.required.difference_update(references)
        usage.fields = {path for path in usage.fields if path[0] not in references}
        usage.required_fields = {
            path for path in usage.required_fields if path[0] not in references
        }
        usage.open_fields = {
            path for path in usage.open_fields if path[0] not in references
        }
        for name in references:
            dependencies = self.value_usage(
                local_vars[name],
                bound,
                optional,
                local_vars=local_vars,
                resolving=resolving | {name},
                field_sources=field_sources,
            )
            if name not in required:
                dependencies.required.clear()
                dependencies.required_fields.clear()
            usage.update(dependencies)

    def analyze_file(
        self,
        path,
        bound=(),
        known=None,
        optional=(),
        follow_includes=True,
        stack=(),
        local_vars=None,
        field_sources=None,
    ):
        if self.tasks_dir is not None:
            path = resolve_role_source(path, self.tasks_dir)
        else:
            try:
                path = path.resolve()
            except (OSError, RuntimeError) as error:
                self.generator.log_verbose(
                    f"Could not resolve task file {path}: {error}"
                )
                return VariableUsage()
        if path is None:
            return VariableUsage()
        if path in stack:
            return VariableUsage()
        known = set() if known is None else known
        content, tasks = self.load(path)
        if not isinstance(tasks, list):
            if self.role_dir is not None:
                return VariableUsage()
            # Recover complete Jinja expressions from malformed YAML, without
            # interpreting comments and literal words as task declarations.
            usage = VariableUsage()
            for expression in re.findall(r"\{\{.*?\}\}", content, re.DOTALL):
                usage.update(
                    self.value_usage(
                        expression, set(bound) | known, optional, local_vars=local_vars
                    )
                )
            return usage.filtered(self.is_role_variable)
        usage = self.analyze_tasks(
            tasks,
            path,
            set(bound),
            known,
            set(optional),
            follow_includes,
            stack + (path,),
            local_vars,
            field_sources,
        )
        return usage.filtered(self.is_role_variable)

    def analyze_template(
        self, path, bound=(), optional=(), stack=(), local_vars=None, field_sources=None
    ):
        root = self.templates_dir or path.parent.resolve()
        path = resolve_role_source(path, root)
        if path is None or not path.is_file() or path in stack:
            return VariableUsage()

        def load_template(
            name, child_bound, child_optional, with_context, child_sources
        ):
            roots = (
                [self.templates_dir, path.parent]
                if self.templates_dir
                else [path.parent]
            )
            for directory in roots:
                child = resolve_role_source(directory / name, root)
                if child is not None and child.is_file():
                    return self.analyze_template(
                        child,
                        child_bound,
                        child_optional,
                        stack + (path,),
                        local_vars if with_context else None,
                        child_sources,
                    )
            return None

        try:
            with open(path, "r", encoding="utf-8") as stream:
                content = stream.read()
            usage = self.value_usage(
                content,
                bound,
                optional,
                template_loader=load_template,
                local_vars=local_vars,
                field_sources=field_sources,
            )
            self.template_usage.update(usage.filtered(self.is_role_variable))
            return usage
        except (OSError, UnicodeError) as error:
            self.generator.log_verbose(f"Could not read template {path}: {error}")
            return VariableUsage()

    def _included_var_names(self, value, task, task_path):
        """Find bindings created by a statically located include_vars task."""
        options = _module_options(value, task.get("args"), "file")
        name = options.get("name")
        if name:
            return {name} if isinstance(name, str) and name.isidentifier() else set()

        directory = "dir" in options
        source = options.get("dir") if directory else options.get("file")
        if not _literal_path(source):
            return set()
        parent = task_path.parent
        role_root = self.role_dir or parent
        roots = [parent / "vars", parent]
        if self.role_dir is not None:
            roots = [self.role_dir / "vars", self.role_dir, *roots]
        for root in roots:
            candidate = resolve_role_source(root / source, role_root)
            if candidate is None:
                continue
            if directory and candidate.is_dir():
                files = self._directory_var_files(candidate, options)
                break
            if not directory and candidate.is_file():
                files = (candidate,)
                break
        else:
            return set()

        names = set()
        for path in files:
            resolved = resolve_role_source(path, role_root)
            if resolved is None or not resolved.is_file():
                continue
            try:
                with resolved.open(encoding="utf-8") as stream:
                    variables = load_role_yaml(stream)
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
            if isinstance(variables, dict):
                names.update(variables)
        return names

    def _directory_var_files(self, candidate, options):
        """Match include_vars directory options when collecting file names."""
        matcher = None
        files_matching = options.get("files_matching")
        if isinstance(files_matching, str) and files_matching:
            try:
                matcher = re.compile(files_matching)
            except re.error:
                return []
        ignore_patterns = []
        ignore_files = options.get("ignore_files")
        if isinstance(ignore_files, str):
            ignore_files = ignore_files.split()
        if isinstance(ignore_files, list):
            for pattern in ignore_files:
                if isinstance(pattern, str):
                    try:
                        ignore_patterns.append(re.compile(f"{pattern}$"))
                    except re.error:
                        continue
        extensions = options.get("extensions", ["yaml", "yml", "json"])
        if not isinstance(extensions, list) or not all(
            isinstance(ext, str) for ext in extensions
        ):
            return []
        depth = options.get("depth", 0)
        if not isinstance(depth, int):
            try:
                depth = int(depth)
            except (TypeError, ValueError):
                depth = 0
        files = []
        for path in sorted(candidate.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(candidate)
            if any(part.startswith(".") for part in relative.parts):
                continue
            if depth and len(relative.parts) > depth:
                continue
            suffix = path.suffix[1:] if path.suffix.startswith(".") else ""
            if suffix not in extensions:
                continue
            if matcher is not None and not matcher.search(path.name):
                continue
            if any(pattern.search(path.name) for pattern in ignore_patterns):
                continue
            files.append(path)
        return files

    def analyze_tasks(
        self,
        tasks,
        path,
        bound,
        known,
        optional,
        follow_includes,
        stack,
        inherited_vars=None,
        inherited_sources=None,
    ):
        usage = VariableUsage()
        if not isinstance(tasks, list):
            return usage
        for task in tasks:
            if not isinstance(task, dict):
                continue
            declared = task.get("vars")
            local_vars = inherited_vars or {}
            if isinstance(declared, dict):
                local_vars = local_vars | declared
            scope = (bound | known) - local_vars.keys()
            field_sources = {
                name: source
                for name, source in (inherited_sources or {}).items()
                if name not in local_vars
            }

            def read(value, visible, guards, **kwargs):
                return self.value_usage(
                    value,
                    visible,
                    guards,
                    local_vars=local_vars,
                    field_sources=field_sources,
                    **kwargs,
                )

            loop = "loop" in task or any(
                isinstance(key, str) and key.startswith("with_") for key in task
            )
            loop_usage = VariableUsage()
            for key, value in task.items():
                if key == "loop" or (isinstance(key, str) and key.startswith("with_")):
                    loop_usage.update(read(value, scope, optional))
            registered = task.get("register")
            if _static_empty_loop(task):
                if isinstance(registered, str):
                    known.add(registered)
                continue
            control = task.get("loop_control", {})
            control = control if isinstance(control, dict) else {}
            loop_names = tuple(
                name
                for name in (
                    loop_inputs(template_expression(_loop_expression(task))) or ()
                )
                if name in loop_usage.names and name not in local_vars
            )
            item_source = None
            if loop:
                loop_var = control.get("loop_var", "item")
                index_var = control.get("index_var")
                scope = scope | {
                    name for name in (loop_var, index_var) if isinstance(name, str)
                }
                for name in (loop_var, index_var):
                    if isinstance(name, str):
                        field_sources.pop(name, None)
                if isinstance(loop_var, str) and loop_names:
                    item_source = (loop_names[0], None)
                    field_sources[loop_var] = item_source

            guarded = set(optional)
            conditions = task.get("when", [])
            conditions = conditions if isinstance(conditions, list) else [conditions]
            conditional_execution = False
            skip_body = False
            condition_members = set()
            for condition in conditions:
                if condition is False:
                    skip_body = True
                    break
                condition_usage = read(condition, scope, guarded, expression=True)
                if conditional_execution:
                    condition_usage.required.clear()
                    condition_usage.required_fields.clear()
                if item_source is not None and len(loop_names) > 1:
                    condition_usage.mirror_item_fields(item_source, loop_names[1:])
                condition_members.update(condition_usage.member_access)
                usage.update(condition_usage)
                guarded.update(expression_guards(condition))
                conditional_execution |= condition is not True
            if skip_body:
                if isinstance(registered, str):
                    known.add(registered)
                continue
            # Undefined loop inputs can be skipped by a when guard. Keep
            # unrelated loop dependencies, which still need values.
            loop_usage.required.difference_update(guarded)
            usage.update(loop_usage)
            body = VariableUsage()
            assigned_names = set()
            for key, value in task.items():
                if module_name(key) == "set_fact":
                    if isinstance(value, dict):
                        set_fact_options = value
                    elif isinstance(value, str):
                        set_fact_options = _module_options(value, task.get("args"))
                    else:
                        set_fact_options = {}
                    assigned_names.update(
                        name for name in set_fact_options if name != "cacheable"
                    )
                elif module_name(key) == "include_vars":
                    assigned_names.update(self._included_var_names(value, task, path))
            post_scope = (
                scope
                | assigned_names
                | ({registered} if isinstance(registered, str) else set())
            )
            for key in ("until", "changed_when", "failed_when"):
                body.update(read(task.get(key), post_scope, guarded, expression=True))
            for key, value in control.items():
                if key == "label":
                    label_usage = read(value, scope, guarded)
                    loop_roots = set(loop_names)
                    if loop_roots:
                        body.fields.update(
                            path for path in label_usage.fields if path[0] in loop_roots
                        )
                        body.open_fields.update(
                            path
                            for path in label_usage.open_fields
                            if path[0] in loop_roots
                        )
                    continue
                if key not in {"loop_var", "index_var"}:
                    body.update(
                        read(value, scope, guarded, expression=(key == "break_when"))
                    )

            for key, value in task.items():
                if key in _BLOCKS | _CONDITIONS | {
                    "name",
                    "vars",
                    "loop",
                    "loop_control",
                    "register",
                }:
                    continue
                if isinstance(key, str) and key.startswith("with_"):
                    continue
                short_name = module_name(key)
                if short_name == "assert" and isinstance(value, dict):
                    for param, argument in value.items():
                        body.update(
                            read(
                                argument,
                                scope,
                                guarded,
                                expression=(param == "that"),
                                assertion=(param == "that"),
                            )
                        )
                elif short_name == "debug":
                    if isinstance(value, dict):
                        debug_options = value
                    elif isinstance(value, str):
                        debug_options = _module_options(value, task.get("args"))
                    else:
                        debug_options = {}
                    if debug_options:
                        for param, argument in debug_options.items():
                            body.update(
                                read(
                                    argument,
                                    scope,
                                    guarded,
                                    expression=(param == "var"),
                                )
                            )
                    else:
                        body.update(read(value, scope, guarded))
                else:
                    body.update(read(value, scope, guarded))
                if short_name == "template" and self.templates_dir is not None:
                    source = _module_options(value, task.get("args")).get("src")
                    if _literal_path(source):
                        body.update(
                            self.analyze_template(
                                self.templates_dir / source,
                                scope,
                                guarded,
                                local_vars=local_vars,
                                field_sources=field_sources,
                            )
                        )

            # Included tasks see loop/task-local variables and previously created
            # host variables. Host variables assigned by the include persist.
            target = include_target(task)
            included = (
                self.resolve_include(target, path.parent) if follow_includes else None
            )
            if included is not None:
                include_known = known.copy()
                body.update(
                    self.analyze_file(
                        included,
                        scope,
                        include_known,
                        guarded,
                        follow_includes,
                        stack,
                        local_vars,
                        field_sources,
                    )
                )
                known.update(include_known)
            elif local_vars and any(
                module_name(key) in _INCLUDE_MODULES | _ROLE_INCLUDE_MODULES
                for key in task
            ):
                # An unresolved include may use any local binding passed to it.
                possible = VariableUsage(names=set(local_vars) - scope)
                self._resolve_local_usage(
                    possible, scope, guarded, local_vars, frozenset(), field_sources
                )
                body.update(possible)

            if isinstance(task.get("block"), list):
                block_known = known.copy()
                body.update(
                    self.analyze_tasks(
                        task["block"],
                        path,
                        scope,
                        block_known,
                        guarded,
                        follow_includes,
                        stack,
                        local_vars,
                        field_sources,
                    )
                )
                if isinstance(task.get("rescue"), list):
                    rescue_known = known.copy()
                    rescue_usage = self.analyze_tasks(
                        task["rescue"],
                        path,
                        scope,
                        rescue_known,
                        guarded,
                        follow_includes,
                        stack,
                        local_vars,
                        field_sources,
                    )
                    rescue_usage.required.clear()
                    rescue_usage.required_fields.clear()
                    body.update(rescue_usage)
                    block_known.update(rescue_known)
                body.update(
                    self.analyze_tasks(
                        task.get("always"),
                        path,
                        scope,
                        block_known,
                        guarded,
                        follow_includes,
                        stack,
                        local_vars,
                        field_sources,
                    )
                )
                known.update(block_known)
            # Ansible registers a result even for a task skipped by when.
            if isinstance(registered, str):
                known.add(registered)
            known.update(assigned_names)
            if conditional_execution or (loop and not _static_nonempty_loop(task)):
                body.required.clear()
                body.required_fields = {
                    path
                    for path in body.required_fields
                    if not conditional_execution
                    and item_source is not None
                    and path[: len(item_source)] == item_source
                }
            if item_source is not None:
                if len(loop_names) > 1:
                    body.mirror_item_fields(item_source, loop_names[1:])
                for name in loop_names:
                    usage.types[name].add("list")
                if loop_var in (body.member_access | condition_members):
                    usage.list_of_dicts.update(loop_names)
            for key, kind in (("no_log", "bool"), ("retries", "int"), ("delay", "int")):
                expression = template_expression(task.get(key))
                if isinstance(expression, nodes.Name) and expression.name in body.names:
                    body.types[expression.name].add(kind)
            usage.update(body)
        return usage
