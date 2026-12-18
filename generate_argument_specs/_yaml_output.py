"""
Mixin class for YAML generation and file output.
"""

import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from ._exceptions import ConfigError
from ._role_yaml import dedicated_specs_path


class YamlOutputMixin:
    """Methods for generating YAML output and saving to files."""

    def generate_yaml(self) -> str:
        """Generate the YAML content for argument_specs.yml"""
        if not self.entry_points:
            return "---\nargument_specs: {}\n...\n"

        specs = {
            "argument_specs": {
                name: entry_point.to_dict()
                for name, entry_point in self.entry_points.items()
            }
        }

        class CustomDumper(yaml.SafeDumper):
            def write_line_break(self, data=None):
                super().write_line_break(data)
                if len(self.indents) == 1:
                    super().write_line_break()

            def increase_indent(self, flow=False, indentless=False):
                return super().increase_indent(flow, False)

            def ignore_aliases(self, data):
                return True

        yaml_content = yaml.dump(
            specs,
            Dumper=CustomDumper,
            default_flow_style=False,
            sort_keys=False,
            indent=2,
            width=120,
            allow_unicode=True,
        )

        return f"---\n{yaml_content}...\n"

    def _backup_file_if_needed(self, output_file: Path) -> None:
        """Create a timestamped backup of an existing file when backup is enabled."""
        if not getattr(self, "backup", True):
            return
        if not output_file.exists():
            return

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        backup_path = output_file.with_name(f"{output_file.name}.{stamp}.bak")
        shutil.copy2(output_file, backup_path)
        self.log_verbose(f"Backed up existing file to: {backup_path}")

    def save_to_file(self, output_file: str):
        """Save the generated specs to a file"""
        yaml_content = self.generate_yaml()

        if self.dry_run:
            self.log_info(f"Dry run: would write to {output_file}", role_prefix=False)
            return

        self._write_specs(Path(output_file), yaml_content)
        self.log_info(f"Argument specs saved to: {output_file}", role_prefix=False)

    def _write_specs(self, path: Path, yaml_content: str):
        # Follow an existing symlink as the previous writer did.
        destination = path.resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as staging:
            temporary = Path(staging) / destination.name
            with open(temporary, "w", encoding="utf-8") as stream:
                stream.write(yaml_content)
            if destination.exists():
                temporary.chmod(stat.S_IMODE(destination.stat().st_mode))
            self._backup_file_if_needed(path)
            temporary.replace(destination)

    @staticmethod
    def role_specs_output_path(role_path: str) -> Path:
        role_dir = Path(role_path)
        existing = dedicated_specs_path(role_dir)
        output = (
            existing
            if existing is not None and existing.suffix != ".json"
            else role_dir / "meta" / "argument_specs.yml"
        )
        if not output.resolve().is_relative_to(role_dir.resolve() / "meta"):
            raise ConfigError(
                f"Spec output is outside the role's meta directory: {output}"
            )
        return output

    def save_role_specs(
        self,
        role_path: str,
        role_name: str = None,
        *,
        clear_existing: bool = False,
    ):
        """Save argument specs for a single role"""
        if role_name is None:
            role_name = Path(role_path).name

        if not self.entry_points:
            if clear_existing and dedicated_specs_path(Path(role_path)) is not None:
                output_file = self.role_specs_output_path(role_path)
                if self.dry_run:
                    self.log_verbose(f"Dry run: would clear specs at {output_file}")
                    return
                yaml_content = self.generate_yaml()
                try:
                    self._write_specs(output_file, yaml_content)
                except (OSError, UnicodeError) as error:
                    raise ConfigError(
                        f"Could not save specs to {output_file}: {error}"
                    ) from error
                self._role_specs[role_name] = yaml_content
                self.log_verbose(f"Cleared argument specs at: {output_file}")
                return
            self.log_verbose(f"No entry points found for role {role_name}")
            return

        output_file = self.role_specs_output_path(role_path)
        if self.dry_run:
            self.log_verbose(f"Dry run: would write to {output_file}")
            return

        yaml_content = self.generate_yaml()
        try:
            self._write_specs(output_file, yaml_content)
        except (OSError, UnicodeError) as error:
            raise ConfigError(
                f"Could not save specs to {output_file}: {error}"
            ) from error
        self._role_specs[role_name] = yaml_content
        self.log_verbose(f"Saved argument specs to: {output_file}")

    def save_all_role_specs(self, collection_path: str = "."):
        """Save argument specs for all processed roles"""
        if self.dry_run:
            return
        for role_name in self.processed_roles:
            role_path = Path(collection_path) / "roles" / role_name
            self._write_specs(
                self.role_specs_output_path(str(role_path)), self._role_specs[role_name]
            )
