from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


def sqlite_url(database_url: str | None) -> URL:
    if not database_url:
        raise ValueError("Set DATABASE_URL to a local SQLite URL.")
    url = make_url(database_url)
    if url.drivername not in {"sqlite", "sqlite+pysqlite"}:
        raise ValueError("DATABASE_URL must use SQLite with the built-in sqlite3 driver.")
    return url


def create_database_engine(database_url: str | None) -> Engine:
    url = sqlite_url(database_url)
    if url.database and url.database != ":memory:" and not url.query.get("uri"):
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"autocommit": False})

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: Connection, _record: object) -> None:
        # sqlite3 can change foreign_keys only outside a transaction.
        autocommit = connection.autocommit
        connection.autocommit = True
        try:
            connection.execute("PRAGMA foreign_keys = ON").close()
        finally:
            connection.autocommit = autocommit

    return engine


@contextmanager
def open_database(database_url: str | None) -> Iterator[sessionmaker[Session]]:
    engine = create_database_engine(database_url)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()
