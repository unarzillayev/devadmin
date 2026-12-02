import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tortoise import Tortoise, connections
from tortoise.validators import RegexValidator

from devadmin import AdminConfig, ConfigError
from devadmin.adapters.tortoise import TortoiseAdapter
from devadmin.adapters.tortoise.models import DevadminAction
from devadmin.cli import main, run_grant, run_purge
from devadmin.history.records import ActionRecord, ChangeRecord
from devadmin.history.encoding import SENSITIVE
from tests.app.models import Account

ROOT = Path(__file__).resolve().parent.parent
HISTORY_MODELS = "devadmin.adapters.tortoise.models"
TEST_CONFIG = "tests.app.config:config"

CLI_CONFIG = None
NOT_A_CONFIG = 42

whole_command = pytest.mark.skipif(
    bool(os.environ.get("DEVADMIN_TEST_DB_URL")),
    reason="runs main() in its own event loop on a temporary sqlite file; skipped on the shared PostgreSQL run",
)


def _config_ref(name: str = "CLI_CONFIG") -> str:
    return f"{__name__}:{name}"


def _base_values(adapter) -> dict:
    return {
        "adapter": adapter,
        "user_model": "models.Account",
        "login_field": "email",
        "password_field": "password_hash",
        "verify_password": lambda plain, hashed: hashed == "hash:" + plain,
        "secret_key": "test-secret-key-0123456789",
    }


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite://{tmp_path / 'cli.sqlite3'}"


def make_cli_config(tmp_path, events, *, schemas=True, fail_startup=False, fail_shutdown=False, **overrides):
    url = _sqlite_url(tmp_path)

    async def startup():
        events.append("startup")
        if fail_startup:
            raise RuntimeError("startup exploded")
        await Tortoise.init(db_url=url, modules={"models": ["tests.app.models", HISTORY_MODELS]})
        if schemas:
            await Tortoise.generate_schemas(safe=True)

    async def shutdown():
        events.append("shutdown")
        await connections.close_all()
        Tortoise.apps.clear()
        if fail_shutdown:
            raise RuntimeError("close failed")

    values = _base_values(TortoiseAdapter())
    values.update(startup=startup, shutdown=shutdown, **overrides)
    return AdminConfig(**values)


def on_file(tmp_path, work):
    async def run():
        await Tortoise.init(db_url=_sqlite_url(tmp_path), modules={"models": ["tests.app.models", HISTORY_MODELS]})
        try:
            await Tortoise.generate_schemas(safe=True)
            return await work()
        finally:
            await connections.close_all()
            Tortoise.apps.clear()

    return asyncio.run(run())


async def _history(adapter) -> list:
    return await adapter.history.recent(0, 10)


async def test_grant_and_revoke_are_recorded(db, config, plain_user, adapter):
    assert await run_grant(config, "user@b.uz", True)
    assert (await Account.get(id=plain_user.id)).is_superuser
    entry = (await adapter.history.recent(0, 10))[0]
    assert entry.summary == "grant via CLI" and entry.changes[0].changes == {"is_superuser": {"old": False, "new": True}}
    assert await run_grant(config, "user@b.uz", False)


async def test_unknown_login_fails(db, config):
    assert not await run_grant(config, "nobody@b.uz", True)


@pytest.mark.parametrize("value", ["365", "0d", "-1d", "1y"])
def test_older_than_is_validated(value):
    assert main(["purge-history", "--older-than", value, "--config", "tests.app.config:config"]) == 2


async def test_unknown_login_prints_message_and_changes_nothing(db, config, plain_user, adapter, capsys):
    assert not await run_grant(config, "nobody@b.uz", True)
    captured = capsys.readouterr()
    assert captured.err == "error: No user with email = nobody@b.uz\n"
    assert captured.out == ""
    assert await _history(adapter) == []


async def test_grant_then_revoke_records_two_entries(db, config, plain_user, adapter, capsys):
    assert await run_grant(config, "user@b.uz", True)
    assert await run_grant(config, "user@b.uz", False)
    assert not (await Account.get(id=plain_user.id)).is_superuser
    revoked, granted = await _history(adapter)
    assert granted.summary == "grant via CLI" and revoked.summary == "revoke via CLI"
    assert granted.actor_repr == revoked.actor_repr == "system"
    assert granted.kind == revoked.kind == "custom"
    assert granted.source == revoked.source == "code"
    assert granted.changes[0].changes == {"is_superuser": {"old": False, "new": True}}
    assert revoked.changes[0].changes == {"is_superuser": {"old": True, "new": False}}
    assert revoked.changes[0].object_pk == str(plain_user.id)
    assert capsys.readouterr().out == "Granted is_superuser to user@b.uz\nRevoked is_superuser from user@b.uz\n"


async def test_already_granted_changes_nothing(db, config, superuser, adapter, capsys):
    assert await run_grant(config, "root@b.uz", True)
    assert capsys.readouterr().out == "root@b.uz already has is_superuser = True\n"
    assert await _history(adapter) == []


async def test_already_revoked_changes_nothing(db, config, plain_user, adapter, capsys):
    assert await run_grant(config, "user@b.uz", False)
    assert capsys.readouterr().out == "user@b.uz already has is_superuser = False\n"
    assert await _history(adapter) == []


async def test_ambiguous_login_changes_nothing(db, config, plain_user, adapter, capsys):
    other = await Account.create(email="User@b.uz", password_hash="hash:pw")
    assert not await run_grant(config, "USER@B.UZ", True)
    captured = capsys.readouterr()
    assert captured.err.startswith("error: Login USER@B.UZ is ambiguous: 2 users match email case-insensitively")
    assert captured.err.count("\n") == 1
    assert "user@b.uz" not in captured.err and "User@b.uz" not in captured.err
    assert captured.out == ""
    assert not (await Account.get(id=plain_user.id)).is_superuser
    assert not (await Account.get(id=other.id)).is_superuser
    assert await _history(adapter) == []


async def test_exact_match_wins_over_case_variants(db, config, plain_user, capsys):
    other = await Account.create(email="User@b.uz", password_hash="hash:pw")
    assert await run_grant(config, "User@b.uz", True)
    assert (await Account.get(id=other.id)).is_superuser
    assert not (await Account.get(id=plain_user.id)).is_superuser
    assert capsys.readouterr().out == "Granted is_superuser to User@b.uz\n"


async def test_grant_refuses_a_case_variant(db, config, plain_user, adapter, capsys):
    assert not await run_grant(config, "  USER@B.UZ  ", True)
    assert not (await Account.get(id=plain_user.id)).is_superuser
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "error: No user with email = USER@B.UZ; did you mean user@b.uz?"
        " Re-run with that exact value, or pass --ignore-case.\n"
    )
    assert await _history(adapter) == []


async def test_grant_with_ignore_case_prints_stored_login(db, config, plain_user, capsys):
    assert await run_grant(config, "  USER@B.UZ  ", True, ignore_case=True)
    assert (await Account.get(id=plain_user.id)).is_superuser
    assert await run_grant(config, "USER@B.UZ", True, ignore_case=True)
    assert capsys.readouterr().out == (
        "Granted is_superuser to user@b.uz (matched case-insensitively)\n"
        "user@b.uz already has is_superuser = True (matched case-insensitively)\n"
    )


async def test_ignore_case_keeps_ambiguity_an_error(db, config, plain_user, capsys):
    other = await Account.create(email="User@b.uz", password_hash="hash:pw")
    assert not await run_grant(config, "USER@B.UZ", True, ignore_case=True)
    assert "ambiguous" in capsys.readouterr().err
    assert not (await Account.get(id=plain_user.id)).is_superuser
    assert not (await Account.get(id=other.id)).is_superuser


async def test_revoke_falls_back_to_case_insensitive_match(db, config, superuser, adapter, capsys):
    assert await run_grant(config, "ROOT@B.UZ", False)
    assert not (await Account.get(id=superuser.id)).is_superuser
    assert capsys.readouterr().out == "Revoked is_superuser from root@b.uz (matched case-insensitively)\n"
    assert (await _history(adapter))[0].summary == "revoke via CLI"


async def test_revoke_exact_match_has_no_suffix(db, config, superuser, capsys):
    assert await run_grant(config, "root@b.uz", False)
    assert capsys.readouterr().out == "Revoked is_superuser from root@b.uz\n"


@pytest.mark.parametrize("value", [True, False])
async def test_over_long_login_is_no_user(db, config, plain_user, capsys, value):
    login = "a" * 300 + "@b.uz"
    assert not await run_grant(config, login, value, ignore_case=True)
    err = capsys.readouterr().err
    assert err == f"error: No user with email = {'a' * 80}…\n"


async def test_login_rejected_by_a_column_validator_is_no_exact_match(
    db, config, plain_user, superuser, monkeypatch, capsys
):
    email = Account._meta.fields_map["email"]
    monkeypatch.setattr(email, "validators", [*email.validators, RegexValidator(r"[a-z@.]+$", 0)])
    assert not await run_grant(config, "NOBODY@B.UZ", True)
    assert capsys.readouterr().err == "error: No user with email = NOBODY@B.UZ\n"
    assert not await run_grant(config, "USER@B.UZ", True)
    assert "did you mean user@b.uz?" in capsys.readouterr().err
    assert await run_grant(config, "USER@B.UZ", True, ignore_case=True)
    assert await run_grant(config, "ROOT@B.UZ", False)
    assert capsys.readouterr().out == (
        "Granted is_superuser to user@b.uz (matched case-insensitively)\n"
        "Revoked is_superuser from root@b.uz (matched case-insensitively)\n"
    )
    assert (await Account.get(id=plain_user.id)).is_superuser
    assert not (await Account.get(id=superuser.id)).is_superuser


async def test_recorded_snapshot_masks_sensitive_fields(db, config, adapter):
    await Account.create(email="tok@b.uz", password_hash="hash:very-secret", api_token="tok-very-secret")
    assert await run_grant(config, "tok@b.uz", True)
    entry = (await _history(adapter))[0]
    snapshot = entry.changes[0].snapshot
    assert snapshot["password_hash"] == SENSITIVE and snapshot["api_token"] == SENSITIVE
    assert snapshot["is_superuser"] is True
    assert "very-secret" not in repr(entry)


async def test_partial_login_does_not_match(db, config, plain_user):
    assert not await run_grant(config, "user@b", True)
    assert not await run_grant(config, "", True)
    assert not (await Account.get(id=plain_user.id)).is_superuser


async def test_grant_and_history_are_atomic(db, config, plain_user, adapter, monkeypatch):
    async def failing_insert(action, changes):
        raise RuntimeError("history is down")

    monkeypatch.setattr(config.adapter.history, "insert", failing_insert)
    with pytest.raises(RuntimeError, match="history is down"):
        await run_grant(config, "user@b.uz", True)
    assert not (await Account.get(id=plain_user.id)).is_superuser


async def test_grant_warns_about_inactive_account(db, config, capsys):
    account = await Account.create(email="off@b.uz", password_hash="hash:pw", is_active=False)
    assert await run_grant(config, "off@b.uz", True)
    stored = await Account.get(id=account.id)
    assert stored.is_superuser and not stored.is_active
    captured = capsys.readouterr()
    assert captured.out == "Granted is_superuser to off@b.uz\n"
    assert captured.err == "warning: off@b.uz is inactive and cannot log in until it is activated\n"


@pytest.mark.parametrize("password_hash", [None, ""])
async def test_grant_warns_about_missing_password(db, config, capsys, password_hash):
    await Account.create(email="nopw@b.uz", password_hash=password_hash)
    assert await run_grant(config, "nopw@b.uz", True)
    captured = capsys.readouterr()
    assert captured.out == "Granted is_superuser to nopw@b.uz\n"
    assert captured.err == "warning: nopw@b.uz has no password and cannot log in to the panel with one\n"


async def test_revoke_does_not_warn(db, config, capsys):
    await Account.create(email="off@b.uz", password_hash=None, is_active=False, is_superuser=True)
    assert await run_grant(config, "off@b.uz", False)
    assert capsys.readouterr().err == ""


async def test_bad_configuration_raises_config_error(db, make_config, plain_user):
    with pytest.raises(ConfigError, match="access_flag"):
        await run_grant(make_config(access_flag="nope"), "user@b.uz", True)


async def test_purge_removes_only_old_actions(db, config, adapter, old_action_id, capsys):
    action = ActionRecord(
        actor_id=None, actor_repr="system", kind="custom", summary="new", source="code", ip=None, meta={}
    )
    change = ChangeRecord(
        model_key="models.Book",
        object_pk="2",
        object_repr="New",
        op="update",
        changes={"title": {"old": "A", "new": "B"}},
        snapshot={"title": "B"},
        field_labels={"title": {"label": "Title", "type": "str"}},
    )
    recent_id = await adapter.history.insert(action, [change])
    await DevadminAction.filter(id=recent_id).update(created_at=datetime.now(UTC) - timedelta(days=300))
    assert await run_purge(config, timedelta(days=365)) == 1
    assert [entry.action_id for entry in await _history(adapter)] == [recent_id]
    assert capsys.readouterr().out == "Removed 1 history action older than 365 days\n"


def test_main_without_command_is_usage_error():
    assert main([]) == 2


def test_help_exits_zero(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "grant" in out and "revoke" in out and "purge-history" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["grant", "user@b.uz"],
        ["revoke", "user@b.uz"],
        ["purge-history", "--older-than", "365d"],
        ["grant", "user@b.uz", "--config", "tests.app.config"],
        ["grant", "user@b.uz", "--config", ":config"],
        ["grant", "user@b.uz", "--config", "tests.app.config:"],
        ["grant", "   ", "--config", TEST_CONFIG],
        ["grant", "--config", TEST_CONFIG],
        ["revoke", "user@b.uz", "--ignore-case", "--config", TEST_CONFIG],
    ],
)
def test_bad_usage_is_exit_two(argv):
    assert main(argv) == 2


@pytest.mark.parametrize("value", ["1d", "7d", "29d"])
def test_recent_cutoff_needs_yes(value, capsys):
    assert main(["purge-history", "--older-than", value, "--config", TEST_CONFIG]) == 2
    assert "--yes" in capsys.readouterr().err


def test_huge_cutoff_is_usage_error():
    assert main(["purge-history", "--older-than", "99999999999d", "--config", TEST_CONFIG]) == 2


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("tests.app.no_such_module:config", "cannot import tests.app.no_such_module"),
        ("tests.app.config:missing", "has no attribute 'missing'"),
        (f"{__name__}:NOT_A_CONFIG", "is int, not an AdminConfig"),
    ],
)
def test_config_errors_are_one_line(ref, expected, capsys):
    assert main(["grant", "user@b.uz", "--config", ref]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert expected in captured.err and ref in captured.err
    assert "Traceback" not in captured.err


def _recording_config(events):
    async def startup():
        events.append("startup")
        raise RuntimeError("startup exploded")

    async def shutdown():
        events.append("shutdown")

    values = _base_values(TortoiseAdapter())
    return AdminConfig(**values, startup=startup, shutdown=shutdown)


def test_config_from_a_callable(monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", lambda: _recording_config(events))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup"]
    err = capsys.readouterr().err
    assert err == "error: startup failed: RuntimeError: startup exploded\n"


def test_config_from_an_async_callable(monkeypatch):
    events = []

    async def factory():
        return _recording_config(events)

    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", factory)
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup"]


def test_config_callable_must_return_a_config(monkeypatch, capsys):
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", lambda: "nope")
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "returned str, not an AdminConfig" in err


def test_config_callable_that_raises(monkeypatch, capsys):
    def factory():
        raise ValueError("no settings")

    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", factory)
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "ValueError: no settings" in err and "Traceback" not in err


def test_exception_message_is_one_line(monkeypatch, capsys):
    def factory():
        raise ValueError("first line\n  second line\r\nthird")

    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", factory)
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "ValueError: first line second line third" in err


def test_interrupt_returns_130_and_still_shuts_down(monkeypatch, capsys):
    events = []

    async def startup():
        events.append("startup")

    async def shutdown():
        events.append("shutdown")

    async def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("devadmin.cli.run_grant", interrupted)
    values = _base_values(TortoiseAdapter())
    monkeypatch.setattr(
        sys.modules[__name__], "CLI_CONFIG", AdminConfig(**values, startup=startup, shutdown=shutdown)
    )
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 130
    assert events == ["startup", "shutdown"]
    captured = capsys.readouterr()
    assert captured.err == "error: interrupted; check the result with the panel or re-run the command\n"
    assert "Traceback" not in captured.err and captured.out == ""


def test_startup_must_be_callable(monkeypatch, capsys):
    values = _base_values(TortoiseAdapter())
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", AdminConfig(**values, startup="nope"))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert capsys.readouterr().err == "error: AdminConfig.startup: must be a callable or None\n"


def _run(command: list[str]) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_module_entry_point_runs():
    result = _run([sys.executable, "-m", "devadmin", "--help"])
    assert result.returncode == 0 and "purge-history" in result.stdout


def test_installed_script_runs():
    script = Path(sys.executable).parent / "devadmin"
    if not script.exists():
        pytest.skip("the devadmin console script is not installed next to this interpreter")
    result = _run([str(script), "--help"])
    assert result.returncode == 0 and "purge-history" in result.stdout


def test_module_entry_point_returns_usage_code():
    result = _run([sys.executable, "-m", "devadmin"])
    assert result.returncode == 2


@whole_command
def test_main_grants_and_revokes(tmp_path, monkeypatch, capsys):
    on_file(tmp_path, lambda: Account.create(email="user@b.uz", password_hash="hash:pw"))
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 0
    assert events == ["startup", "shutdown"]
    assert capsys.readouterr().out == "Granted is_superuser to user@b.uz\n"
    assert on_file(tmp_path, lambda: Account.get(email="user@b.uz")).is_superuser
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 0
    assert capsys.readouterr().out == "user@b.uz already has is_superuser = True\n"
    assert main(["revoke", "user@b.uz", "--config", _config_ref()]) == 0
    assert capsys.readouterr().out == "Revoked is_superuser from user@b.uz\n"
    entries = on_file(tmp_path, lambda: TortoiseAdapter().history.recent(0, 10))
    assert [entry.summary for entry in entries] == ["revoke via CLI", "grant via CLI"]


@whole_command
def test_main_unknown_login_is_exit_one(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events))
    assert main(["revoke", "nobody@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup", "shutdown"]
    captured = capsys.readouterr()
    assert captured.err == "error: No user with email = nobody@b.uz\n" and captured.out == ""


@whole_command
def test_main_grant_needs_exact_login_or_ignore_case(tmp_path, monkeypatch, capsys):
    on_file(tmp_path, lambda: Account.create(email="user@b.uz", password_hash="hash:pw"))
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events))
    assert main(["grant", "USER@b.uz", "--config", _config_ref()]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.count("\n") == 1
    assert "did you mean user@b.uz?" in captured.err
    assert not on_file(tmp_path, lambda: Account.get(email="user@b.uz")).is_superuser
    assert main(["grant", "USER@b.uz", "--ignore-case", "--config", _config_ref()]) == 0
    assert capsys.readouterr().out == "Granted is_superuser to user@b.uz (matched case-insensitively)\n"
    assert main(["revoke", "USER@b.uz", "--config", _config_ref()]) == 0
    assert capsys.readouterr().out == "Revoked is_superuser from user@b.uz (matched case-insensitively)\n"


@whole_command
def test_main_reports_config_error(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events, access_flag="nope"))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup", "shutdown"]
    err = capsys.readouterr().err
    assert "error: AdminConfig.access_flag: models.Account has no field 'nope'\n" in err
    assert "Traceback" not in err


@whole_command
def test_main_unexpected_failure_still_shuts_down(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events, schemas=False))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup", "shutdown"]
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith("error: OperationalError: ") and "Traceback" not in err


@whole_command
def test_main_traceback_flag(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events, schemas=False))
    assert main(["grant", "user@b.uz", "--config", _config_ref(), "--traceback"]) == 1
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err and "OperationalError" in err


@whole_command
def test_main_startup_failure_skips_shutdown(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events, fail_startup=True))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup"]
    assert capsys.readouterr().err == "error: startup failed: RuntimeError: startup exploded\n"


@whole_command
def test_main_shutdown_failure_after_success(tmp_path, monkeypatch, capsys):
    on_file(tmp_path, lambda: Account.create(email="user@b.uz", password_hash="hash:pw"))
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events, fail_shutdown=True))
    assert main(["grant", "user@b.uz", "--config", _config_ref()]) == 1
    assert events == ["startup", "shutdown"]
    captured = capsys.readouterr()
    assert captured.out == "Granted is_superuser to user@b.uz\n"
    assert captured.err == (
        "error: the command completed and its result above stands, but shutdown failed: RuntimeError: close failed\n"
    )
    assert on_file(tmp_path, lambda: Account.get(email="user@b.uz")).is_superuser


@whole_command
def test_main_purges_with_yes(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(sys.modules[__name__], "CLI_CONFIG", make_cli_config(tmp_path, events))
    assert main(["purge-history", "--older-than", "7d", "--yes", "--config", _config_ref()]) == 0
    assert events == ["startup", "shutdown"]
    assert capsys.readouterr().out == "Removed 0 history actions older than 7 days\n"


async def test_legacy_login_that_fails_a_validator_is_an_exact_match(db, config, monkeypatch, capsys):
    legacy = await Account.create(email="LEGACY@B.UZ", password_hash="hash:pw")
    email = Account._meta.fields_map["email"]
    monkeypatch.setattr(email, "validators", [*email.validators, RegexValidator(r"[a-z@.]+$", 0)])
    assert await run_grant(config, "LEGACY@B.UZ", True)
    assert (await Account.get(id=legacy.id)).is_superuser
    assert await run_grant(config, "LEGACY@B.UZ", False)
    assert not (await Account.get(id=legacy.id)).is_superuser
    captured = capsys.readouterr()
    assert captured.out == "Granted is_superuser to LEGACY@B.UZ\nRevoked is_superuser from LEGACY@B.UZ\n"
    assert captured.err == ""
    assert not await run_grant(config, "legacy@b.uz", True)
    assert "did you mean LEGACY@B.UZ?" in capsys.readouterr().err


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\x0b", "\x0c", "\x1c", "\x85", " ", " "], ids=repr)
async def test_stored_login_is_echoed_on_one_line(db, config, capsys, separator):
    login = f"odd{separator}Granted is_superuser to root@b.uz"
    user = await Account.create(email=login, password_hash=None, is_active=False)
    assert await run_grant(config, login, True)
    assert await run_grant(config, login, True)
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "Granted is_superuser to odd Granted is_superuser to root@b.uz",
        "odd Granted is_superuser to root@b.uz already has is_superuser = True",
    ]
    err = captured.err.splitlines()
    assert len(err) == 4 and all(line.startswith("warning: odd Granted is_superuser to root@b.uz ") for line in err)
    assert (await Account.get(id=user.id)).is_superuser
