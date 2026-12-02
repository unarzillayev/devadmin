import argparse
import asyncio
import importlib
import inspect
import os
import re
import sys
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from devadmin.adapters.base import Filter
from devadmin.auth.login import filter_query, user_model
from devadmin.config import AdminConfig
from devadmin.core.options import ConfigError
from devadmin.core.site import Site
from devadmin.history.service import History

CONFIRM_BELOW_DAYS = 30
SHOWN_LOGIN_LENGTH = 80
INTERRUPTED_EXIT_CODE = 130
FOLDED_SUFFIX = " (matched case-insensitively)"
_DAYS = re.compile(r"[0-9]+d")
_LINE_BREAKS = re.compile(r"\s*[\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]+\s*")


class CommandError(Exception):
    pass


def _one_line(text: str) -> str:
    return _LINE_BREAKS.sub(" ", text.strip())


def _shown(login: str) -> str:
    login = _one_line(login)
    return login if len(login) <= SHOWN_LOGIN_LENGTH else login[:SHOWN_LOGIN_LENGTH] + "…"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {_one_line(str(exc))}"


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _report(prefix: str, exc: BaseException, show_traceback: bool) -> None:
    if show_traceback:
        traceback.print_exception(exc, file=sys.stderr)
    _error(prefix + _describe(exc))


def _config_ref(text: str) -> str:
    module, _, attribute = text.partition(":")
    if not module or not attribute or ":" in attribute:
        raise argparse.ArgumentTypeError(f"expected module:attribute, got {text!r}")
    return text


def _login(text: str) -> str:
    login = text.strip()
    if not login:
        raise argparse.ArgumentTypeError("the login must not be empty")
    return login


def _older_than(text: str) -> timedelta:
    if not _DAYS.fullmatch(text) or int(text[:-1]) < 1:
        raise argparse.ArgumentTypeError(f"expected a positive number of days such as 365d, got {text!r}")
    days = int(text[:-1])
    if days > (datetime.now(UTC) - datetime.min.replace(tzinfo=UTC)).days:
        raise argparse.ArgumentTypeError(f"{text!r} is too large")
    return timedelta(days=days)


def _parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    parser = argparse.ArgumentParser(prog="devadmin", description="Manage devadmin access and change history.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        required=True,
        type=_config_ref,
        metavar="module:attr",
        help="an AdminConfig, or a callable returning one, importable from the current directory",
    )
    common.add_argument("--traceback", action="store_true", help="print the full traceback of an unexpected error")
    for name, help_text in (
        ("grant", "give a user access to the panel"),
        ("revoke", "take panel access away from a user"),
    ):
        command = commands.add_parser(name, parents=[common], help=help_text, description=help_text)
        command.add_argument("login", type=_login, help="the value of the user's login field")
        if name == "grant":
            command.add_argument(
                "--ignore-case",
                action="store_true",
                help="accept a single user whose login differs from the typed one only in case",
            )
    purge = commands.add_parser(
        "purge-history",
        parents=[common],
        help="delete change history older than a number of days",
        description="delete change history older than a number of days",
    )
    purge.add_argument("--older-than", required=True, type=_older_than, metavar="Nd", help="for example 365d")
    purge.add_argument("--yes", action="store_true", help=f"confirm a cutoff under {CONFIRM_BELOW_DAYS} days")
    return parser, purge


async def _call(function: Callable[[], Any]) -> Any:
    result = function()
    if inspect.isawaitable(result):
        result = await result
    return result


async def _load_config(ref: str) -> AdminConfig:
    module_name, _, attribute = ref.partition(":")
    cwd = os.getcwd()
    if sys.path[:1] != [cwd]:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise CommandError(f"--config {ref}: cannot import {module_name}: {_describe(exc)}") from exc
    try:
        target = getattr(module, attribute)
    except AttributeError:
        raise CommandError(f"--config {ref}: {module_name} has no attribute {attribute!r}") from None
    if isinstance(target, AdminConfig):
        return target
    if not callable(target):
        raise CommandError(
            f"--config {ref}: {attribute} is {type(target).__name__}, not an AdminConfig or a callable returning one"
        )
    try:
        result = await _call(target)
    except Exception as exc:
        raise CommandError(f"--config {ref}: calling {attribute} raised {_describe(exc)}") from exc
    if not isinstance(result, AdminConfig):
        raise CommandError(f"--config {ref}: {attribute}() returned {type(result).__name__}, not an AdminConfig")
    return result


def _ambiguous(config: AdminConfig, login: str, count: int, how: str) -> str:
    return f"Login {_shown(login)} is ambiguous: {count} users match {config.login_field}{how}; nothing was changed"


async def _exact_rows(config: AdminConfig, model: Any, query: Any) -> list[Any]:
    try:
        async with config.adapter.atomic():
            return await config.adapter.query(model, query, 0, 2)
    except Exception:
        return []


async def _one_user(
    config: AdminConfig, model: Any, login: str, ignore_case: bool
) -> tuple[Any | None, bool, str]:
    missing = f"No user with {config.login_field} = {_shown(login)}"
    if not login:
        return None, False, missing
    exact = filter_query(Filter(config.login_field, "eq", login))
    rows = await _exact_rows(config, model, exact)
    if len(rows) == 1:
        return rows[0], False, ""
    if rows:
        return None, False, _ambiguous(config, login, await config.adapter.count(model, exact), "")
    folded = filter_query(Filter(config.login_field, "iexact", login))
    rows = await config.adapter.query(model, folded, 0, 2)
    if not rows:
        return None, False, missing
    if len(rows) > 1:
        count = await config.adapter.count(model, folded)
        return None, False, _ambiguous(config, login, count, " case-insensitively")
    if getattr(rows[0], config.login_field) == login:
        return rows[0], False, ""
    if not ignore_case:
        stored = _one_line(str(getattr(rows[0], config.login_field)))
        return None, False, (
            f"{missing}; did you mean {stored}? Re-run with that exact value, or pass --ignore-case."
        )
    return rows[0], True, ""


def _login_warnings(config: AdminConfig, model: Any, user: Any, stored: str) -> list[str]:
    warnings = []
    has_active = any(field.name == "is_active" for field in config.adapter.describe(model))
    if has_active and getattr(user, "is_active") is not True:
        warnings.append(f"{stored} is inactive and cannot log in until it is activated")
    if not getattr(user, config.password_field):
        warnings.append(f"{stored} has no password and cannot log in to the panel with one")
    return warnings


async def run_grant(config: AdminConfig, login: str, value: bool, *, ignore_case: bool = False) -> bool:
    site = Site(config)
    site.build()
    adapter = config.adapter
    history = History(adapter, sensitive_for=site.sensitive_fields)
    model = user_model(config)
    flag = config.access_flag
    async with adapter.atomic():
        user, folded, problem = await _one_user(config, model, login.strip(), ignore_case or not value)
        changed = user is not None and getattr(user, flag) is not value
        if changed:
            summary = "grant via CLI" if value else "revoke via CLI"
            async with history.action(actor=None, kind="custom", source="code", summary=summary) as collector:
                before = history.snapshot(user)
                await adapter.update(user, {flag: value})
                await collector.record_update(user, before=before)
    if user is None:
        _error(problem)
        return False
    stored = _one_line(str(getattr(user, config.login_field)))
    suffix = FOLDED_SUFFIX if folded else ""
    if not changed:
        print(f"{stored} already has {flag} = {value}{suffix}")
    elif value:
        print(f"Granted {flag} to {stored}{suffix}")
    else:
        print(f"Revoked {flag} from {stored}{suffix}")
    if value:
        for warning in _login_warnings(config, model, user, stored):
            print(f"warning: {warning}", file=sys.stderr)
    return True


async def run_purge(config: AdminConfig, older_than: timedelta) -> int:
    removed = await config.adapter.history.purge(older_than=datetime.now(UTC) - older_than)
    print(f"Removed {_plural(removed, 'history action')} older than {_plural(older_than.days, 'day')}")
    return removed


async def _work(config: AdminConfig, args: argparse.Namespace) -> int:
    try:
        if args.command == "purge-history":
            await run_purge(config, args.older_than)
            return 0
        if args.command == "grant":
            granted = await run_grant(config, args.login, True, ignore_case=args.ignore_case)
        else:
            granted = await run_grant(config, args.login, False)
        return 0 if granted else 1
    except ConfigError as exc:
        for line in str(exc).splitlines():
            _error(line)
    except Exception as exc:
        _report("", exc, args.traceback)
    return 1


async def _shutdown(config: AdminConfig, args: argparse.Namespace, code: int) -> int:
    if config.shutdown is None:
        return code
    try:
        await _call(config.shutdown)
    except Exception as exc:
        if code == 0:
            _report("the command completed and its result above stands, but shutdown failed: ", exc, args.traceback)
        else:
            _report("shutdown failed: ", exc, args.traceback)
        return 1
    return code


async def _command(args: argparse.Namespace) -> int:
    try:
        config = await _load_config(args.config)
    except CommandError as exc:
        if args.traceback and exc.__cause__ is not None:
            traceback.print_exception(exc.__cause__, file=sys.stderr)
        _error(str(exc))
        return 1
    for hook in ("startup", "shutdown"):
        if getattr(config, hook) is not None and not callable(getattr(config, hook)):
            _error(f"AdminConfig.{hook}: must be a callable or None")
            return 1
    if config.startup is not None:
        try:
            await _call(config.startup)
        except Exception as exc:
            _report("startup failed: ", exc, args.traceback)
            return 1
    code = 1
    try:
        code = await _work(config, args)
    finally:
        code = await _shutdown(config, args, code)
    return code


def main(argv: list[str] | None = None) -> int:
    parser, purge = _parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "purge-history" and args.older_than < timedelta(days=CONFIRM_BELOW_DAYS) and not args.yes:
            purge.error(
                f"--older-than under {CONFIRM_BELOW_DAYS}d deletes recent history; add --yes to confirm"
            )
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        return asyncio.run(_command(args))
    except KeyboardInterrupt:
        _error("interrupted; check the result with the panel or re-run the command")
        return INTERRUPTED_EXIT_CODE
