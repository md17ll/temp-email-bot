"""Bounded PostgreSQL sessions and demand-loaded Telegram members."""
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from functools import wraps

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool


class Lease:
    """Existing helpers call close() in finally. Return the connection once."""
    def __init__(self, pool, conn):
        self.pool = pool
        self.conn = conn

    def __getattr__(self, name):
        if self.conn is None:
            raise psycopg2.InterfaceError("connection already returned")
        return getattr(self.conn, name)

    def close(self):
        conn, self.conn = self.conn, None
        if conn is not None:
            self.pool.release(conn)


class Database:
    def __init__(self, dsn, capacity=6):
        self.dsn = dsn
        self.capacity = capacity
        self.slots = threading.BoundedSemaphore(capacity)
        self.guard = threading.Lock()
        self.pool = None
        self.last_return = {}

    def dedicated(self):
        # Session advisory locks must never return to the shared pool.
        return psycopg2.connect(self.dsn, connect_timeout=5)

    def acquire(self):
        if not self.slots.acquire(timeout=5):
            raise psycopg2.OperationalError("database busy")
        try:
            with self.guard:
                if self.pool is None:
                    self.pool = ThreadedConnectionPool(1, self.capacity, self.dsn,
                                                       connect_timeout=5)
            conn = self.pool.getconn()
            idle_since = self.last_return.pop(id(conn), None)
            try:
                if conn.closed:
                    raise psycopg2.InterfaceError("closed session")
                if idle_since is not None and time.monotonic() - idle_since > 30:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    conn.rollback()
            except psycopg2.Error:
                self.pool.putconn(conn, close=True)
                conn = self.pool.getconn()
            return Lease(self, conn)
        except BaseException:
            self.slots.release()
            raise

    def release(self, conn):
        try:
            try:
                if not conn.closed:
                    conn.rollback()
            except psycopg2.Error:
                conn.close()
            with self.guard:
                if self.pool.closed:
                    conn.close()
                    return
                self.last_return[id(conn)] = time.monotonic()
                self.pool.putconn(conn, close=bool(conn.closed))
                if conn.closed:
                    self.last_return.pop(id(conn), None)
        finally:
            self.slots.release()

    def shutdown(self):
        with self.guard:
            if self.pool and not self.pool.closed:
                self.pool.closeall()
            self.last_return.clear()


class Members:
    def __init__(self, connect, decode, capacity=128, ttl=300):
        self.connect, self.decode = connect, decode
        self.cache = OrderedDict()
        self.capacity, self.ttl = capacity, ttl
        self.lock = threading.RLock()

    @contextmanager
    def cursor(self):
        conn = self.connect()
        if not conn:
            # An unavailable database must never look like a new user.
            raise psycopg2.OperationalError("member database unavailable")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                yield cur
        finally:
            conn.close()

    def _expire(self):
        cutoff = time.monotonic() - self.ttl
        while self.cache and next(iter(self.cache.values()))[0] <= cutoff:
            self.cache.popitem(last=False)

    def remember(self, uid, info):
        with self.lock:
            self._expire()
            self.cache[str(uid)] = (time.monotonic(), deepcopy(info))
            self.cache.move_to_end(str(uid))
            while len(self.cache) > self.capacity:
                self.cache.popitem(last=False)

    def get(self, uid, default=None):
        uid = str(uid)
        with self.lock:
            self._expire()
            if uid in self.cache:
                _, info = self.cache.pop(uid)
                self.cache[uid] = (time.monotonic(), info)
                return deepcopy(info)
            with self.cursor() as cur:
                cur.execute("SELECT first_name, last_name, username, emails "
                            "FROM bot_users WHERE telegram_id=%s", (int(uid),))
                row = cur.fetchone()
            if row is None:
                return default
            info = self.decode(row)
            self.remember(uid, info)
            return info

    def get_or_create(self, uid):
        with self.lock:
            info = self.get(uid)
            if info is not None:
                return info
            with self.cursor() as cur:
                cur.execute("INSERT INTO bot_users(telegram_id,language) VALUES(%s,'ar') "
                            "ON CONFLICT(telegram_id) DO NOTHING", (int(uid),))
                cur.connection.commit()
            return self.get(uid)

    def serialized(self, fn):
        @wraps(fn)
        def run(*args, **kwargs):
            with self.lock:
                return fn(*args, **kwargs)
        return run

    def counts(self):
        with self.cursor() as cur:
            cur.execute("""
                SELECT count(*) AS users, count(*) FILTER (WHERE n>0) AS active,
                       coalesce(sum(n),0) AS emails
                FROM (SELECT jsonb_array_length(emails) AS n FROM bot_users) u
            """)
            row = cur.fetchone()
            return row["users"], row["active"], row["emails"]

    def page(self, requested, size, mode="all"):
        where = "" if mode == "all" else "WHERE jsonb_array_length(emails)>0"
        order = "email_count DESC, telegram_id" if mode == "top" else "telegram_id"
        with self.cursor() as cur:
            cur.execute(f"SELECT count(*) AS n FROM bot_users {where}")
            total = cur.fetchone()["n"]
            pages = max(1, (total + size - 1) // size)
            page = min(max(0, requested), pages - 1)
            cur.execute(f"""
                SELECT telegram_id, first_name, last_name, username,
                       coalesce(jsonb_array_length(emails),0) AS email_count
                FROM bot_users {where} ORDER BY {order} LIMIT %s OFFSET %s
            """, (size, page * size))
            return [(str(r["telegram_id"]), r) for r in cur], page, pages, total

    def search(self, query):
        with self.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, first_name, last_name, username,
                       coalesce(jsonb_array_length(emails),0) AS email_count
                FROM bot_users WHERE strpos(telegram_id::text,%s)>0
                  OR strpos(lower(concat_ws(' ', first_name, last_name)),%s)>0
                  OR strpos(lower(username),%s)>0
                ORDER BY telegram_id LIMIT 10
            """, (query, query, query))
            return [(str(r["telegram_id"]), r) for r in cur]

    def recipients(self, active=False):
        # Release each batch before awaiting any Telegram requests.
        last = None
        while True:
            with self.cursor() as cur:
                cur.execute("""
                    SELECT telegram_id FROM bot_users
                    WHERE (%s IS NULL OR telegram_id>%s)
                      AND (NOT %s OR jsonb_array_length(emails)>0)
                    ORDER BY telegram_id LIMIT 200
                """, (last, last, active))
                batch = [r["telegram_id"] for r in cur]
            yield from batch
            if len(batch) < 200:
                return
            last = batch[-1]

    def scan_targets(self):
        # Only mailbox addresses and owner IDs live for the duration of a scan.
        with self.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, item->>'address' AS address
                FROM bot_users CROSS JOIN LATERAL jsonb_array_elements(emails) item
                WHERE item->>'address' IS NOT NULL
            """)
            return {r["address"].strip().lower(): r["telegram_id"]
                    for r in cur if r["address"].strip()}
