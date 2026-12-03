"""Defaults and include discovery must match the files Ansible actually loads."""

import textwrap

import pytest

from generate_argument_specs import ArgumentSpecsGenerator, ConfigError


def write_files(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")


def test_sibling_defaults_and_vars_are_not_automatically_loaded(tmp_path):
    write_files(
        tmp_path,
        {
            "defaults/main.yml": "app_port: 80\n",
            "defaults/unused.yml": "app_port: 9000\nunused_value: hello\n",
            "vars/main.yml": "app_state: present\n",
            "vars/unused.yml": "app_state: absent\nunused_internal: hello\n",
            "tasks/main.yml": "[]\n",
        },
    )
    gen = ArgumentSpecsGenerator(include_vars=True, collection_mode=False)
    gen.process_single_role(str(tmp_path))
    opts = gen.entry_points["main"].options
    assert set(opts) == {"app_port", "app_state"}
    assert opts["app_port"].default == 80
    assert opts["app_state"].default == "present"


@pytest.mark.parametrize("main_name", ["main.yml", "main.yaml", "main.json", "main"])
def test_supported_main_names(tmp_path, main_name):
    write_files(
        tmp_path, {"defaults/" + main_name: '{"app_port": 80}', "tasks/main.yml": "[]"}
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert gen.entry_points["main"].options["app_port"].default == 80


def test_main_directory_loads_nested_supported_files_in_order(tmp_path):
    write_files(
        tmp_path,
        {
            "defaults/main/00_nested/values.yml": "app_port: 80\napp_enabled: true\n",
            "defaults/main/10_override.yaml": "app_port: 8080\n",
            "defaults/main/20_values.json": '{"app_workers": 4}',
            "defaults/main/30_extensionless": "app_name: hello\n",
            "defaults/main/.hidden.yml": "app_port: 9000\n",
            "defaults/main/ignored.txt": "app_port: 9001\n",
            "defaults/main/backup.yml~": "app_port: 9002\n",
            "defaults/main/example.d/values.yml": "app_port: 9003\n",
            "defaults/unselected.yml": "app_port: 9003\n",
            "tasks/main.yml": "[]",
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    opts = gen.entry_points["main"].options
    assert set(opts) == {"app_port", "app_enabled", "app_workers", "app_name"}
    assert opts["app_port"].default == 8080
    assert opts["app_workers"].type == "int"


def test_main_yml_takes_precedence_over_yaml_and_directory(tmp_path):
    write_files(
        tmp_path,
        {
            "defaults/main.yml": "app_port: 80\n",
            "defaults/main.yaml": "app_port: 81\n",
            "defaults/main/extra.yml": "app_port: 82\n",
            "tasks/main.yml": "[]",
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert gen.entry_points["main"].options["app_port"].default == 80


@pytest.mark.parametrize("use_defaults_cli", [False, True])
def test_vault_values_do_not_hide_other_defaults(tmp_path, use_defaults_cli):
    write_files(
        tmp_path,
        {
            "defaults/main.yml": """
                api_token: !vault |
                  $ANSIBLE_VAULT;1.1;AES256
                  1234567890
                app_config:
                  value: !vault encrypted-placeholder
                app_port: 8080
            """,
            "tasks/main.yml": '- debug:\n    msg: "{{ app_port }}"\n',
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    if use_defaults_cli:
        gen.from_defaults_file(str(tmp_path / "defaults/main.yml"))
    else:
        gen.process_single_role(str(tmp_path))
    options = gen.entry_points["main"].options
    assert options["app_port"].default == 8080
    assert options["app_port"].required is False
    assert "api_token" not in options
    assert "app_config" not in options
    output = gen.generate_yaml()
    assert "ANSIBLE_VAULT" not in output
    assert "encrypted-placeholder" not in output


def test_nested_includes_keep_paths_and_resolve_relative_to_parent(tmp_path):
    write_files(
        tmp_path,
        {
            "tasks/main.yml": """
            - include_tasks: first/setup.yml
            - include_tasks: second/setup.yml
        """,
            "tasks/first/setup.yml": """
            - ansible.builtin.import_tasks:
                file: child.yml
            - debug:
                msg: "{{ first_input }}"
        """,
            "tasks/first/child.yml": '- debug:\n    msg: "{{ child_input }}"\n',
            "tasks/second/setup.yml": '- debug:\n    msg: "{{ second_input }}"\n',
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert set(gen.entry_points) == {"main"}
    assert set(gen.entry_points["main"].options) == {
        "first_input",
        "second_input",
        "child_input",
    }
    analysis = gen.analyze_role_structure(str(tmp_path))
    assert analysis["file_includes_map"]["main"] == {"first/setup", "second/setup"}
    assert analysis["file_includes_map"]["first/setup"] == {"first/child"}


def test_mixed_top_level_and_block_fqcn_includes(tmp_path):
    write_files(
        tmp_path,
        {
            "tasks/main.yml": """
            - include_tasks: first.yml
            - block:
                - ansible.builtin.include_tasks: second.yml
              rescue:
                - ansible.builtin.import_tasks: rescue.yml
              always:
                - ansible.builtin.include_tasks:
                    file: always.yml
        """,
            "tasks/first.yml": '- debug:\n    msg: "{{ first_input }}"\n',
            "tasks/second.yml": '- debug:\n    msg: "{{ second_input }}"\n',
            "tasks/rescue.yml": '- debug:\n    msg: "{{ rescue_input }}"\n',
            "tasks/always.yml": '- debug:\n    msg: "{{ always_input }}"\n',
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert set(gen.entry_points) == {"main"}
    assert set(gen.entry_points["main"].options) == {
        "first_input",
        "second_input",
        "rescue_input",
        "always_input",
    }


def test_cycles_terminate_without_losing_other_dependencies(tmp_path):
    write_files(
        tmp_path,
        {
            "tasks/main.yml": "- include_tasks: nested/child.yml\n",
            "tasks/nested/child.yml": """
            - include_tasks: ../main.yml
            - debug:
                msg: "{{ app_name }}"
        """,
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert set(gen.entry_points["main"].options) == {"app_name"}


def test_dynamic_includes_are_not_misidentified_as_literal_paths(tmp_path):
    write_files(
        tmp_path, {"tasks/main.yml": '- include_tasks: "{{ app_task_file }}.yml"\n'}
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    assert gen.parse_task_file_includes(tmp_path / "tasks/main.yml") == set()
    gen.process_single_role(str(tmp_path))
    assert set(gen.entry_points["main"].options) == {"app_task_file"}


def test_only_task_lists_and_referenced_templates_are_scanned(tmp_path):
    write_files(
        tmp_path,
        {
            "tasks/main.yml": """
                - include_tasks: file=setup.json
                - template:
                    dest: /tmp/config
                  args:
                    src: config.j2
            """,
            "tasks/setup.json": '[{"debug": {"msg": "{{ setup_input }}"}}]',
            "tasks/standalone.yml": '- debug:\n    msg: "{{ standalone_input }}"\n',
            "tasks/data.yml": 'value: "{{ not_a_task_input }}"\n',
            "tasks/.archive/example.yml": '- debug:\n    msg: "{{ archived_input }}"\n',
            "templates/config.j2": '{{ direct_input }} {% include "partial.j2" %}',
            "templates/partial.j2": "{{ partial_input }}",
            "templates/example.j2": "{{ unused_input }}",
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(tmp_path))
    assert set(gen.entry_points) == {"main", "standalone"}
    assert set(gen.entry_points["main"].options) == {
        "setup_input",
        "direct_input",
        "partial_input",
    }
    assert set(gen.entry_points["standalone"].options) == {"standalone_input"}


def test_discovery_ignores_paths_outside_each_role_source_directory(tmp_path):
    role = tmp_path / "role"
    write_files(
        tmp_path,
        {
            "outside/tasks.yml": '- debug:\n    msg: "{{ outside_task }}"\n',
            "outside/template.j2": "{{ outside_template }}",
            "outside/defaults.yml": "outside_default: sample\n",
            "role/tasks/main.yml": """
                - include_tasks: ../../outside/tasks.yml
                - include_tasks: linked.yml
                - template: src=linked.j2 dest=/tmp/example
                - template: src=live.j2 dest=/tmp/example
            """,
            "role/templates/live.j2": '{{ live_input }} {% include "../../outside/template.j2" %}',
            "role/defaults/main/local.yml": "role_default: sample\n",
        },
    )
    (role / "tasks/linked.yml").symlink_to(tmp_path / "outside/tasks.yml")
    (role / "templates/linked.j2").symlink_to(tmp_path / "outside/template.j2")
    (role / "defaults/main/linked.yml").symlink_to(tmp_path / "outside/defaults.yml")
    (role / "defaults/main/cycle").symlink_to(
        role / "defaults/main", target_is_directory=True
    )

    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(role))
    assert set(gen.entry_points) == {"main"}
    assert set(gen.entry_points["main"].options) == {"live_input", "role_default"}


def test_collection_ignores_linked_roles_outside_its_roles_directory(tmp_path):
    write_files(
        tmp_path, {"external/tasks/main.yml": "[]", "roles/local/tasks/main.yml": "[]"}
    )
    (tmp_path / "roles/linked").symlink_to(
        tmp_path / "external", target_is_directory=True
    )
    assert ArgumentSpecsGenerator().find_roles(str(tmp_path)) == ["local"]


def test_role_generation_rejects_a_spec_target_outside_role_metadata(tmp_path):
    write_files(
        tmp_path,
        {"role/tasks/main.yml": "[]", "external/specs.yml": "argument_specs: {}\n"},
    )
    external_spec = tmp_path / "external/specs.yml"
    meta = tmp_path / "role/meta"
    meta.mkdir()
    (meta / "argument_specs.yml").symlink_to(external_spec)
    with pytest.raises(ConfigError, match="outside the role"):
        ArgumentSpecsGenerator().process_single_role(str(tmp_path / "role"))
    assert external_spec.read_text() == "argument_specs: {}\n"


def test_defaults_file_keeps_only_public_variable_names(tmp_path):
    write_files(
        tmp_path,
        {
            "defaults.yml": "app_port: 80\n_internal: true\nansible_test: 1\n42: invalid\n"
        },
    )
    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.from_defaults_file(str(tmp_path / "defaults.yml"))
    assert set(gen.entry_points["main"].options) == {"app_port"}
