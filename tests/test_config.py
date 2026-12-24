"""The config values install.sh reads."""

import typer
from typer.testing import CliRunner

from src.config import config_cli


def test_install_script_flags_print_bare_values():
    app = typer.Typer()
    app.command()(config_cli)

    def output(flag: str) -> str:
        return CliRunner().invoke(app, [flag]).stdout

    assert output("--project-name") == "claude-usage-notch-server\n"
    assert output("--flask-port") == "5014\n"
    assert "project_name=claude-usage-notch-server\nproject_version=" in output("--all")
