import pytest
from tortoise import Tortoise, connections

from tests import conftest


async def _fail() -> None:
    raise RuntimeError("drop failed")


@pytest.fixture
def close_calls(monkeypatch):
    calls = []
    close_all = connections.close_all

    async def spy(*args, **kwargs):
        calls.append(list(Tortoise.apps))
        await close_all(*args, **kwargs)

    monkeypatch.setattr(connections, "close_all", spy)
    return calls


async def test_teardown_closes_and_forgets_apps_when_the_drop_fails(monkeypatch, close_calls):
    with pytest.raises(RuntimeError, match="drop failed"):
        async with conftest._database({"kinds": ["tests.app.kinds"]}):
            monkeypatch.setattr(conftest, "_drop_generated_tables", _fail)
    assert Tortoise.apps == {}
    assert close_calls[-1] == ["kinds"]


async def test_setup_failure_still_closes_and_forgets_apps(monkeypatch, close_calls):
    monkeypatch.setattr(conftest, "_drop_generated_tables", _fail)
    with pytest.raises(RuntimeError, match="drop failed"):
        async with conftest._database({"kinds": ["tests.app.kinds"]}):
            pytest.fail("setup should have failed")
    assert Tortoise.apps == {}
    assert close_calls[-1] == ["kinds"]


async def test_db_fixture_after_failures_sees_only_the_test_app(db, adapter):
    assert {m.key.split(".")[0] for m in adapter.list_models()} == {"models"}
