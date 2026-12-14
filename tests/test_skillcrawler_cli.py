"""skillcrawler CLI 输出格式化与参数解析测试。"""

import logging
import subprocess
from types import SimpleNamespace

import pytest

import skillcrawler.main as cli


def _repo(**overrides):
    values = {
        "id": 1,
        "repo_name": "openEuler-skills",
        "source": "github",
        "platform": "community",
        "branch": "main",
        "url": "https://github.com/openeuler/openEuler-skills",
        "skill_discover_status": "done",
        "skill_num": 12,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestRepoFormatting:
    def test_format_skill_repo_contains_all_fields(self):
        text = cli._format_skill_repo(_repo())
        assert "repo_id=1" in text
        assert "source=github" in text
        assert "platform=community" in text
        assert "status=done" in text
        assert "skill_num=12" in text

    def test_format_skill_repo_handles_missing_platform(self):
        assert "platform=-" in cli._format_skill_repo(_repo(platform=None))

    def test_display_name_strips_branch_suffix(self):
        assert cli._display_skill_repo_name(_repo(repo_name="owner/repo@dev", branch="dev")) == (
            "owner/repo"
        )

    def test_display_name_keeps_name_without_suffix(self):
        assert cli._display_skill_repo_name(_repo(repo_name="owner/repo", branch="dev")) == (
            "owner/repo"
        )

    def test_display_name_falls_back_to_dash(self):
        assert cli._display_skill_repo_name(_repo(repo_name="", branch="")) == "-"

    def test_status_counts_preserves_order_and_unknown_bucket(self):
        counts = cli._status_counts(
            [
                _repo(skill_discover_status="done"),
                _repo(skill_discover_status="done"),
                _repo(skill_discover_status=None),
            ]
        )
        assert list(counts.items()) == [("done", 2), ("unknown", 1)]

    @pytest.mark.parametrize(
        ("value", "width", "expected"),
        [
            ("short", 10, "short"),
            (None, 10, "-"),
            ("abcdefghij", 6, "abc..."),
            ("abcdefghij", 3, "abc"),
        ],
    )
    def test_clip(self, value, width, expected):
        assert cli._clip(value, width) == expected


class TestErrorFormatting:
    def test_plain_exception_uses_message(self):
        assert cli._format_exception(RuntimeError(" boom ")) == "boom"

    def test_plain_exception_without_message_uses_class_name(self):
        assert cli._format_exception(RuntimeError()) == "RuntimeError"

    def test_exception_without_message_uses_cause_message(self):
        exc = RuntimeError()
        exc.__cause__ = ValueError("root cause")
        assert cli._format_exception(exc) == "root cause"

    def test_process_error_includes_stdout_and_stderr(self):
        exc = subprocess.CalledProcessError(
            2, ["git", "pull"], output="out", stderr="err"
        )
        text = cli._format_exception(exc)
        assert "exit code 2" in text
        assert "git pull" in text
        assert "stdout:\nout" in text
        assert "stderr:\nerr" in text

    def test_process_error_falls_back_to_str(self):
        exc = subprocess.CalledProcessError(1, "git clone")
        assert "exit code 1" in cli._format_process_error(exc)

    def test_timeout_error_includes_output(self):
        exc = subprocess.TimeoutExpired(["git", "fetch"], 30, output="out")
        text = cli._format_timeout_error(exc)
        assert "timed out after 30s" in text
        assert "git fetch" in text
        assert "stdout:\nout" in text

    def test_exception_wrapping_process_error_adds_cause(self):
        cause = subprocess.CalledProcessError(1, "git pull")
        exc = RuntimeError("outer")
        exc.__cause__ = cause
        text = cli._format_exception(exc)
        assert text.startswith("outer\nCaused by:")

    def test_exception_wrapping_timeout_uses_only_cause_when_message_empty(self):
        cause = subprocess.TimeoutExpired("git pull", 5)
        exc = RuntimeError()
        exc.__cause__ = cause
        assert cli._format_exception(exc).startswith("Command timed out")

    def test_format_command_handles_string(self):
        assert cli._format_command("git status") == "git status"

    def test_cli_error_with_tip(self):
        error = cli._build_cli_error("Discover", "bad input", tip="check url")
        assert str(error) == "Discover Error: bad input\nTip: check url"

    def test_cli_error_without_tip(self):
        assert str(cli._build_cli_error("Query", "missing id")) == "Query Error: missing id"


class TestTables:
    def test_print_empty_table_message(self, capsys):
        cli._print_table([], [("a", "A", 5)], empty_message="nothing here")
        assert "nothing here" in capsys.readouterr().out

    def test_print_table_aligns_and_clips(self, capsys):
        cli._print_table(
            [{"name": "abcdefgh"}, {"name": "xy"}],
            [("name", "name", 6)],
            empty_message="empty",
        )
        lines = capsys.readouterr().out.strip().splitlines()
        assert lines[0].strip() == "name"
        assert lines[1].strip() == "------"
        assert "abc..." in lines[2]

    def test_print_repository_table_empty(self, capsys):
        cli._print_repository_table([])
        assert "No skill repos found." in capsys.readouterr().out

    def test_print_repository_table_rows(self, capsys):
        cli._print_repository_table([_repo()])
        out = capsys.readouterr().out
        assert "repo_id" in out
        assert "openEuler-skills" in out

    def test_print_failure_details_skips_empty(self, capsys):
        cli._print_failure_details([])
        assert capsys.readouterr().out == ""

    def test_print_failure_details_logs_each_failure(self, capsys, caplog):
        cli._print_failure_details(
            [{"#": "1", "url": "https://x", "error": "boom"}]
        )
        assert "Failure details" in caplog.text
        assert "https://x" in caplog.text
        assert "boom" in caplog.text

    def test_print_failure_detail(self, capsys, caplog):
        cli._print_failure_detail("2", "https://y", "boom")
        assert "https://y" in caplog.text


class TestParser:
    def test_parser_requires_action(self):
        with pytest.raises(SystemExit):
            cli._build_parser().parse_args([])

    def test_query_parser(self):
        args = cli._build_parser().parse_args(["query", "-i", "7"])
        assert args.action == "query"
        assert args.id == "7"

    def test_discover_parser_defaults(self):
        args = cli._build_parser().parse_args(["discover"])
        assert args.action == "discover"
        assert args.repository_path is None
        assert args.force is False
        assert args.platform is None

    def test_discover_parser_options(self):
        args = cli._build_parser().parse_args(
            ["discover", "-u", "personal/x/skill.yaml", "-r", "/tmp/repo", "-p", "community", "-f"]
        )
        assert args.url == "personal/x/skill.yaml"
        assert args.repository_path == "/tmp/repo"
        assert args.force is True

    def test_delete_parser_requires_id(self):
        with pytest.raises(SystemExit):
            cli._build_parser().parse_args(["delete"])

    def test_delete_parser(self):
        args = cli._build_parser().parse_args(["delete", "-i", "3"])
        assert args.id == "3"

    def test_popularity_parser(self):
        args = cli._build_parser().parse_args(["popularity", "--source", "github"])
        assert args.source == "github"
        assert cli._build_parser().parse_args(["popularity"]).source is None

    def test_popularity_parser_rejects_unknown_source(self):
        with pytest.raises(SystemExit):
            cli._build_parser().parse_args(["popularity", "--source", "gitlab"])

    def test_log_handlers_always_include_stream(self):
        handlers = cli._build_log_handlers()
        assert any(isinstance(handler, logging.StreamHandler) for handler in handlers)
