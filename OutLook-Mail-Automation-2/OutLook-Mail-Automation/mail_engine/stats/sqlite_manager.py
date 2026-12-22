"""SQLite connection and query management for Outlook Mail Automation.

This module provides thread-safe SQLite access with the following invariants:

* **isolation_level=None** — pysqlite never injects an implicit ``BEGIN``,
  so every DML statement auto-commits unless the caller explicitly opens a
  transaction.  This prevents the leaked shared-locks described in Bug 6.

* **WAL journal mode** — enables concurrent readers + single writer.  The
  ``wal_checkpoint()`` helper lets callers truncate the WAL between folders
  so it doesn't grow unbounded.

* **Thread-local connections** — each thread gets its own
  ``sqlite3.Connection`` cached in ``threading.local()``.  A ``_registry``
  dict tracks all live connections so ``close_all()`` can clean up from any
  thread (Bug 9).

* **atexit safety net** — ``ConnectionManager.close_all()`` is registered
  via ``atexit`` so that an unclean interpreter exit still releases file
  descriptors and WAL locks (Bug 6 / Bug 9).

Usage — ``db_conn()`` context manager::

    cm = ConnectionManager()
    with cm.db_conn() as conn:
        conn.execute("INSERT INTO senders ...")
    # auto-commits on success, rolls back on exception

Usage — ``DatabaseManager`` facade (unchanged public API)::

    db = DatabaseManager()
    db.execute("UPDATE senders SET status=? WHERE id=?", ("USED", 42))
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import sqlite3
import threading
from typing import Any, Generator, Sequence

from mail_engine.config import config

_logger = logging.getLogger(__name__)


class ConnectionManager:
    """Manages the SQLite database connection path and thread-local instances."""

    _instance: ConnectionManager | None = None
    _lock: threading.Lock = threading.Lock()
    _atexit_registered: bool = False  # class-level flag for idempotent atexit

    @classmethod
    def reset_instance(cls) -> None:
        with cls._lock:
            cls._instance = None

    def __new__(cls) -> ConnectionManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(ConnectionManager, cls).__new__(cls)
                cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return

        self._initialized = True
        self._local: threading.local = threading.local()
        # thread_id -> connection, so close_all() can reach connections owned
        # by other (finished) threads.  Guarded by its own lock.
        self._registry: dict[int, sqlite3.Connection] = {}
        self._registry_lock: threading.Lock = threading.Lock()

        # Bug 6 / Bug 9 — register atexit handler exactly once so that even
        # an unclean exit releases FDs and WAL locks.
        if not ConnectionManager._atexit_registered:
            atexit.register(ConnectionManager._atexit_close_all)
            ConnectionManager._atexit_registered = True

    # ------------------------------------------------------------------
    # atexit callback (static so it doesn't prevent GC of the instance)
    # ------------------------------------------------------------------
    @staticmethod
    def _atexit_close_all() -> None:
        """Called by atexit — close every tracked connection."""
        inst = ConnectionManager._instance
        if inst is not None:
            inst.close_all()

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def get_conn(self) -> sqlite3.Connection:
        """Get or create this thread's connection (autocommit + WAL)."""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            # isolation_level=None -> autocommit: pysqlite never injects an
            # implicit BEGIN, so explicit BEGIN IMMEDIATE transactions cannot
            # collide (Bug 6).  check_same_thread=False lets close_all()
            # close a finished thread's connection from the controller thread.
            conn = sqlite3.connect(
                config.DB_PATH,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=30000;")
            self._local.conn = conn
            with self._registry_lock:
                self._registry[threading.get_ident()] = conn
        return self._local.conn

    def close(self) -> None:
        """Close the calling thread's connection (best effort)."""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                # Bug 6 — log instead of silently swallowing
                _logger.warning("Failed to close thread connection: %s", exc)
            try:
                del self._local.conn
            except AttributeError:
                pass
            with self._registry_lock:
                self._registry.pop(threading.get_ident(), None)

    def close_all(self) -> None:
        """Close every tracked connection across all threads.

        Called between folders / on shutdown after worker threads are joined,
        so no connection is in concurrent use when it is closed.
        Bug 9 — ensures thread-local connections are explicitly closed.
        """
        with self._registry_lock:
            conns = list(self._registry.values())
            self._registry.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception as exc:
                # Bug 9 — log instead of silently swallowing
                _logger.warning("Failed to close tracked connection: %s", exc)
        if hasattr(self._local, "conn"):
            try:
                del self._local.conn
            except AttributeError:
                pass

    # ------------------------------------------------------------------
    # db_conn() context manager  (Bug 6 — belt-and-suspenders tx safety)
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def db_conn(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager providing transaction-safe access to a connection.

        * On normal exit: commits any open transaction.
        * On exception: rolls back, then re-raises.

        Example::

            with connection_manager.db_conn() as conn:
                conn.execute("INSERT INTO senders ...")
        """
        conn = self.get_conn()
        try:
            yield conn
            # Auto-commit pending work on clean exit
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    # ------------------------------------------------------------------
    # WAL maintenance  (Bug 6 — WAL file grows unbounded)
    # ------------------------------------------------------------------

    def wal_checkpoint(self) -> None:
        """Run a WAL checkpoint (TRUNCATE) on the current thread's connection.

        Call this between folders so the WAL file doesn't grow unbounded.
        TRUNCATE mode rewrites the database and resets the WAL to zero length.
        """
        conn = self.get_conn()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            _logger.info("WAL checkpoint (TRUNCATE) completed")
        except sqlite3.OperationalError as exc:
            _logger.warning("WAL checkpoint failed: %s", exc)


class SchemaManager:
    """Handles the creation and initialization of the database schema and tables."""

    @staticmethod
    def init_db(db_path: str) -> str:
        """Migrate the authoritative database in place; never substitute an empty DB."""
        from mail_engine.stats.schema import initialize

        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            initialize(conn, db_path, config.ACTIVE_FOLDER)
        finally:
            conn.close()
        return db_path


class QueryExecutor:
    """Handles execution of raw queries and fetching data safely."""

    def __init__(self, conn_manager: ConnectionManager) -> None:
        self.conn_manager: ConnectionManager = conn_manager

    def execute(self, query: str, params: Sequence[Any] = ()) -> int | None:
        """Execute a single write (INSERT/UPDATE/DELETE).

        With isolation_level=None each statement auto-commits immediately,
        which is the correct behaviour for single-statement DML (Bug 6).
        """
        conn = self.conn_manager.get_conn()
        try:
            curr = conn.execute(query, params)
            return curr.lastrowid
        except Exception as e:
            _logger.error("DB Execute Error: %s | Query: %s", e, query)
            raise

    def execute_many(self, query: str, params_list: Sequence[Sequence[Any]]) -> None:
        """Bulk execute inside a single transaction (atomic + fast)."""
        conn = self.conn_manager.get_conn()
        try:
            # Defensive: if a prior error path left an uncommitted transaction
            # open, commit it before starting a new one.  With
            # isolation_level=None this should not normally happen, but
            # guarding here prevents "cannot start a transaction within a
            # transaction" errors.  (Bug 6 — explicit transaction hygiene)
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN")
            conn.executemany(query, params_list)
            conn.commit()
        except Exception as e:
            conn.rollback()
            _logger.error("DB Bulk Error: %s", e)
            raise

    def _execute_fetch(
        self,
        query: str,
        params: Sequence[Any] = (),
        fetch_all: bool = False,
    ) -> Any:
        """Internal helper to execute a fetch query."""
        conn = self.conn_manager.get_conn()
        curr = conn.cursor()
        curr.execute(query, params)
        return curr.fetchall() if fetch_all else curr.fetchone()

    def fetch_one(self, query: str, params: Sequence[Any] = ()) -> Any:
        """Fetch a single row."""
        return self._execute_fetch(query, params, fetch_all=False)

    def fetch_all(self, query: str, params: Sequence[Any] = ()) -> list[Any]:
        """Fetch all rows."""
        return self._execute_fetch(query, params, fetch_all=True)


class DatabaseManager:
    """Facade class maintaining backward compatibility.

    Orchestrates ConnectionManager, SchemaManager, and QueryExecutor.
    """

    _instance: DatabaseManager | None = None
    _lock: threading.Lock = threading.Lock()

    @classmethod
    def reset_instance(cls) -> None:
        with cls._lock:
            # Close all open connections before dropping the managers so we
            # never leak file descriptors or hold WAL locks across folders.
            try:
                ConnectionManager().close_all()
            except Exception as exc:
                _logger.warning("close_all() during reset failed: %s", exc)
            ConnectionManager.reset_instance()
            cls._instance = None

    def __new__(cls) -> DatabaseManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(DatabaseManager, cls).__new__(cls)
                cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return

        # Publish initialization only after migration succeeds.
        # Initialize components
        self.connection_manager: ConnectionManager = ConnectionManager()
        SchemaManager.init_db(config.DB_PATH)
        self._campaign_cache = {}
        self.executor: QueryExecutor = QueryExecutor(self.connection_manager)
        self._initialized = True

    @property
    def campaign_id(self):
        from mail_engine.stats.campaigns import resolve_campaign
        key = (config.DB_PATH, config.ACTIVE_FOLDER)
        if key not in self._campaign_cache:
            conn = self.connection_manager.get_conn()
            nested = conn.in_transaction
            resolved = resolve_campaign(conn, *key)
            if nested:
                return resolved  # an enclosing import can still roll this back
            self._campaign_cache[key] = resolved
        return self._campaign_cache[key]

    # ---------------------------------------------------
    # DELEGATED PUBLIC API
    # ---------------------------------------------------

    def execute(self, query: str, params: Sequence[Any] = ()) -> int | None:
        return self.executor.execute(query, params)

    def execute_many(self, query: str, params_list: Sequence[Sequence[Any]]) -> None:
        return self.executor.execute_many(query, params_list)

    def fetch_one(self, query: str, params: Sequence[Any] = ()) -> Any:
        return self.executor.fetch_one(query, params)

    def fetch_all(self, query: str, params: Sequence[Any] = ()) -> list[Any]:
        return self.executor.fetch_all(query, params)

    def close(self) -> None:
        self.connection_manager.close()

    def db_conn(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """Context manager for transaction-safe connection access (Bug 6)."""
        return self.connection_manager.db_conn()

    def wal_checkpoint(self) -> None:
        """Run WAL checkpoint (TRUNCATE) — call between folders (Bug 6)."""
        self.connection_manager.wal_checkpoint()

    def close_all(self) -> None:
        """Close every tracked connection across all threads (Bug 9)."""
        self.connection_manager.close_all()
