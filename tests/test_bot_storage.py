"""Use an isolated schema and a disposable PostgreSQL instance only."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg2
from psycopg2.extensions import make_dsn, TRANSACTION_STATUS_IDLE

from bot_storage import Database, Members
import mail_analytics


@unittest.skipUnless(os.environ.get("DATABASE_URL"), "requires disposable PostgreSQL")
class StorageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = "storage_" + uuid4().hex
        cls.admin = psycopg2.connect(os.environ["DATABASE_URL"])
        cls.admin.autocommit = True
        with cls.admin.cursor() as cur:
            cur.execute("CREATE SCHEMA " + cls.schema)
        cls.dsn = make_dsn(os.environ["DATABASE_URL"], options="-c search_path=" + cls.schema)
        cls.db = Database(cls.dsn, capacity=3)
        with cls.execute() as cur:
            cur.execute("""
                CREATE TABLE bot_users(telegram_id bigint PRIMARY KEY, language text,
                    first_name text, last_name text, username text, emails jsonb DEFAULT '[]');
                INSERT INTO bot_users(telegram_id,first_name,username,emails)
                SELECT i, 'member '||i, 'name_'||i,
                    CASE WHEN i%2=0 THEN jsonb_build_array(
                        jsonb_build_object('address', i||'@example.invalid','token','fake'))
                        ELSE '[]'::jsonb END
                FROM generate_series(1,405) AS i
            """)
        assert mail_analytics.initialize(cls.db.acquire)

    @classmethod
    @contextmanager
    def execute(cls):
        conn = cls.db.dedicated()
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                yield cur
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.db.shutdown()
        with cls.admin.cursor() as cur:
            cur.execute("DROP SCHEMA " + cls.schema + " CASCADE")
        cls.admin.close()

    def setUp(self):
        self.members = Members(self.db.acquire, dict, capacity=4, ttl=300)

    def test_idle_rollback_reuse_and_discard(self):
        first = self.db.acquire()
        pid = first.get_backend_pid()
        with self.assertRaises(psycopg2.Error):
            with first.cursor() as cur:
                cur.execute("SELECT 1/0")
        first.close()
        first.close()
        second = self.db.acquire()
        self.assertEqual(second.get_backend_pid(), pid)
        self.assertEqual(second.get_transaction_status(), TRANSACTION_STATUS_IDLE)
        second.conn.close()
        second.close()
        third = self.db.acquire()
        self.assertNotEqual(third.get_backend_pid(), pid)
        third.close()

    def test_concurrent_queries(self):
        def query(n):
            conn = self.db.acquire()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT %s, pg_sleep(0.002)", (n,))
                    return cur.fetchone()[0]
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=12) as executor:
            self.assertEqual(list(executor.map(query, range(60))), list(range(60)))

    def test_cache_limit_expiry_and_copy(self):
        users = self.members
        self.assertFalse(users.cache)
        for i in range(1, 21):
            self.assertEqual(users.get(i)["username"], f"name_{i}")
        self.assertEqual(len(users.cache), 4)
        users.get(20)["emails"].clear()
        self.assertEqual(len(users.get(20)["emails"]), 1)
        users.ttl = 0
        self.assertIsNone(users.get(9999))
        self.assertFalse(users.cache)
        self.assertTrue(users.get_or_create(2)["emails"])

    def test_pages_search_and_broadcast_do_not_fill_cache(self):
        users = self.members
        self.assertEqual(users.counts(), (405, 202, 202))
        rows, page, pages, total = users.page(100, 10, "active")
        self.assertEqual((len(rows), page, pages, total), (2, 20, 21, 202))
        self.assertEqual(users.page(0, 10, "top")[0][0][1]["email_count"], 1)
        self.assertEqual(users.search("name_405")[0][0], "405")
        self.assertFalse(users.search("%"))
        self.assertEqual(list(users.recipients()), list(range(1, 406)))
        self.assertEqual(list(users.recipients(True)), list(range(2, 406, 2)))
        self.assertFalse(users.cache)

    def test_scan_includes_uncached_and_releases_session_lock(self):
        state = {}
        fetch = Mock(return_value=[])
        with patch.object(mail_analytics, "POLL_PAUSE_SECONDS", 0):
            asyncio.run(mail_analytics.scan_once(self.db.acquire, self.members, fetch,
                                                 state, self.db.dedicated))
        self.assertEqual(state["ok"], 202)
        self.assertEqual({c.args[0] for c in fetch.call_args_list}, set(range(2, 406, 2)))
        self.assertLessEqual(len(self.members.cache), 4)
        with self.execute() as cur:
            cur.execute("SELECT pg_try_advisory_lock(81722, 2026)")
            self.assertTrue(cur.fetchone()[0])

    def test_database_failure_never_creates_empty_member(self):
        members = Members(lambda: None, dict)
        with self.assertRaises(psycopg2.OperationalError):
            members.get_or_create(2)
        self.assertFalse(members.cache)
