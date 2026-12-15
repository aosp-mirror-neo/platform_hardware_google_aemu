import argparse
import os
import sys
from typing import Any

from core.command import (
    Command,
    CommandGroup,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
)
from core.context import ExecutionContext
from lib import source_config as _source_config
from lib.output import print_result

DEFAULT_BRANCHES = _source_config.DEFAULT_BRANCHES
CONFIG_FILE_PATH = _source_config.DEFAULT_CONFIG_PATH
DEFAULT_CODESEARCH_URLS = _source_config.DEFAULT_CODESEARCH_URLS


def _compat_config_path() -> str | None:
    """Returns `CONFIG_FILE_PATH` override when monkeypatched by a caller."""
    if CONFIG_FILE_PATH != _source_config.DEFAULT_CONFIG_PATH:
        return CONFIG_FILE_PATH
    return None


def _display_config_path(*,
                         home_dir: str | os.PathLike[str] | None = None) -> str:
    """Returns the effective config file path for display and JSON output."""
    return str(
        _source_config.resolve_config_file_path(_compat_config_path(),
                                                home_dir=home_dir))


def load_config(
    strict: bool = False,
    *,
    home_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Delegates `load_config` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.load_config(strict=strict, config_path=override)
    return _source_config.load_config(strict=strict, home_dir=home_dir)


def save_config(
    config_data: dict[str, Any],
    *,
    home_dir: str | os.PathLike[str] | None = None,
    text_writer: Any = None,
) -> None:
    """Delegates `save_config` to `lib.source_config`."""
    override = _compat_config_path()
    kwargs: dict[str, Any] = {}
    if text_writer is not None:
        kwargs["text_writer"] = text_writer
    if override is not None:
        _source_config.save_config(config_data, config_path=override, **kwargs)
        return
    _source_config.save_config(config_data, home_dir=home_dir, **kwargs)


def get_source_directory(branch_name: str) -> str | None:
    """Delegates `get_source_directory` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.get_source_directory(
            branch_name, config_path=override
        )
    return _source_config.get_source_directory(branch_name)


def get_codesearch_url_prefix(
    branch_name: str = _source_config.DEFAULT_BRANCH_MAIN_NEXT,
) -> str:
    """Delegates `get_codesearch_url_prefix` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.get_codesearch_url_prefix(
            branch_name, config_path=override
        )
    return _source_config.get_codesearch_url_prefix(branch_name)


def set_codesearch_url_prefix(branch_name: str, url_prefix: str) -> str:
    """Delegates `set_codesearch_url_prefix` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.set_codesearch_url_prefix(
            branch_name, url_prefix, config_path=override
        )
    return _source_config.set_codesearch_url_prefix(branch_name, url_prefix)


def ensure_codesearch_urls_config(
    *,
    home_dir: str | os.PathLike[str] | None = None,
    text_writer: Any = None,
) -> dict[str, str]:
    """Ensures default `codesearch_urls` without wiping corrupt configs."""
    override = _compat_config_path()
    kwargs: dict[str, Any] = {}
    if text_writer is not None:
        kwargs["text_writer"] = text_writer
    if override is not None:
        return _source_config.ensure_codesearch_urls_config(
            config_path=override, **kwargs)
    return _source_config.ensure_codesearch_urls_config(home_dir=home_dir,
                                                        **kwargs)


def build_codesearch_url(
    relative_path: str,
    branch_name: str = _source_config.DEFAULT_BRANCH_MAIN_NEXT,
) -> str:
    """Delegates `build_codesearch_url` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.build_codesearch_url(
            relative_path, branch_name, config_path=override
        )
    return _source_config.build_codesearch_url(relative_path, branch_name)


def get_all_source_directories() -> list[str]:
    """Delegates `get_all_source_directories` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.get_all_source_directories(config_path=override)
    return _source_config.get_all_source_directories()


def find_file_in_source_directories(relative_path: str) -> str | None:
    """Delegates `find_file_in_source_directories` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.find_file_in_source_directories(
            relative_path, config_path=override
        )
    return _source_config.find_file_in_source_directories(relative_path)


def set_source_directory(branch_name: str, source_path: str) -> str:
    """Delegates `set_source_directory` to `lib.source_config`."""
    override = _compat_config_path()
    if override is not None:
        return _source_config.set_source_directory(
            branch_name, source_path, config_path=override
        )
    return _source_config.set_source_directory(branch_name, source_path)


def run_first_time_setup(
    interactive: bool = True,
    *,
    home_dir: str | os.PathLike[str] | None = None,
    text_writer: Any = None,
) -> dict[str, Any]:
    """Runs interactive first-time configuration for `emu-dev-cli.json`."""
    config = load_config(strict=True, home_dir=home_dir)
    source_dirs = config.get("source_directories", {})
    config["codesearch_urls"] = ensure_codesearch_urls_config(
        home_dir=home_dir, text_writer=text_writer)

    if source_dirs:
        return config

    print("-" * 50)
    print(
        "Welcome to emu-dev-cli! First-time source directory configuration."
    )
    print("Specify local source code repository paths for branches.")
    print("-" * 50)

    is_tty = sys.stdin.isatty() and interactive
    new_dirs: dict[str, str] = {}

    for branch in DEFAULT_BRANCHES:
        prompt_val = ""
        if is_tty:
            try:
                prompt_val = input(
                    f"Enter local source path for branch '{branch}' "
                    "(leave blank to skip): "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                prompt_val = ""
        if prompt_val:
            new_dirs[branch] = os.path.abspath(os.path.expanduser(prompt_val))
        else:
            new_dirs[branch] = ""

    config["source_directories"] = new_dirs
    save_config(config, home_dir=home_dir, text_writer=text_writer)
    print(f"\nSaved configuration to {_display_config_path(home_dir=home_dir)}")
    return config


class SourceDirectoryGetCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Gets local source directory path or Code Search URL for a branch name."""

    name = "get"
    help = "Get local source directory path or Code Search URL for a branch name"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "branch",
            type=str,
            help="Branch name (e.g. emu-main-dev, emu-main-next, git_main)",
        )
        parser.add_argument(
            "--codesearch-url",
            "--cs-url",
            "--url",
            dest="codesearch_url",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Outputs the Code Search web URL prefix for the branch instead of local directory path",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_get(args)


class SourceDirectorySetCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Maps a branch name to a local repository source path."""

    name = "set"
    help = "Map a branch name to a local repository source path"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("branch", type=str, help="Branch name (e.g. emu-main-dev)")
        parser.add_argument("path", type=str, help="Local source directory path (e.g. /work/emu-main-dev)")

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_set(args)


class SourceDirectoryListCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Lists all configured branch-to-directory mappings or Code Search URLs."""

    name = "list"
    help = "List all configured branch-to-directory mappings or Code Search URLs"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--codesearch-url",
            "--cs-url",
            "--url",
            dest="codesearch_url",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Outputs Code Search web URL prefixes instead of local directory paths",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_list(args)


class SourceDirectoryCommand(CommandGroup):
    """Parent command group for `emu-dev-cli source-directory`."""

    name = "source-directory"
    help = "Manage and query local source code repository directories for branches"
    subcommand_dest = "source_cmd"
    subcommands = (
        SourceDirectoryGetCommand(),
        SourceDirectorySetCommand(),
        SourceDirectoryListCommand(),
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--codesearch-url",
            "--cs-url",
            "--url",
            dest="codesearch_url",
            action="store_true",
            help="Outputs the Code Search web URL prefix instead of local directory path",
        )
        super().configure_parser(parser)


def register_parser(subparsers):
    return SourceDirectoryCommand().register(subparsers)


def run_get(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    use_cs_url = getattr(args, "codesearch_url", False)
    branch = args.branch
    source_path = get_source_directory(branch)
    cs_url = get_codesearch_url_prefix(branch)

    if use_cs_url:
        if json_mode:
            return print_result({
                "status": "success",
                "action": "source-directory get",
                "branch": branch,
                "codesearch_url": cs_url,
            }, json_mode=True)
        print(cs_url)
        return CommandResult.success(
            {"branch": branch, "codesearch_url": cs_url},
            action="source-directory get",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    if not source_path:
        return print_result({
            "status": "error",
            "action": "source-directory get",
            "branch": branch,
            "error_message": f"No local source directory mapped for branch '{branch}'. Use 'emu-dev-cli source-directory set {branch} <path>' to configure it.",
            "exit_code": 1
        }, json_mode=json_mode, is_error=True)

    if json_mode:
        return print_result({
            "status": "success",
            "action": "source-directory get",
            "branch": branch,
            "source_directory": source_path,
            "codesearch_url": cs_url,
            "exists": os.path.exists(source_path)
        }, json_mode=True)
    print(source_path)
    return CommandResult.success(
        {
            "branch": branch,
            "source_directory": source_path,
            "codesearch_url": cs_url,
            "exists": os.path.exists(source_path),
        },
        action="source-directory get",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_set(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    branch = args.branch
    path_val = args.path
    saved_path = set_source_directory(branch, path_val)

    return print_result({
        "status": "success",
        "action": "source-directory set",
        "summary": f"Mapped branch '{branch}' -> {saved_path}",
        "branch": branch,
        "source_directory": saved_path,
        "config_file": _display_config_path(),
    }, json_mode=json_mode)


def run_list(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    config = load_config()
    config_file = _display_config_path()
    source_dirs = config.get("source_directories", {})
    all_branches = sorted(set(list(source_dirs.keys()) + list(DEFAULT_BRANCHES) + list(DEFAULT_CODESEARCH_URLS.keys())))
    display_cs_urls = {b: get_codesearch_url_prefix(b) for b in all_branches}

    if json_mode:
        return print_result({
            "status": "success",
            "action": "source-directory list",
            "config_file": config_file,
            "source_directories": source_dirs,
            "codesearch_urls": display_cs_urls,
        }, json_mode=True)

    if not source_dirs:
        print(f"No source directories configured in {config_file}.")
        print("Run 'emu-dev-cli source-directory set <branch> <path>' or 'emu-dev-cli init' to configure.")
        return CommandResult.success(
            {"source_directories": source_dirs},
            action="source-directory list",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    print(
        f"Configured source directories and Code Search URLs ({config_file}):\n"
    )
    max_len = max(len(b) for b in all_branches) if all_branches else 12
    for branch in all_branches:
        p = source_dirs.get(branch, "")
        status_flag = "✓" if p and os.path.exists(p) else ("⚠️ missing" if p else "not set")
        cs_url = display_cs_urls.get(branch, "")
        print(f"  • {branch:<{max_len}} -> {p or '(empty)'} [{status_flag}]")
        if cs_url:
            print(f"    {'':<{max_len}}    CS: {cs_url}")
        print()
    return CommandResult.success(
        {"source_directories": source_dirs, "codesearch_urls": display_cs_urls},
        action="source-directory list",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )
