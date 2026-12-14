"""Every test gets a disposable database, never the operator's roles_bot.db."""

import pytest

import database as db


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_NAME", str(tmp_path / "roles_bot.db"))
    monkeypatch.setattr(db, "_db_initialized", False)
    monkeypatch.setattr(db, "_initialized_path", None)
    for name in ("TOKEN", "WEBAPP_URL", "OWNER_ID", "PROXY", "ALLOWED_SEND_TARGETS"):
        monkeypatch.delenv(name, raising=False)
