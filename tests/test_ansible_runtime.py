"""Execute generated specs with Ansible so false arguments cannot hide in unit tests.

The ordinary suite skips these tests when ansible-playbook is unavailable. CI
installs ansible-core in a dedicated job and runs this module explicitly.
"""

import os
import shutil
import subprocess
import textwrap

import pytest
import yaml

from generate_argument_specs import ArgumentSpecsGenerator

ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        ANSIBLE_PLAYBOOK is None, reason="ansible-core is not installed"
    ),
]


CASES = {
    "custom_loop": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ package_entry }} {{ package_idx }}"
          loop: [alpha, beta]
          loop_control:
            loop_var: package_entry
            index_var: package_idx
    """},
    "optional_default": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ app_message | default('hello') }}"
    """},
    "chained_defaults_and_optional_loop": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ primary_message | default(legacy_message) | default('hello') }}"
        - ansible.builtin.debug:
            msg: "{{ item }}"
          loop: "{{ app_jobs }}"
          when: app_jobs is defined
    """},
    "lazy_role_default": {
        "defaults/main.yml": """
            app_tarballs: [example.tar.gz]
            app_local_sources: "{{ app_sources }}"
        """,
        "tasks/main.yml": """
            - ansible.builtin.debug:
                msg: "{{ app_local_sources }}"
              when: app_tarballs | length == 0
            - ansible.builtin.debug:
                msg: "{{ app_tarballs }}"
        """,
    },
    "computed_default_override": {
        "defaults/main.yml": 'config_path: "/etc/{{ app_name }}.conf"\n',
        "tasks/main.yml": '- ansible.builtin.debug:\n    msg: "{{ config_path }}"\n',
    },
    "task_vars": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ local_value }}"
          vars:
            local_value: hello
    """},
    "multiple_facts": {"tasks/main.yml": """
        - ansible.builtin.set_fact:
            first_fact: hello
            second_fact: world
        - ansible.builtin.debug:
            msg: "{{ first_fact }} {{ second_fact }}"
    """},
    "registered_result": {
        "tasks/main.yml": """
            - ansible.builtin.debug:
                msg: hello
              register: command_result
            - ansible.builtin.include_tasks: use.yml
        """,
        "tasks/use.yml": """
            - ansible.builtin.debug:
                msg: "{{ command_result }}"
        """,
    },
    "include_scope": {
        "tasks/main.yml": """
            - ansible.builtin.include_tasks: nested/use.yml
              loop: [alpha, beta]
              loop_control:
                loop_var: server_entry
              vars:
                local_value: hello
        """,
        "tasks/nested/use.yml": """
            - ansible.builtin.debug:
                msg: "{{ server_entry }} {{ local_value }}"
        """,
    },
    "guarded_input": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ app_message }}"
          when: app_message is defined
    """},
    "guarded_feature": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ feature_config.name }}"
          when: feature_enabled | default(false)
    """},
    "guarded_assert": {"tasks/main.yml": """
        - ansible.builtin.assert:
            that: input_value is undefined or input_value == 'allowed'
    """},
    "unreachable_inputs": {
        "vars/main.yml": "internal_value: hello\n",
        "templates/unused.j2": "{{ unused_value }}",
        "tasks/main.yml": """
            - ansible.builtin.debug:
                msg: "{{ dead_input }}"
              when: false
            - block:
                - ansible.builtin.debug:
                    msg: "{{ internal_value }}"
              rescue:
                - ansible.builtin.debug:
                    msg: "{{ recovery_input }}"
        """,
    },
    "unused_lazy_var": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: hello
          vars:
            unused_local: "{{ absent_input }}"
    """},
    "include_vars": {
        "vars/data.yml": "loaded_value: hello\n",
        "tasks/main.yml": """
            - ansible.builtin.include_vars: data.yml
            - ansible.builtin.debug:
                msg: "{{ loaded_value }}"
            - ansible.builtin.include_vars:
                file: data.yml
                name: namespaced
            - ansible.builtin.debug:
                msg: "{{ namespaced.loaded_value }}"
            - ansible.builtin.include_vars: file=data.yml name=from_free_form
            - ansible.builtin.debug:
                msg: "{{ from_free_form.loaded_value }}"
        """,
    },
    "mixed_list": {
        "defaults/main.yml": "app_items: [1, 2, other]\n",
        "tasks/main.yml": """
            - ansible.builtin.debug:
                msg: "{{ app_items }}"
        """,
    },
    "secret_default": {
        "defaults/main.yml": "api_token: dummy-review-token\napp_port: 8080\n",
        "tasks/main.yml": "- ansible.builtin.debug:\n    msg: hello\n",
    },
    "unused_vault_default": {
        "defaults/main.yml": """
            api_token: !vault |
              $ANSIBLE_VAULT;1.1;AES256
              1234567890
            app_port: 8080
        """,
        "tasks/main.yml": '- ansible.builtin.debug:\n    msg: "{{ app_port }}"\n',
    },
    "short_variable": {
        "tasks/main.yml": '- ansible.builtin.debug:\n    msg: "{{ x }} {{ role_name }}"\n',
    },
    "curated_alias": {
        "meta/argument_specs.yaml": """
            argument_specs:
              main:
                options:
                  current_name:
                    type: str
                    aliases: [legacy_name]
        """,
        "tasks/main.yml": "- ansible.builtin.debug:\n    msg: hello\n",
    },
    "unknown_types": {"tasks/main.yml": """
        - ansible.builtin.debug:
            msg: "{{ app_config.port }} {{ server_entry }}"
          loop: "{{ app_servers }}"
          loop_control:
            loop_var: server_entry
    """},
    "template_scope": {
        "tasks/main.yml": """
            - ansible.builtin.set_fact:
                computed_value: hello
            - ansible.builtin.template:
                src: app.j2
                dest: "{{ runtime_output }}"
              vars:
                local_value: hello
        """,
        "templates/app.j2": """
            {% set template_local = 'hello' %}
            {% for server in app_servers %}{{ server }}{% endfor %}
            {{ template_local }} {{ local_value }} {{ computed_value }}
        """,
    },
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_generated_spec_preserves_working_role_execution(tmp_path, case):
    role = tmp_path / "roles" / case
    for name, content in CASES[case].items():
        path = role / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    playbook = tmp_path / "playbook.yml"
    role_params = {
        "short_variable": {"x": "provided"},
        "curated_alias": {"legacy_name": "provided"},
        "computed_default_override": {"config_path": "/tmp/custom.conf"},
    }
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "connection": "local",
                    "vars": {
                        "app_config": {"port": 8080},
                        "app_servers": ["alpha", "beta"],
                        "runtime_output": str(tmp_path / "rendered.conf"),
                    },
                    "roles": [{"role": case, **role_params.get(case, {})}],
                }
            ]
        )
    )
    config = tmp_path / "ansible.cfg"
    config.write_text("[defaults]\n")
    env = dict(
        os.environ,
        ANSIBLE_CONFIG=str(config),
        ANSIBLE_LOCAL_TEMP=str(tmp_path / "controller_tmp"),
        ANSIBLE_REMOTE_TEMP=str(tmp_path / "target_tmp"),
        ANSIBLE_NOCOLOR="1",
    )
    command = [ANSIBLE_PLAYBOOK, "-i", "localhost,", str(playbook)]
    baseline = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=45
    )
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr

    gen = ArgumentSpecsGenerator(collection_mode=False)
    gen.process_single_role(str(role))
    gen.save_role_specs(str(role))
    generated = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=45
    )
    assert generated.returncode == 0, generated.stdout + generated.stderr
    if case == "unreachable_inputs":
        assert set(gen.entry_points["main"].options) == {"recovery_input"}
    if case == "secret_default":
        failed = subprocess.run(
            [*command, "-e", "app_port=invalid"],
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0
        assert "Validation of arguments failed" in output
        assert "dummy-review-token" not in output
    if case == "template_scope":
        assert (
            (tmp_path / "rendered.conf")
            .read_text()
            .strip()
            .endswith("hello hello hello")
        )


@pytest.mark.parametrize(
    "strict, item, error",
    [
        (
            False,
            {"name": "example", "url": "https://example.test", "extra": True},
            None,
        ),
        (True, {"name": "example", "url": "https://example.test"}, None),
        (True, {"name": "example"}, "missing required arguments: url"),
        (
            True,
            {"name": "example", "url": "https://example.test", "extra": True},
            "servers.extra",
        ),
    ],
)
def test_inferred_template_fields_with_real_ansible(tmp_path, strict, item, error):
    role = tmp_path / "roles" / "servers"
    (role / "tasks").mkdir(parents=True)
    (role / "defaults").mkdir()
    (role / "templates").mkdir()
    (role / "defaults/main.yml").write_text("servers: []\n", encoding="utf-8")
    (role / "tasks/main.yml").write_text(
        '- ansible.builtin.template:\n    src: servers.j2\n    dest: "{{ output_file }}"\n',
        encoding="utf-8",
    )
    (role / "templates/servers.j2").write_text(
        "{% for server in servers %}{{ server.name }} {{ server.url }}\n{% endfor %}",
        encoding="utf-8",
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=strict)
    gen.process_collection(str(tmp_path))

    rendered = tmp_path / "servers.conf"
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "vars": {"servers": [item], "output_file": str(rendered)},
                    "roles": ["servers"],
                }
            ]
        ),
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        ANSIBLE_LOCAL_TEMP=str(tmp_path / "controller_tmp"),
        ANSIBLE_REMOTE_TEMP=str(tmp_path / "target_tmp"),
        ANSIBLE_NOCOLOR="1",
    )
    result = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", "localhost,", str(playbook)],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    output = result.stdout + result.stderr
    if error is not None:
        assert result.returncode != 0
        assert "Validation of arguments failed" in output
        assert error in output
        assert not rendered.exists()
    else:
        assert result.returncode == 0, output
        assert rendered.read_text().strip() == "example https://example.test"


def test_inferred_loop_label_fields_work_with_real_ansible(tmp_path):
    role = tmp_path / "roles" / "labels"
    (role / "tasks").mkdir(parents=True)
    (role / "defaults").mkdir()
    (role / "defaults/main.yml").write_text("items: []\n", encoding="utf-8")
    (role / "tasks/main.yml").write_text(
        "- ansible.builtin.debug:\n"
        '    msg: "{{ item.id }}"\n'
        '  loop: "{{ items }}"\n'
        "  loop_control:\n"
        '    label: "{{ item.name }}"\n',
        encoding="utf-8",
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=True)
    gen.process_collection(str(tmp_path))

    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "vars": {"items": [{"id": 1, "name": "example"}]},
                    "roles": ["labels"],
                }
            ]
        ),
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        ANSIBLE_LOCAL_TEMP=str(tmp_path / "controller_tmp"),
        ANSIBLE_REMOTE_TEMP=str(tmp_path / "target_tmp"),
        ANSIBLE_NOCOLOR="1",
    )
    result = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", "localhost,", str(playbook)],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("default_source", ["existing_spec", "schema"])
def test_strict_nested_defaults_work_with_real_ansible(tmp_path, default_source):
    role = tmp_path / "roles" / "servers"
    (role / "tasks").mkdir(parents=True)
    (role / "tasks/main.yml").write_text(
        "- ansible.builtin.debug:\n"
        '    msg: "{{ item.name }}"\n'
        '  loop: "{{ servers }}"\n',
        encoding="utf-8",
    )
    if default_source == "existing_spec":
        (role / "meta").mkdir()
        (role / "meta/argument_specs.yml").write_text(
            "argument_specs:\n"
            "  main:\n"
            "    options:\n"
            "      servers:\n"
            "        type: list\n"
            "        elements: dict\n"
            "        default: [{name: example, legacy: kept}]\n",
            encoding="utf-8",
        )
        gen = ArgumentSpecsGenerator(infer_nested_options=True)
    else:
        (role / "defaults").mkdir()
        (role / "defaults/main.yml").write_text("servers: []\n", encoding="utf-8")
        schemas = tmp_path / "schemas"
        schemas.mkdir()
        (schemas / "servers.yml").write_text(
            "argument_specs:\n"
            "  main:\n"
            "    options:\n"
            "      servers:\n"
            "        type: list\n"
            "        elements: dict\n"
            "        default: [{name: example, legacy: kept}]\n",
            encoding="utf-8",
        )
        gen = ArgumentSpecsGenerator(infer_nested_options=True, schema_dir=schemas)
    gen.process_collection(str(tmp_path))

    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "vars": {"servers": [{"name": "example", "legacy": "kept"}]},
                    "roles": ["servers"],
                }
            ]
        ),
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        ANSIBLE_LOCAL_TEMP=str(tmp_path / "controller_tmp"),
        ANSIBLE_REMOTE_TEMP=str(tmp_path / "target_tmp"),
        ANSIBLE_NOCOLOR="1",
    )
    result = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", "localhost,", str(playbook)],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
