"""The CLI reports the installed version and keeps every command working."""
from typer.testing import CliRunner

import decisionbound
from decisionbound.cli import app

runner = CliRunner()


def test_version_flag_reports_package_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"dbound {decisionbound.__version__}"


def test_version_flag_wins_over_a_command_and_does_not_run_it(tmp_path):
    result = runner.invoke(app, ["--version", "status", "--path", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.strip() == f"dbound {decisionbound.__version__}"


def test_no_args_still_shows_help_with_the_new_option():
    result = runner.invoke(app, [])
    assert "--version" in result.output
    assert "setup" in result.output


def test_commands_still_run_without_the_flag(tmp_path):
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
