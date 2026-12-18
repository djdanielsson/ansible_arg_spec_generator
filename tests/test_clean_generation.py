"""Exercise the collection CLI and the role analysis used after specs are removed."""

from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from generate_argument_specs import ArgumentSpecsGenerator, main
from generate_argument_specs._exceptions import ConfigError


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(content), encoding="utf-8")


def test_clean_inference_uses_role_scope_and_type_evidence(tmp_path):
    write_files(
        tmp_path,
        {
            "galaxy.yml": "namespace: example\nname: collection\nversion: 2.0.0\n",
            "roles/shared/defaults/main.yml": "operation_names: {present: create}\n",
            "roles/ansible_example/meta/main.yml": """
                dependencies: [example.collection.shared]
            """,
            "roles/ansible_example/defaults/main.yml": """
                ansible_example_mode: '0644'
                resources: []
                retry_count: "{{ global_retries | default(5) }}"
                secure_logging: "{{ global_secure_logging | default('false') }}"
                assign_service_credentials_to_org: true
                unsafe_alias: "{{ upstream_alias }}"
                wrapper_alias: "{{ unsafe_alias }}"
                unsafe_fallback: "{{ first_alias | default(second_alias) }}"
                safe_fallback: "{{ first_alias | default(second_alias) | default('present') }}"
                encrypted_input: !vault |
                  test fixture
                encrypted_alias: "{{ encrypted_input }}"
                launcher_defaults:
                  - assign_service_credentials_to_org: true
            """,
            "roles/ansible_example/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg: "{{ resource.name }} {{ operation_names.present }} {{ ansible_example_owner | default(omit) }}"
                  retries: "{{ retry_count }}"
                  no_log: "{{ secure_logging }}"
                  loop: "{{ resources }}"
                  loop_control:
                    loop_var: resource
                    label: "{{ display_only }}"
                - ansible.builtin.debug:
                    msg: "{{ wrapper_alias }}"
                  when: upstream_alias is defined
            """,
            "roles/ansible_example/tasks/alternate.yml": """
                - ansible.builtin.debug:
                    msg: "{{ ansible_example_mode }}"
            """,
        },
    )
    generator = ArgumentSpecsGenerator()
    generator.process_collection(str(tmp_path))
    path = tmp_path / "roles/ansible_example/meta/argument_specs.yml"
    entries = yaml.safe_load(path.read_text())["argument_specs"]
    options = entries["main"]["options"]
    assert {
        "operation_names",
        "display_only",
        "unsafe_alias",
        "wrapper_alias",
        "unsafe_fallback",
        "encrypted_input",
        "encrypted_alias",
    }.isdisjoint(options)
    assert options["safe_fallback"]["type"] == "str"
    assert options["ansible_example_mode"]["default"] == "0644"
    assert "required" not in options["ansible_example_owner"]
    assert options["global_retries"]["type"] == "int"
    assert options["retry_count"]["type"] == "int"
    assert options["secure_logging"]["type"] == "bool"
    assert "default" not in options["retry_count"]
    assert options["resources"]["elements"] == "dict"
    assert options["assign_service_credentials_to_org"]["default"] is True
    assert (
        options["launcher_defaults"]["default"][0]["assign_service_credentials_to_org"]
        is True
    )
    assert all("version_added" not in option for option in options.values())
    assert set(entries["alternate"]["options"]) == {"ansible_example_mode"}

    output = path.read_bytes()
    generator.process_collection(str(tmp_path))
    assert path.read_bytes() == output
    assert generator.stats["new_variables"] == 0


def test_cli_recovers_curated_schema_without_generated_files(tmp_path, monkeypatch):
    write_files(
        tmp_path,
        {
            "collection/roles/sample/defaults/main.yml": "servers: []\n",
            "collection/roles/sample/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg: "{{ servers }} {{ internal_report | default({}) }}"
            """,
            "collection/roles/helper/tasks/main.yml": "- ansible.builtin.debug: {msg: hello}\n",
            "schemas/sample.yml": """
                exclude_variables: [internal_report]
                argument_specs:
                  main:
                    short_description: Configure servers
                    options:
                      servers:
                        type: list
                        version_added: 1.4.0
                        default: [{address: example.test}]
                        options:
                          address:
                            type: str
                            required: true
                          state:
                            type: str
                            choices: [present, absent]
            """,
            "schemas/helper.yml": "infer: false\nargument_specs: {}\n",
        },
    )
    for _ in range(2):
        path = tmp_path / "collection/roles/sample/meta/argument_specs.yml"
        path.unlink(missing_ok=True)
        monkeypatch.setattr(
            "sys.argv",
            [
                "generate-argument-spec",
                "--collection-path",
                str(tmp_path / "collection"),
                "--schema-dir",
                str(tmp_path / "schemas"),
            ],
        )
        main()
        entry = yaml.safe_load(path.read_text())["argument_specs"]["main"]
        assert entry["short_description"] == "Configure servers"
        assert set(entry["options"]) == {"servers"}
        assert entry["options"]["servers"]["version_added"] == "1.4.0"
        assert entry["options"]["servers"]["elements"] == "dict"
        assert entry["options"]["servers"]["default"] == [{"address": "example.test"}]
        assert entry["options"]["servers"]["options"]["address"]["required"]
        assert entry["options"]["servers"]["options"]["state"]["choices"] == [
            "present",
            "absent",
        ]
        assert not (
            tmp_path / "collection/roles/helper/meta/argument_specs.yml"
        ).exists()


def test_bad_schema_does_not_write_role_spec(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/sample/tasks/main.yml": "[]\n",
            "schemas/sample.yml": "exclude_variables: internal\nargument_specs: {}\n",
        },
    )
    generator = ArgumentSpecsGenerator(schema_dir=tmp_path / "schemas")
    with pytest.raises(ConfigError, match="exclude_variables must be a list"):
        generator.process_single_role(str(tmp_path / "roles/sample"))
    assert not (tmp_path / "roles/sample/meta/argument_specs.yml").exists()


def test_existing_current_version_and_new_option_are_counted_by_membership(tmp_path):
    write_files(
        tmp_path,
        {
            "galaxy.yml": "namespace: example\nname: collection\nversion: 2.0.0\n",
            "roles/sample/defaults/main.yml": "new_option: 42\n",
            "roles/sample/meta/argument_specs.yml": """
                argument_specs:
                  main:
                    options:
                      old_option:
                        type: str
                        version_added: 2.0.0
            """,
        },
    )
    generator = ArgumentSpecsGenerator()
    generator.process_collection(str(tmp_path))
    assert generator.stats["new_variables"] == 1
    assert generator.stats["existing_variables"] == 1
    assert generator.entry_points["main"].options["new_option"].version_added == "2.0.0"
    generator.process_collection(str(tmp_path))
    assert generator.stats["new_variables"] == 0
    assert generator.stats["existing_variables"] == 2


@pytest.mark.parametrize("strict", [False, True])
def test_role_source_describes_nested_fields_and_can_validate_them(tmp_path, strict):
    write_files(
        tmp_path,
        {
            "roles/source/defaults/main.yml": """
                servers: []
                sections: []
                workers:
                  - {name: worker, extension: true}
                features: {}
            """,
            "roles/source/tasks/main.yml": """
                - ansible.builtin.template:
                    src: config.j2
                    dest: /workspace/example.conf
                - ansible.builtin.include_tasks: worker.yml
                  loop: "{{ workers }}"
                  loop_control:
                    loop_var: worker
                - ansible.builtin.debug:
                    msg: "{{ features['deploy'] | default(false) }}"
            """,
            "roles/source/tasks/worker.yml": """
                - ansible.builtin.debug:
                    msg: "{{ worker.name }} {{ worker.port | default(443) }}"
            """,
            "roles/source/tests/configs/sample.yml": """
                servers:
                  - name: example
                    url: https://example.test
                    extra_setting: fixture-only-value
                    "{{ dynamic_key }}": ignored
            """,
            "roles/source/templates/config.j2": """
                {% for section in sections %}
                {{ section.header }}
                {% for pair in section.keypairs | default([]) %}
                {{ pair.key }}={{ pair.value }}
                {% endfor %}
                {% endfor %}
                {% for server in servers %}
                {% include 'server.j2' %}
                {% if server.auth_url is defined %}
                {{ server.auth_url }}
                {% endif %}
                {% if server.enabled | default(false) %}
                {{ server.private_key }}
                {% endif %}
                {% for server in ['literal'] %}{{ server.upper() }}{% endfor %}
                {% endfor %}
            """,
            "roles/source/templates/server.j2": (
                "{% set record = server %}{{ record.name }} {{ server['url'] }}\n"
            ),
        },
    )
    generator = ArgumentSpecsGenerator(infer_nested_options=strict)
    generator.process_collection(str(tmp_path))
    path = tmp_path / "roles/source/meta/argument_specs.yml"
    options = yaml.safe_load(path.read_text())["argument_specs"]["main"]["options"]

    if not strict:
        assert "options" not in options["servers"]
        assert "[].name (required)" in options["servers"]["description"]
        assert "[].auth_url (optional)" in options["servers"]["description"]
        assert "[].keypairs[].key (required)" in options["sections"]["description"]
        assert "[].name (required)" in options["workers"]["description"]
        assert "deploy (optional)" in options["features"]["description"]
        generator.infer_nested_options = True
        generator.process_collection(str(tmp_path))
        rewritten = yaml.safe_load(path.read_text())["argument_specs"]["main"][
            "options"
        ]
        assert rewritten["servers"]["options"]["name"]["required"]
        assert rewritten["servers"]["options"]["url"]["required"]
        return

    servers = options["servers"]["options"]
    assert set(servers) == {
        "name",
        "url",
        "auth_url",
        "enabled",
        "private_key",
        "extra_setting",
    }
    assert servers["extra_setting"] == {"type": "raw"}
    assert servers["name"]["required"]
    assert servers["url"]["required"]
    assert "required" not in servers["auth_url"]
    assert "required" not in servers["private_key"]
    assert servers["private_key"]["no_log"]
    assert options["servers"]["elements"] == "dict"
    sections = options["sections"]["options"]
    assert sections["header"]["required"]
    keypairs = sections["keypairs"]
    assert "required" not in keypairs
    assert keypairs["type"] == "list" and keypairs["elements"] == "dict"
    assert keypairs["options"]["key"]["required"]
    assert keypairs["options"]["value"]["required"]
    workers = options["workers"]["options"]
    assert workers["name"]["required"]
    assert "required" not in workers["port"]
    assert "extension" in workers
    assert set(options["features"]["options"]) == {"deploy"}


def test_guarded_and_filtered_loops_do_not_require_body_fields(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/tasks/main.yml": """
                - ansible.builtin.template:
                    src: app.j2
                    dest: /workspace/example.conf
                - ansible.builtin.debug:
                    msg: "{{ item.id }}"
                  loop: "{{ hosts }}"
                  when: item.active | default(false)
            """,
            "roles/demo/templates/app.j2": """
                {% for server in servers if server.enabled | default(false) %}
                {{ server.id }}
                {% endfor %}
                {% for host in aliases %}
                {% if host.disabled | default(false) %}{% continue %}{% endif %}
                {{ host.id }}
                {% endfor %}
            """,
        },
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=True)
    gen.process_collection(str(tmp_path))
    for name in ("hosts", "servers", "aliases"):
        assert not gen.entry_points["main"].options[name].options["id"].required


def test_inferred_fields_allow_scalar_and_mapping_fallbacks(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": "teams: []\n",
            "roles/demo/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg:
                      - "{{ item.organization.name | default(item.organization) | mandatory }}"
                      - "{{ item.environment.name | default(item.environment | default(omit)) }}"
                      - "{{ item.project.name if item.project is mapping else item.project }}"
                      - "{{ item.contact.email }}"
                  loop: "{{ teams }}"
            """,
        },
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=True)
    gen.process_collection(str(tmp_path))
    options = gen.entry_points["main"].options["teams"].options
    for name in ("organization", "environment", "project"):
        assert options[name].type == "raw"
        assert options[name].options is None
    assert options["organization"].required
    assert not options["environment"].required
    assert options["contact"].options["email"].required


@pytest.mark.parametrize(
    "loop_expression",
    [
        "legacy_records if legacy_records is defined else records",
        "legacy_records | default(records)",
    ],
)
def test_aliased_task_loops_infer_fields_for_both_inputs(tmp_path, loop_expression):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": "records: []\n",
            "roles/demo/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg:
                      - "{{ entry.name | mandatory }}"
                      - "{{ entry.organization.name | default(entry.organization | mandatory) }}"
                  loop: "{{ LOOP_EXPRESSION }}"
                  loop_control:
                    loop_var: entry
            """.replace(
                "LOOP_EXPRESSION", loop_expression
            ),
        },
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=True)
    gen.process_collection(str(tmp_path))
    options = gen.entry_points["main"].options
    for name in ("records", "legacy_records"):
        spec = options[name]
        assert spec.type == "list" and spec.elements == "dict"
        assert spec.options["name"].required
        assert spec.options["organization"].type == "raw"
        assert spec.options["organization"].options is None
        assert not spec.required


def test_unsafe_computed_default_option_remains_declarable_without_default(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": 'config_path: "/etc/{{ app_name }}.conf"\n',
            "roles/demo/tasks/main.yml": '- ansible.builtin.debug: {msg: "{{ config_path }}"}\n',
        },
    )
    gen = ArgumentSpecsGenerator()
    gen.process_collection(str(tmp_path))
    options = yaml.safe_load(
        (tmp_path / "roles/demo/meta/argument_specs.yml").read_text()
    )["argument_specs"]["main"]["options"]
    assert "config_path" in options
    assert "default" not in options["config_path"]
    assert options["config_path"]["type"] == "path"


@pytest.mark.parametrize("default_source", ["existing_spec", "schema"])
def test_strict_nested_options_include_keys_from_existing_defaults(
    tmp_path, default_source
):
    files = {
        "roles/demo/tasks/main.yml": """
            - ansible.builtin.debug:
                msg: "{{ item.name }}"
              loop: "{{ servers }}"
        """,
    }
    if default_source == "existing_spec":
        files["roles/demo/meta/argument_specs.yml"] = """
            argument_specs:
              main:
                options:
                  servers:
                    type: list
                    elements: dict
                    default: [{name: a, legacy: b}]
        """
    else:
        files["roles/demo/defaults/main.yml"] = "servers: []\n"
    write_files(tmp_path, files)
    schema_dir = None
    if default_source == "schema":
        schema_dir = tmp_path / "schemas"
        schema_dir.mkdir()
        (schema_dir / "demo.yml").write_text(
            dedent("""
                argument_specs:
                  main:
                    options:
                      servers:
                        type: list
                        elements: dict
                        default: [{name: a, legacy: b}]
                """),
            encoding="utf-8",
        )
    gen = ArgumentSpecsGenerator(infer_nested_options=True, schema_dir=schema_dir)
    gen.process_collection(str(tmp_path))
    options = yaml.safe_load(
        (tmp_path / "roles/demo/meta/argument_specs.yml").read_text()
    )["argument_specs"]["main"]["options"]
    assert options["servers"]["default"] == [{"name": "a", "legacy": "b"}]
    assert set(options["servers"]["options"]) == {"name", "legacy"}
    assert options["servers"]["options"]["name"]["required"]
    assert "required" not in options["servers"]["options"]["legacy"]


def test_loop_control_label_fields_are_optional_nested_options(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": "items: []\n",
            "roles/demo/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg: "{{ item.id }}"
                  loop: "{{ items }}"
                  loop_control:
                    label: "{{ item.name }}-{{ display_only }}"
            """,
        },
    )
    gen = ArgumentSpecsGenerator(infer_nested_options=True)
    gen.process_collection(str(tmp_path))
    options = gen.entry_points["main"].options
    assert "display_only" not in options
    assert set(options["items"].options) == {"id", "name"}
    assert options["items"].options["id"].required
    assert not options["items"].options["name"].required


def test_schema_merge_preserves_existing_option_metadata(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": "servers: []\n",
            "roles/demo/tasks/main.yml": '- ansible.builtin.debug: {msg: "{{ servers }}"}\n',
            "roles/demo/meta/argument_specs.yml": """
                argument_specs:
                  main:
                    options:
                      servers:
                        type: list
                        description: Curated description
                        choices: [a]
                        version_added: "1.0.0"
            """,
        },
    )
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir()
    (schema_dir / "demo.yml").write_text(
        dedent("""
            argument_specs:
              main:
                options:
                  servers:
                    default: [a]
            """),
        encoding="utf-8",
    )
    gen = ArgumentSpecsGenerator(schema_dir=schema_dir)
    gen.process_collection(str(tmp_path))
    options = yaml.safe_load(
        (tmp_path / "roles/demo/meta/argument_specs.yml").read_text()
    )["argument_specs"]["main"]["options"]
    assert options["servers"]["description"] == "Curated description"
    assert options["servers"]["choices"] == ["a"]
    assert options["servers"]["version_added"] == "1.0.0"
    assert options["servers"]["default"] == ["a"]


@pytest.mark.parametrize(
    "files",
    [
        {"roles/demo/tasks/main.yml": """
                - ansible.builtin.debug:
                    msg: "{{ needed }} {{ item }}"
                  with_items: [alpha, beta]
            """},
        {
            "roles/demo/tasks/main.yml": """
                - ansible.builtin.template:
                    src: app.j2
                    dest: /workspace/example.conf
            """,
            "roles/demo/templates/app.j2": (
                "{% for value in ['alpha', 'beta'] %}{{ needed }}{% endfor %}"
            ),
        },
    ],
    ids=["static_with_items", "literal_template_for"],
)
def test_statically_nonempty_loops_keep_required_body_inputs(tmp_path, files):
    write_files(tmp_path, files)
    gen = ArgumentSpecsGenerator()
    gen.process_collection(str(tmp_path))
    options = yaml.safe_load(
        (tmp_path / "roles/demo/meta/argument_specs.yml").read_text()
    )["argument_specs"]["main"]["options"]
    assert options["needed"]["required"] is True


def test_partial_template_path_default_uses_path_inference(tmp_path):
    write_files(
        tmp_path,
        {
            "roles/demo/defaults/main.yml": """
                app_name: demo
                config_path: "/etc/{{ app_name }}.conf"
            """,
            "roles/demo/tasks/main.yml": '- ansible.builtin.debug: {msg: "{{ config_path }}"}\n',
        },
    )
    gen = ArgumentSpecsGenerator()
    gen.process_collection(str(tmp_path))
    options = yaml.safe_load(
        (tmp_path / "roles/demo/meta/argument_specs.yml").read_text()
    )["argument_specs"]["main"]["options"]
    assert options["config_path"]["type"] == "path"
    assert "default" not in options["config_path"]
