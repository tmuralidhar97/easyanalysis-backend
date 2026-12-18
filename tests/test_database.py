from pathlib import Path

import pytest
from sqlalchemy import text

from app.config import Settings
from app.database import open_database


def test_default_database_creates_parent_directory_for_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings()
    assert settings.database_url == "sqlite:///./data/easyanalysis.db"
    assert not (tmp_path / "data").exists()

    with open_database(settings.database_url) as sessions, sessions() as session:
        assert session.scalar(text("SELECT 1")) == 1
    assert (tmp_path / "data" / "easyanalysis.db").is_file()


def test_database_sessions_commit_and_rollback_with_foreign_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./nested/storage/test.sqlite3")

    with open_database(Settings().database_url) as sessions:
        with sessions.begin() as writer, sessions() as another_connection:
            assert writer.scalar(text("PRAGMA foreign_keys")) == 1
            assert another_connection.scalar(text("PRAGMA foreign_keys")) == 1
            writer.execute(text("CREATE TABLE sample (value INTEGER NOT NULL)"))
            writer.execute(text("INSERT INTO sample (value) VALUES (10)"))

        with pytest.raises(RuntimeError, match="abort transaction"), sessions.begin() as writer:
            writer.execute(text("INSERT INTO sample (value) VALUES (20)"))
            raise RuntimeError("abort transaction")

        with sessions() as reader:
            assert reader.scalars(text("SELECT value FROM sample")).all() == [10]
