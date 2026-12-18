"""Regression tests for the whole-repository thermo-nuclear review findings."""

import textwrap
from pathlib import Path

import yaml

from generate_argument_specs import ArgumentSpecsGenerator
from generate_argument_specs._jinja_analysis import analyze_jinja


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")


def options_for(tmp_path: Path, files: dict[str, str], **kwargs):
    role = tmp_path / "role"
    write_files(role, files)
    generator = ArgumentSpecsGenerator(collection_mode=False, **kwargs)
    generator.process_single_role(str(role))
    return generator, generator.entry_points["main"].options


def test_conditional_set_fact_is_not_a_required_role_argument(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - set_fact:
                    my_fact: hello
                  when: some_flag | default(true)
                - debug:
                    msg: "{{ my_fact }}"
            """},
    )
    assert "my_fact" not in options
    assert "some_flag" in options
    assert not options["some_flag"].required


def test_conditional_include_facts_and_include_vars_stay_internal(tmp_path):
    _, include_options = options_for(
        tmp_path / "include",
        {
            "tasks/main.yml": """
                - include_tasks: setup.yml
                  when: setup_flag | default(true)
                - debug:
                    msg: "{{ computed_value }}"
            """,
            "tasks/setup.yml": """
                - set_fact:
                    computed_value: hello
            """,
        },
    )
    assert "computed_value" not in include_options

    _, vars_options = options_for(
        tmp_path / "vars",
        {
            "tasks/main.yml": """
                - include_vars: data.yml
                  when: load_flag | default(true)
                - debug:
                    msg: "{{ loaded_value }}"
            """,
            "vars/data.yml": "loaded_value: hello\n",
        },
    )
    assert "loaded_value" not in vars_options


def test_block_fact_survives_rescue_and_is_not_required(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - block:
                    - set_fact:
                        computed_value: hello
                  rescue:
                    - debug:
                        msg: "{{ recovery_input | default('fallback') }}"
                - debug:
                    msg: "{{ computed_value }}"
            """},
    )
    assert "computed_value" not in options
    assert "recovery_input" in options
    assert not options["recovery_input"].required


def test_handler_variables_and_handler_templates_are_declared(tmp_path):
    _, options = options_for(
        tmp_path,
        {
            "tasks/main.yml": """
                - debug:
                    msg: hi
                  changed_when: true
                  notify: myhandler
            """,
            "handlers/main.yml": """
                - name: myhandler
                  debug:
                    msg: "{{ handler_input }}"
                - name: templated handler
                  template:
                    src: handler.j2
                    dest: /tmp/review-handler-output
            """,
            "templates/handler.j2": "{{ handler_template_input }}\n",
        },
    )
    assert "handler_input" in options
    assert "handler_template_input" in options
    assert not options["handler_input"].required
    assert not options["handler_template_input"].required


def test_with_items_loop_input_supplies_types_and_nested_fields(tmp_path):
    _, options = options_for(
        tmp_path,
        {
            "defaults/main.yml": "servers: []\n",
            "tasks/main.yml": """
                - debug:
                    msg: "{{ item.name }}"
                  loop: "{{ servers }}"
                - debug:
                    msg: "{{ item.legacy }}"
                  with_items: "{{ servers }}"
            """,
        },
        infer_nested_options=True,
    )
    servers = options["servers"]
    assert servers.type == "list"
    assert servers.elements == "dict"
    assert set(servers.options) == {"name", "legacy"}
    assert servers.options["name"].required
    assert servers.options["legacy"].required


def test_with_items_alone_infers_list_input_and_fields(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - debug:
                    msg: "{{ item.legacy }}"
                  with_items: "{{ servers }}"
            """},
        infer_nested_options=True,
    )
    servers = options["servers"]
    assert servers.type == "list"
    assert servers.elements == "dict"
    assert set(servers.options) == {"legacy"}
    assert servers.options["legacy"].required


def test_directory_include_vars_honors_files_matching(tmp_path):
    _, options = options_for(
        tmp_path,
        {
            "vars/data/loaded.yml": "loaded_value: hello\n",
            "vars/data/other.yml": "ignored_value: ignored\n",
            "tasks/main.yml": """
                - include_vars:
                    dir: data
                    files_matching: "^loaded"
                - debug:
                    msg: "{{ loaded_value }}"
            """,
        },
    )
    assert "loaded_value" not in options


def test_directory_include_vars_honors_depth_extensions_and_ignore_files(tmp_path):
    _, options = options_for(
        tmp_path,
        {
            "vars/data/loaded.yaml": "loaded_value: hello\n",
            "vars/data/ignored.yml": "ignored_value: ignored\n",
            "vars/data/deep/hidden.yml": "deep_value: hidden\n",
            "tasks/main.yml": """
                - include_vars:
                    dir: data
                    depth: 1
                    extensions: [yaml]
                    ignore_files:
                      - "^ignored"
                - debug:
                    msg: "{{ loaded_value }}"
            """,
        },
    )
    assert "loaded_value" not in options
    assert "ignored_value" not in options
    assert "deep_value" not in options


def test_free_form_set_fact_is_internal(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - ansible.builtin.set_fact: computed=hello
                - debug:
                    msg: "{{ computed }}"
            """},
    )
    assert "computed" not in options


def test_free_form_debug_var_is_tracked(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - debug: var=app_value
                - debug:
                    msg: "{{ app_other }}"
            """},
    )
    assert set(options) == {"app_value", "app_other"}
    assert options["app_value"].required


def test_unused_macro_dependency_is_optional(tmp_path):
    usage = analyze_jinja(
        "{% macro render(value) %}{{ value }} {{ app_suffix }}{% endmacro %}"
        "{{ app_name }}"
    )
    assert usage.required == {"app_name"}
    _, options = options_for(
        tmp_path,
        {
            "tasks/main.yml": """
                - template:
                    src: app.j2
                    dest: /tmp/review-macro-output
            """,
            "templates/app.j2": (
                "{% macro render(value) %}{{ value }} {{ app_suffix }}{% endmacro %}"
                "{{ app_name }}"
            ),
        },
    )
    assert options["app_name"].required
    assert "app_suffix" in options
    assert not options["app_suffix"].required


def test_statically_empty_with_loops_skip_their_bodies(tmp_path):
    _, options = options_for(
        tmp_path,
        {"tasks/main.yml": """
                - debug:
                    msg: "{{ dead_list_input }}"
                  with_list: []
                - debug:
                    msg: "{{ dead_dict_input }}"
                  with_dict: {}
            """},
    )
    assert "dead_list_input" not in options
    assert "dead_dict_input" not in options


def test_empty_infer_false_schema_clears_existing_specs(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/tasks/main.yml": "[]\n",
            "roles/demo/meta/argument_specs.yml": """
                argument_specs:
                  main:
                    options:
                      stale:
                        type: str
                        required: true
            """,
            "schemas/demo.yml": "infer: false\nargument_specs: {}\n",
        },
    )
    generator = ArgumentSpecsGenerator(schema_dir=tmp_path / "schemas", backup=False)
    generator.process_collection(str(tmp_path))
    spec = tmp_path / "roles/demo/meta/argument_specs.yml"
    data = yaml.safe_load(spec.read_text(encoding="utf-8"))
    assert data == {"argument_specs": {}}
