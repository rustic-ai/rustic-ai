import logging
import os
from typing import Optional

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlmodel import SQLModel, create_engine


class Metastore:
    """
    Metastore class to handle database initialization and engine creation.
    """

    _default_db: str = "sqlite:///rustic_app.db"

    _engine: Optional[Engine] = None

    _database: str = _default_db

    _initialized: bool = False

    @classmethod
    def initialize_engine(cls, db: str = _default_db) -> None:
        """
        Initialize the database and engine.
        """
        if not cls._initialized:
            cls.get_engine(db)
            cls.create_db()
            cls._initialized = True
        else:
            logging.warning("Engine already initialized")  # pragma: no cover

    @classmethod
    def get_engine(cls, sqldb: str = _default_db) -> Engine:
        """
        Initialize the database engine
        """
        if not cls._engine:
            cls._database = sqldb
            cls._engine = create_engine(sqldb)
            try:
                cls.add_missing_columns(cls._engine)
            except Exception:  # pragma: no cover - a read-only or not-yet-created database
                logging.exception("Could not check the metastore for missing columns")
        return cls._engine

    @classmethod
    def create_db(cls) -> None:
        """
        Create the database.
        """
        if cls._engine:
            SQLModel.metadata.create_all(cls._engine)
            cls.add_missing_columns(cls._engine)
        else:
            raise ValueError("Engine not initialized")  # pragma: no cover

    # Nullable columns added after the tables first shipped. create_all doesn't alter existing tables,
    # so they are added here; the SQL in scripts/migrations does the same for databases managed by hand.
    _ADDED_COLUMNS = {"guilds": ["last_error"], "agents": ["last_error"]}

    @classmethod
    def add_missing_columns(cls, engine: Engine) -> None:
        inspector = inspect(engine)
        existing_tables = set(inspector.get_table_names())
        for table, columns in cls._ADDED_COLUMNS.items():
            if table not in existing_tables:
                continue
            present = {c["name"] for c in inspector.get_columns(table)}
            for column in columns:
                if column in present:
                    continue
                logging.warning("Adding missing column %s.%s to the metastore", table, column)
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} JSON"))

    @classmethod
    def get_db_url(cls) -> str:
        """
        Get the database URL.
        """
        return cls._database

    @classmethod
    def drop_db(cls, unsafe=False) -> None:
        """
        Drop the database.
        """
        if cls._engine:
            SQLModel.metadata.drop_all(cls._engine)
            # delete the database
            cls._engine.dispose()
            cls._engine = None
            cls._initialized = False
            # delete the database file if it is sqlite
            if cls._database.startswith("sqlite:///"):  # pragma: no cover
                os.remove(cls._database[10:])

            cls._database = cls._default_db
        elif not unsafe:
            raise ValueError("Engine not initialized")  # pragma: no cover

    @classmethod
    def has_engine(cls) -> bool:
        """
        Check if this process uses a database, whether or not `initialize_engine` opened it.
        """
        return cls._engine is not None

    @classmethod
    def is_initialized(cls) -> bool:
        """
        Check if the engine is initialized.
        """
        return cls._initialized
