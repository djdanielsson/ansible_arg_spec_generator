"""Find external Jinja names without evaluating templates or loading plugins."""

from dataclasses import dataclass, field
from collections import defaultdict
from typing import Set

from jinja2 import Environment, TemplateSyntaxError, nodes
from jinja2.visitor import NodeVisitor

from ._role_yaml import contains_template

_ENVIRONMENT = Environment(extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"])
_GLOBALS = set(_ENVIRONMENT.globals) | {"lookup", "query", "q", "undef", "now"}
_LITERAL_TYPES = {
    bool: "bool",
    int: "int",
    float: "float",
    str: "str",
    list: "list",
    dict: "dict",
}
_DEFAULT_FILTERS = {"default", "d"}
FieldPath = tuple[str | None, ...]  # None represents an element of a list.


@dataclass
class VariableUsage:
    """Track references separately from references that need a supplied value."""

    names: Set[str] = field(default_factory=set)
    required: Set[str] = field(default_factory=set)
    member_access: Set[str] = field(default_factory=set)
    list_of_dicts: Set[str] = field(default_factory=set)
    types: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    fields: set[FieldPath] = field(default_factory=set)
    required_fields: set[FieldPath] = field(default_factory=set)
    open_fields: set[FieldPath] = field(default_factory=set)

    def update(self, other: "VariableUsage") -> None:
        self.names.update(other.names)
        self.required.update(other.required)
        self.member_access.update(other.member_access)
        self.list_of_dicts.update(other.list_of_dicts)
        self.fields.update(other.fields)
        self.required_fields.update(other.required_fields)
        self.open_fields.update(other.open_fields)
        for name, hints in other.types.items():
            self.types[name].update(hints)

    def mirror_item_fields(self, source: FieldPath, alternatives: tuple[str, ...]):
        """Copy the current loop's field evidence to its other input lists."""
        size = len(source)
        for fields in (self.fields, self.required_fields, self.open_fields):
            suffixes = {path[size:] for path in fields if path[:size] == source}
            fields.update(
                (name, None, *suffix) for name in alternatives for suffix in suffixes
            )

    def filtered(self, predicate) -> "VariableUsage":
        return VariableUsage(
            {name for name in self.names if predicate(name)},
            {name for name in self.required if predicate(name)},
            self.member_access.copy(),
            {name for name in self.list_of_dicts if predicate(name)},
            defaultdict(
                set,
                {
                    name: hints.copy()
                    for name, hints in self.types.items()
                    if predicate(name)
                },
            ),
            {path for path in self.fields if predicate(path[0])},
            {path for path in self.required_fields if predicate(path[0])},
            {path for path in self.open_fields if predicate(path[0])},
        )


def root_name(node):
    """Return the variable at the root of a member/index expression."""
    while isinstance(node, (nodes.Getattr, nodes.Getitem)):
        node = node.node
    return node.name if isinstance(node, nodes.Name) else None


def _nonempty_literal_iterable(node):
    if isinstance(node, (nodes.List, nodes.Tuple, nodes.Dict)):
        return bool(node.items)
    if isinstance(node, nodes.Const):
        return isinstance(node.value, str) and bool(node.value)
    return False


def defined_guards(node, truth=True) -> Set[str]:
    """Names known to be defined when an expression has the given truth value."""
    if isinstance(node, nodes.Not):
        return defined_guards(node.node, not truth)
    if isinstance(node, nodes.Test):
        name = node.name.rsplit(".", 1)[-1]
        if (name == "defined" and truth) or (name == "undefined" and not truth):
            root = root_name(node.node)
            return {root} if root else set()
    if isinstance(node, (nodes.And, nodes.Or)):
        left = defined_guards(node.left, truth)
        right = defined_guards(node.right, truth)
        if (isinstance(node, nodes.And) and truth) or (
            isinstance(node, nodes.Or) and not truth
        ):
            return left | right
        return left & right
    return set()


class _UsageVisitor(NodeVisitor):
    def __init__(
        self,
        bound=(),
        optional=(),
        require_defined=False,
        template_loader=None,
        field_sources=None,
    ):
        self.bound = set(bound) | _GLOBALS
        self.optional = set(optional)
        self.require_defined = require_defined
        self.template_loader = template_loader
        self.usage = VariableUsage()
        self.field_sources = dict(field_sources or {})

    def _visit_scoped(
        self, body, bound=(), optional=(), conditional=False, field_sources=None
    ):
        previous_bound, previous_optional = self.bound, self.optional
        previous_required = self.usage.required
        previous_fields = self.usage.required_fields
        previous_sources = self.field_sources
        self.bound = self.bound | set(bound)
        self.optional = self.optional | set(optional)
        self.field_sources = {
            name: path for name, path in previous_sources.items() if name not in bound
        } | (field_sources or {})
        if conditional:
            self.usage.required = set()
            self.usage.required_fields = set()
        try:
            for child in body:
                self.visit(child)
            if conditional:
                return self.usage.required, self.usage.required_fields
        finally:
            self.bound, self.optional = previous_bound, previous_optional
            self.usage.required = previous_required
            self.usage.required_fields = previous_fields
            self.field_sources = previous_sources

    def _bind(self, target):
        if isinstance(target, nodes.Name):
            self.bound.add(target.name)
            self.field_sources.pop(target.name, None)
        elif isinstance(target, (nodes.Tuple, nodes.List)):
            for item in target.items:
                self._bind(item)

    def visit_Name(self, node, *args, **kwargs):
        if node.ctx == "load" and node.name not in self.bound:
            self.usage.names.add(node.name)
            if node.name not in self.optional:
                self.usage.required.add(node.name)

    def visit_Getattr(self, node, *args, **kwargs):
        if isinstance(node.node, nodes.Name):
            self.usage.member_access.add(node.node.name)
        self._record_field(node)
        self.generic_visit(node, *args, **kwargs)

    def visit_Getitem(self, node, *args, **kwargs):
        if (
            isinstance(node.node, nodes.Name)
            and isinstance(node.arg, nodes.Const)
            and isinstance(node.arg.value, str)
        ):
            self.usage.member_access.add(node.node.name)
        self._record_field(node)
        self.generic_visit(node, *args, **kwargs)

    def _field_path(self, node):
        if isinstance(node, nodes.Name):
            if node.name in self.field_sources:
                return self.field_sources[node.name]
            return (node.name,) if node.name not in self.bound else None
        if isinstance(node, nodes.Getattr):
            key = node.attr
        elif isinstance(node, nodes.Getitem) and isinstance(node.arg, nodes.Const):
            key = node.arg.value
        else:
            return None
        if not isinstance(key, str) or not key or contains_template(key):
            return None
        path = self._field_path(node.node)
        return (*path, key) if path is not None else None

    def _record_field(self, node):
        path = self._field_path(node)
        if path is not None:
            self.usage.fields.add(path)
            if root_name(node) not in self.optional:
                self.usage.required_fields.add(path)

    def _ancestor_fallback(self, primary, fallback):
        primary_path = self._field_path(primary)
        fallback_path = self._field_path(fallback)
        if (
            primary_path is not None
            and fallback_path is not None
            and len(fallback_path) < len(primary_path)
            and primary_path[: len(fallback_path)] == fallback_path
        ):
            return fallback_path
        return None

    def visit_Call(self, node, *args, **kwargs):
        # A call such as item.upper() does not make item a mapping.
        target = node.node
        if isinstance(target, nodes.Getattr):
            self.visit(target.node)
            for child in node.iter_child_nodes(exclude=("node",)):
                self.visit(child)
        else:
            self.generic_visit(node, *args, **kwargs)

    def visit_Filter(self, node, *args, **kwargs):
        filter_name = node.name.rsplit(".", 1)[-1]
        is_default = filter_name in _DEFAULT_FILTERS
        root = root_name(node.node) if is_default else None
        if is_default and node.args:
            fallback = node.args[0]
            while isinstance(fallback, nodes.Filter) and fallback.name.rsplit(".", 1)[
                -1
            ] in (_DEFAULT_FILTERS | {"mandatory"}):
                fallback = fallback.node
            # A member lookup can fall back to the whole value, for example
            # item.organization.name | default(item.organization).
            alternate = self._ancestor_fallback(node.node, fallback)
            if alternate is not None:
                self.usage.open_fields.add(alternate)
        if (
            filter_name == "mandatory"
            and isinstance(node.node, nodes.Filter)
            and node.node.name.rsplit(".", 1)[-1] in _DEFAULT_FILTERS
            and node.node.args
        ):
            fallback = node.node.args[0]
            alternate = self._ancestor_fallback(node.node.node, fallback)
            if alternate is not None and root_name(fallback) not in self.optional:
                self.usage.required_fields.add(alternate)
        if is_default and isinstance(node.node, nodes.Name) and node.args:
            hint = expression_type(node.args[0])
            if hint is not None:
                self.usage.types[node.node.name].add(hint)
        if node.node is not None:
            self._visit_scoped([node.node], optional={root} if root else ())
        for index, child in enumerate(node.args):
            # A plain undefined fallback is valid when the primary value exists
            # or when a later default handles the result of this filter.
            fallback = root_name(child) if is_default and index == 0 else None
            self._visit_scoped([child], optional={fallback} if fallback else ())
        for child in node.kwargs:
            self.visit(child)
        for child in (node.dyn_args, node.dyn_kwargs):
            if child is not None:
                self.visit(child)

    def visit_Test(self, node, *args, **kwargs):
        protected = set()
        if node.name.rsplit(".", 1)[-1] in {
            "defined",
            "undefined",
        }:
            root = root_name(node.node)
            if root:
                protected.add(root)
        if node.node is not None:
            self._visit_scoped([node.node], optional=protected)
        for child in list(node.args) + list(node.kwargs):
            self.visit(child)

    def visit_Output(self, node, *args, **kwargs):
        self.generic_visit(node, *args, **kwargs)
        if self.require_defined:
            for expression in node.nodes:
                self.usage.required.update(
                    defined_guards(expression) - self.bound - self.optional
                )

    def visit_And(self, node, *args, **kwargs):
        self.visit(node.left)
        self._visit_scoped(
            [node.right],
            optional=defined_guards(node.left),
            conditional=not (isinstance(node.left, nodes.Const) and node.left.value),
        )

    def visit_Or(self, node, *args, **kwargs):
        self.visit(node.left)
        self._visit_scoped(
            [node.right],
            optional=defined_guards(node.left, False),
            conditional=not (
                isinstance(node.left, nodes.Const) and not node.left.value
            ),
        )

    def visit_CondExpr(self, node, *args, **kwargs):
        self.visit(node.test)
        if isinstance(node.test, nodes.Const):
            branch = node.expr1 if node.test.value else node.expr2
            if branch is not None:
                self.visit(branch)
            return
        for primary, fallback in ((node.expr1, node.expr2), (node.expr2, node.expr1)):
            alternate = self._ancestor_fallback(primary, fallback)
            if alternate is not None:
                self.usage.open_fields.add(alternate)
        left, left_fields = self._visit_scoped(
            [node.expr1], optional=defined_guards(node.test), conditional=True
        )
        if node.expr2 is not None:
            right, right_fields = self._visit_scoped(
                [node.expr2],
                optional=defined_guards(node.test, False),
                conditional=True,
            )
            self.usage.required.update(left & right)
            self.usage.required_fields.update(left_fields & right_fields)

    def visit_Assign(self, node, *args, **kwargs):
        path = self._field_path(node.node)
        self.visit(node.node)
        self._bind(node.target)
        if path is not None and isinstance(node.target, nodes.Name):
            self.field_sources[node.target.name] = path

    def visit_AssignBlock(self, node, *args, **kwargs):
        self._visit_scoped(node.body)
        if node.filter is not None:
            self.visit(node.filter)
        self._bind(node.target)

    def visit_For(self, node, *args, **kwargs):
        self.visit(node.iter)
        targets = {name.name for name in node.target.find_all(nodes.Name)}
        if isinstance(node.target, nodes.Name):
            targets.add(node.target.name)
        iterator = node.iter
        if (
            isinstance(iterator, nodes.Filter)
            and iterator.name.rsplit(".", 1)[-1] in _DEFAULT_FILTERS
            and iterator.args
            and isinstance(iterator.args[0], nodes.List)
            and not iterator.args[0].items
        ):
            iterator = iterator.node
        path = self._field_path(iterator)
        sources = {}
        if isinstance(node.target, nodes.Name) and path is not None:
            sources[node.target.name] = (*path, None)
        body = ([node.test] if node.test is not None else []) + node.body
        body_required, required_fields = self._visit_scoped(
            body, bound=targets | {"loop"}, conditional=True, field_sources=sources
        )
        early_exit = next(node.find_all((nodes.Break, nodes.Continue)), None)
        if node.test is None and early_exit is None:
            if _nonempty_literal_iterable(node.iter):
                self.usage.required.update(body_required)
                self.usage.required_fields.update(required_fields)
            elif sources:
                prefix = sources[node.target.name]
                self.usage.required_fields.update(
                    field for field in required_fields if field[: len(prefix)] == prefix
                )
        self._visit_scoped(node.else_, conditional=True)

    def visit_If(self, node, *args, **kwargs):
        previous_bound, previous_optional = self.bound.copy(), self.optional
        previous_sources = self.field_sources.copy()
        branch_bindings = []
        branch_requirements = []
        branch_fields = []
        branch_sources = []
        branches = []
        fallthrough = set()
        for conditional in [node] + list(node.elif_):
            test = conditional.test
            if isinstance(test, nodes.Const):
                if test.value:
                    branches.append((conditional.body, fallthrough))
                    break
                continue
            self.bound = previous_bound.copy()
            self.optional = previous_optional | fallthrough
            self._visit_scoped([test], conditional=conditional is not node)
            branches.append((conditional.body, fallthrough | defined_guards(test)))
            fallthrough = fallthrough | defined_guards(test, False)
        else:
            branches.append((node.else_, fallthrough))
        for body, guards in branches:
            self.bound = previous_bound.copy()
            self.optional = previous_optional | guards
            self.field_sources = previous_sources.copy()
            required = self.usage.required
            required_fields = self.usage.required_fields
            self.usage.required = set()
            self.usage.required_fields = set()
            for child in body:
                self.visit(child)
            branch_requirements.append(self.usage.required)
            branch_fields.append(self.usage.required_fields)
            branch_sources.append(self.field_sources)
            self.usage.required = required
            self.usage.required_fields = required_fields
            branch_bindings.append(self.bound)
        # A value assigned in every branch is local after the conditional. A
        # missing branch can still fall back to an incoming context variable.
        self.bound = set.intersection(*branch_bindings)
        self.optional = previous_optional
        self.usage.required.update(set.intersection(*branch_requirements))
        self.usage.required_fields.update(set.intersection(*branch_fields))
        self.field_sources = {
            name: path
            for name, path in previous_sources.items()
            if all(source.get(name) == path for source in branch_sources)
        }

    def visit_Macro(self, node, *args, **kwargs):
        self.bound.add(node.name)
        self.field_sources.pop(node.name, None)
        required, _ = self._visit_scoped(
            list(node.defaults) + node.body,
            bound={arg.name for arg in node.args} | {"varargs", "kwargs", "caller"},
            conditional=True,
        )
        # A macro definition does not guarantee its field reads will execute.
        self.usage.required.update(required)

    def visit_CallBlock(self, node, *args, **kwargs):
        self.visit(node.call)
        self._visit_scoped(
            list(node.defaults) + node.body, bound={arg.name for arg in node.args}
        )

    def visit_With(self, node, *args, **kwargs):
        for value in node.values:
            self.visit(value)
        previous_bound = self.bound
        previous_sources = self.field_sources
        self.bound = self.bound.copy()
        self.field_sources = self.field_sources.copy()
        try:
            for target in node.targets:
                self._bind(target)
            self._visit_scoped(node.body)
        finally:
            self.bound = previous_bound
            self.field_sources = previous_sources

    def visit_Block(self, node, *args, **kwargs):
        self._visit_scoped(node.body, bound={"self", "super"})

    def _include_template(self, node):
        self.visit(node.template)
        if self.template_loader is None:
            return
        templates = (
            node.template.items
            if isinstance(node.template, (nodes.List, nodes.Tuple))
            else [node.template]
        )
        for template in templates:
            if isinstance(template, nodes.Const) and isinstance(template.value, str):
                with_context = getattr(node, "with_context", True)
                usage = self.template_loader(
                    template.value,
                    self.bound if with_context else _GLOBALS,
                    self.optional if with_context else set(),
                    with_context,
                    self.field_sources if with_context else {},
                )
                if usage is not None:
                    self.usage.update(usage)
                    break

    def visit_Include(self, node, *args, **kwargs):
        self._include_template(node)

    def visit_Extends(self, node, *args, **kwargs):
        self._include_template(node)

    def visit_Import(self, node, *args, **kwargs):
        self._include_template(node)
        self.bound.add(node.target)

    def visit_FromImport(self, node, *args, **kwargs):
        self._include_template(node)
        for name in node.names:
            self.bound.add(name[1] if isinstance(name, tuple) else name)


def parse_jinja(content, expression=False):
    """Parse only: custom Ansible filters/tests need not be installed."""
    if expression and not any(marker in content for marker in ("{{", "{%", "{#")):
        content = "{{ " + content + " }}"
    return _ENVIRONMENT.parse(content)


def template_expression(value):
    """Return the AST for a scalar that consists of one Jinja expression."""
    if not isinstance(value, str) or not value.lstrip().startswith("{{"):
        return None
    try:
        tree = parse_jinja(value.strip())
    except TemplateSyntaxError:
        return None
    if len(tree.body) == 1 and isinstance(tree.body[0], nodes.Output):
        parts = tree.body[0].nodes
        if len(parts) == 1 and not isinstance(parts[0], nodes.TemplateData):
            return parts[0]
    return None


def loop_inputs(node):
    """Recognize direct loop lists and simple alternatives to those lists."""
    if isinstance(node, nodes.Name):
        return (node.name,)
    if isinstance(node, nodes.List) and not node.items:
        return ()
    if isinstance(node, nodes.CondExpr):
        alternatives = (node.expr1, node.expr2)
    elif (
        isinstance(node, nodes.Filter)
        and node.name.rsplit(".", 1)[-1] in _DEFAULT_FILTERS
        and node.args
    ):
        alternatives = (node.node, node.args[0])
    else:
        return None
    left, right = map(loop_inputs, alternatives)
    if left is None or right is None:
        return None
    return tuple(dict.fromkeys((*left, *right)))


def expression_type(node):
    """Infer a result type from literals and recognized filters without evaluating Jinja."""
    if isinstance(node, nodes.Const):
        return _LITERAL_TYPES.get(type(node.value))
    if isinstance(node, nodes.List):
        return "list"
    if isinstance(node, nodes.Dict):
        return "dict"
    if isinstance(node, nodes.Filter):
        name = node.name.rsplit(".", 1)[-1]
        if name in _DEFAULT_FILTERS and node.args:
            primary = expression_type(node.node)
            fallback = expression_type(node.args[0])
            return (
                primary
                if fallback is None
                else fallback if primary in (None, fallback) else None
            )
        return {
            "bool": "bool",
            "int": "int",
            "float": "float",
            "list": "list",
            "string": "str",
        }.get(name)
    if isinstance(node, nodes.CondExpr) and node.expr2 is not None:
        left = expression_type(node.expr1)
        return left if left == expression_type(node.expr2) else None
    return None


def may_return_undefined(node, is_unavailable):
    """Check whether a simple alias or fallback can resolve to an undefined value."""
    name = root_name(node)
    if name is not None:
        return is_unavailable(name)
    if (
        isinstance(node, nodes.Filter)
        and node.name.rsplit(".", 1)[-1] in _DEFAULT_FILTERS
    ):
        if not node.args:
            return False
        # With the boolean flag, an otherwise available but false value can use
        # the fallback too.
        tries_fallback = may_return_undefined(node.node, is_unavailable) or (
            len(node.args) > 1
            and not (isinstance(node.args[1], nodes.Const) and not node.args[1].value)
        )
        return tries_fallback and may_return_undefined(node.args[0], is_unavailable)
    if isinstance(node, nodes.CondExpr):
        positive = defined_guards(node.test)
        negative = defined_guards(node.test, False)
        return may_return_undefined(
            node.expr1, lambda name: name not in positive and is_unavailable(name)
        ) or (
            node.expr2 is None
            or may_return_undefined(
                node.expr2, lambda name: name not in negative and is_unavailable(name)
            )
        )
    return False


def analyze_jinja(
    content,
    bound=(),
    optional=(),
    expression=False,
    require_defined=False,
    template_loader=None,
    field_sources=None,
):
    tree = parse_jinja(content, expression)
    visitor = _UsageVisitor(
        bound, optional, require_defined, template_loader, field_sources
    )
    visitor.visit(tree)
    return visitor.usage


def expression_guards(value) -> Set[str]:
    """Collect positive defined guards from a task's when conditions."""
    result: Set[str] = set()
    values = value if isinstance(value, list) else [value]
    for expression in values:
        if not isinstance(expression, str):
            continue
        try:
            tree = parse_jinja(expression, expression=True)
        except TemplateSyntaxError:
            continue
        for output in tree.body:
            if isinstance(output, nodes.Output):
                for node in output.nodes:
                    result.update(defined_guards(node))
    return result
