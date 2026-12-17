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
