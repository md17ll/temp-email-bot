"""Private, metadata-only mail.tm analytics for the Telegram bot.

Keep message bodies, subjects, credentials, and one-time codes out of this index.
Only a hash of each previously observed message survives mail.tm deletion.
"""
import asyncio
import hashlib
import re
from collections import Counter
from datetime import datetime, timezone

from psycopg2.extras import Json, RealDictCursor, execute_values

PAGE_SIZE = 8
POLL_PAUSE_SECONDS = 3
ACTIVE_HOURS = 12
DORMANT_DAYS = 3
DUE_BATCH_SIZE = 50
GLOBAL_429_PAUSE_SECONDS = 120
MANUAL_SCAN_COOLDOWN_MINUTES = 20

SERVICE_LABELS = {
    "facebook": "📘 فيسبوك",
    "instagram": "📸 إنستغرام",
    "google": "🔵 Google",
    "tiktok": "🎵 TikTok",
    "microsoft": "🪟 Microsoft",
    "telegram": "✈️ Telegram",
    "amazon": "📦 Amazon",
    "apple": "🍎 Apple",
    "discord": "🎮 Discord",
    "x": "𝕏",
    "غير معروف": "📨 غير معروف",
}
SERVICE_DOMAINS = {
    "facebook": ("facebookmail.com", "facebook.com", "fb.com"),
    "instagram": ("instagram.com",),
    "google": ("google.com", "googlemail.com"),
    "tiktok": ("tiktok.com",),
    "microsoft": ("microsoft.com", "accountprotection.microsoft.com", "outlook.com"),
    "telegram": ("telegram.org",),
    "amazon": ("amazon.com",),
    "apple": ("apple.com",),
    "discord": ("discord.com", "discordapp.com"),
    "x": ("x.com", "twitter.com"),
}


def _digest(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def service_code(value):
    return _digest(value)[:12]


def email_code(value):
    return _digest(str(value).strip().lower())[:16]


def display_service(value):
    return SERVICE_LABELS.get(value, "✉️ " + str(value))


def classify_sender(address):
    """Identify known official sender domains, otherwise group by sender domain."""
    sender = str(address or "").strip().lower()
    host = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    host = host.strip(".")
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
        return "غير معروف"
    for name, domains in SERVICE_DOMAINS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return name
    return host[:120]


def parse_received_at(raw):
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def initialize(connect):
    """Create only new analytics tables; do not alter existing bot tables."""
    conn = connect()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_live (
                    id BIGSERIAL PRIMARY KEY,
                    email_address TEXT NOT NULL,
                    email_code CHAR(16) NOT NULL,
                    owner_id BIGINT NOT NULL,
                    message_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    received_at TIMESTAMPTZ NOT NULL,
                    UNIQUE (email_address, message_id)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS mail_analytics_live_service_idx
                ON mail_analytics_live (service, email_code, received_at DESC)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_seen (
                    fingerprint CHAR(64) PRIMARY KEY
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_totals (
                    service TEXT PRIMARY KEY,
                    received_total BIGINT NOT NULL DEFAULT 0
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_daily (
                    event_date DATE NOT NULL,
                    service TEXT NOT NULL,
                    received_total BIGINT NOT NULL DEFAULT 0,
                    PRIMARY KEY (event_date, service)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_scans (
                    email_address TEXT PRIMARY KEY,
                    scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_schedule (
                    email_address TEXT PRIMARY KEY,
                    owner_id BIGINT NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'new',
                    last_checked_at TIMESTAMPTZ,
                    next_check_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_error TEXT,
                    failures INTEGER NOT NULL DEFAULT 0
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS mail_analytics_schedule_due_idx
                ON mail_analytics_schedule(next_check_at, state)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS mail_analytics_control (
                    name TEXT PRIMARY KEY,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("ALTER TABLE mail_analytics_control ADD COLUMN IF NOT EXISTS summary JSONB")
            # Reuse successful scans from before the scheduler existed. A
            # redeploy must not recheck thousands of already scanned boxes.
            cur.execute("""
                INSERT INTO mail_analytics_schedule (
                    email_address, owner_id, state, last_checked_at, next_check_at
                )
                SELECT scanned.email_address, 0,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM mail_analytics_live live
                           WHERE live.email_address = scanned.email_address
                       ) THEN 'active' ELSE 'empty' END,
                       scanned.scanned_at,
                       scanned.scanned_at + CASE WHEN EXISTS (
                           SELECT 1 FROM mail_analytics_live live
                           WHERE live.email_address = scanned.email_address
                       ) THEN INTERVAL '12 hours' ELSE INTERVAL '3 days' END
                FROM mail_analytics_scans scanned
                ON CONFLICT (email_address) DO NOTHING
            """)
        conn.commit()
        return True
    except Exception as error:
        conn.rollback()
        print(f"⚠️ تعذر تجهيز إحصائيات البريد: {error}")
        return False
    finally:
        conn.close()


def save_mailbox_snapshot(connect, owner_id, address, messages, complete=True):
    """Commit a complete, successful mail.tm snapshot as a single transaction.

    Deleted messages lose all metadata here; cumulative counters and opaque
    fingerprints remain to avoid counting a previously seen message twice.
    """
    address = str(address or "").strip().lower()
    if not address or not isinstance(messages, list):
        return False
    conn = connect()
    if not conn:
        return False
    try:
        new_counts = Counter()
        new_daily = Counter()
        visible_ids = []
        unique_messages = set()
        with conn.cursor() as cur:
            if messages:
                cur.execute(
                    "SELECT message_id FROM mail_analytics_live "
                    "WHERE email_address=%s AND owner_id=%s",
                    (address, int(owner_id)),
                )
                already_live = {row[0] for row in cur.fetchall()}
            else:
                # Empty boxes are the overwhelming majority. No SELECT is needed.
                already_live = set()
            for item in messages:
                if not isinstance(item, dict) or item.get("isDeleted") is True:
                    continue
                message_id = str(item.get("id") or "").strip()
                if not message_id or message_id in unique_messages:
                    continue
                unique_messages.add(message_id)
                visible_ids.append(message_id)
                # Unchanged messages need no writes and no further mail.tm requests.
                if message_id in already_live:
                    continue
                sender_data = item.get("from") or {}
                sender = str(sender_data.get("address") or "") if isinstance(sender_data, dict) else ""
                sender = sender[:320]
                service = classify_sender(sender)
                received = parse_received_at(item.get("createdAt"))
                fingerprint = _digest(address + "\0" + message_id)
                cur.execute(
                    "INSERT INTO mail_analytics_seen (fingerprint) VALUES (%s) "
                    "ON CONFLICT DO NOTHING RETURNING fingerprint",
                    (fingerprint,),
                )
                if cur.fetchone():
                    new_counts[service] += 1
                    new_daily[(received.date(), service)] += 1

                cur.execute("""
                    INSERT INTO mail_analytics_live
                        (email_address, email_code, owner_id, message_id, service, sender, received_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (email_address, message_id) DO UPDATE SET
                        owner_id = EXCLUDED.owner_id,
                        service = EXCLUDED.service,
                        sender = EXCLUDED.sender,
                        received_at = EXCLUDED.received_at
                """, (address, email_code(address), int(owner_id), message_id,
                      service, sender, received))
            if complete:
                cur.execute("""
                    DELETE FROM mail_analytics_live
                    WHERE email_address = %s AND NOT (message_id = ANY(%s))
                """, (address, visible_ids))
            for service, count in new_counts.items():
                cur.execute("""
                    INSERT INTO mail_analytics_totals (service, received_total)
                    VALUES (%s, %s)
                    ON CONFLICT (service) DO UPDATE SET
                        received_total = mail_analytics_totals.received_total + EXCLUDED.received_total
                """, (service, count))
            for (day, service), count in new_daily.items():
                cur.execute("""
                    INSERT INTO mail_analytics_daily (event_date, service, received_total)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (event_date, service) DO UPDATE SET
                        received_total = mail_analytics_daily.received_total + EXCLUDED.received_total
                """, (day, service, count))
            if complete:
                cur.execute("""
                    INSERT INTO mail_analytics_scans (email_address, scanned_at)
                    VALUES (%s, NOW())
                    ON CONFLICT(email_address) DO UPDATE SET scanned_at = NOW()
                """, (address,))
            if complete:
                # The transaction has already reconciled exactly these IDs.
                has_messages = bool(visible_ids)
                has_complete_scan = True
            else:
                # A partial manual inbox view may show just its first page.
                # Never delete other messages or mark a first scan complete.
                cur.execute("""
                    SELECT EXISTS(
                        SELECT 1 FROM mail_analytics_live WHERE email_address=%s
                    ), EXISTS(
                        SELECT 1 FROM mail_analytics_scans WHERE email_address=%s
                    )
                """, (address, address))
                has_messages, has_complete_scan = map(bool, cur.fetchone())
            interval = (
                "0 minutes" if not has_complete_scan else
                "12 hours" if has_messages else "3 days"
            )
            state = "active" if has_messages else "empty"
            cur.execute("""
                INSERT INTO mail_analytics_schedule
                    (email_address, owner_id, state, last_checked_at,
                     next_check_at, last_error, failures)
                VALUES (%s, %s, %s, NOW(), NOW() + %s::interval, NULL, 0)
                ON CONFLICT(email_address) DO UPDATE SET
                    owner_id=EXCLUDED.owner_id,
                    state=EXCLUDED.state,
                    last_checked_at=EXCLUDED.last_checked_at,
                    next_check_at=EXCLUDED.next_check_at,
                    last_error=NULL,
                    failures=0
            """, (address, int(owner_id), state, interval))
        conn.commit()
        return True
    except Exception as error:
        conn.rollback()
        print(f"⚠️ تعذر مزامنة فهرس البريد {address}: {error}")
        return False
    finally:
        conn.close()


def purge_removed_emails(connect, addresses):
    """Remove live metadata for emails no longer owned by bot users."""
    active = sorted({str(address).lower() for address in addresses if address})
    if not active:
        return False  # Never mass-delete on a failed/empty user-data load.
    conn = connect()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM mail_analytics_live WHERE NOT (email_address = ANY(%s))",
                (active,),
            )
            cur.execute(
                "DELETE FROM mail_analytics_scans WHERE NOT (email_address = ANY(%s))",
                (active,),
            )
            cur.execute(
                "DELETE FROM mail_analytics_schedule WHERE NOT (email_address = ANY(%s))",
                (active,),
            )
        conn.commit()
        return True
    except Exception as error:
        conn.rollback()
        print(f"⚠️ تعذر تنظيف بيانات البريد المحذوف: {error}")
        return False
    finally:
        conn.close()


def read_overview(connect):
    conn = connect()
    if not conn:
        return None
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT (SELECT COALESCE(SUM(received_total), 0) FROM mail_analytics_totals) AS lifetime,
                       (SELECT COUNT(*) FROM mail_analytics_live) AS available,
                       (SELECT COUNT(DISTINCT email_address) FROM mail_analytics_live) AS inboxes,
                       (SELECT COUNT(DISTINCT owner_id) FROM mail_analytics_live) AS members,
                       (SELECT COALESCE(SUM(received_total), 0)
                        FROM mail_analytics_daily
                        WHERE event_date = CURRENT_DATE) AS today,
                       (SELECT MAX(scanned_at) FROM mail_analytics_scans) AS last_scan
            """)
            result = dict(cur.fetchone())
            cur.execute("SELECT updated_at, summary FROM mail_analytics_control "
                        "WHERE name='manual_completed'")
            completed = cur.fetchone()
            result["completed"] = completed and completed["updated_at"]
            result["summary"] = (completed and completed["summary"]) or {}
            cur.execute("SELECT state, COUNT(*) AS n FROM mail_analytics_schedule GROUP BY state")
            result["categories"] = {r["state"]: int(r["n"]) for r in cur.fetchall()}
            cur.execute("SELECT service, received_total FROM mail_analytics_totals")
            totals = {x["service"]: int(x["received_total"]) for x in cur.fetchall()}
            cur.execute("""
                SELECT service, COUNT(*) AS present
                FROM mail_analytics_live GROUP BY service
            """)
            available = {x["service"]: int(x["present"]) for x in cur.fetchall()}
        result["services"] = [
            {"service": key, "code": service_code(key),
             "label": display_service(key), "available": available.get(key, 0),
             "total": totals.get(key, 0)}
            for key in sorted(set(totals) | set(available),
                              key=lambda name: (-available.get(name, 0), name))
        ]
        return result
    except Exception as error:
        print(f"⚠️ تعذر قراءة إحصائيات البريد: {error}")
        return None
    finally:
        conn.close()


def read_service_email_groups(connect, service, page):
    conn = connect()
    if not conn:
        return [], 0
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT email_address, email_code, owner_id, COUNT(*) AS quantity
                FROM mail_analytics_live WHERE service = %s
                GROUP BY email_address, email_code, owner_id
                ORDER BY quantity DESC, email_address
            """, (service,))
            result = [dict(x) for x in cur.fetchall()]
        page = max(0, int(page))
        return result[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], len(result)
    except Exception as error:
        print(f"⚠️ تعذر قراءة إيميلات الخدمة: {error}")
        return [], 0
    finally:
        conn.close()


def read_service_email_messages(connect, service, code, page):
    conn = connect()
    if not conn:
        return [], 0
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, email_address, owner_id, sender, received_at
                FROM mail_analytics_live
                WHERE service = %s AND email_code = %s
                ORDER BY received_at DESC, id DESC
            """, (service, code))
            result = [dict(x) for x in cur.fetchall()]
        page = max(0, int(page))
        return result[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], len(result)
    except Exception as error:
        print(f"⚠️ تعذر قراءة رسائل الخدمة: {error}")
        return [], 0
    finally:
        conn.close()


def get_live_message(connect, row_id):
    conn = connect()
    if not conn:
        return None
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, email_address, email_code, owner_id, message_id, service
                FROM mail_analytics_live WHERE id=%s
            """, (int(row_id),))
            result = cur.fetchone()
            return dict(result) if result else None
    except Exception as error:
        print(f"⚠️ تعذر قراءة الرسالة: {error}")
        return None
    finally:
        conn.close()




def sync_schedule(connect, mailbox_owners):
    """Add newly created mailboxes without resetting any existing due dates.

    Deleting a member email also removes live metadata and its scheduled scan;
    aggregate historical totals remain untouched.
    """
    pairs = sorted({
        (str(address).strip().lower(), int(owner_id))
        for address, owner_id in mailbox_owners if address
    })
    if not pairs:
        return False  # Fail safe if the member database could not be read.
    addresses = [address for address, _ in pairs]
    conn = connect()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO mail_analytics_schedule(email_address, owner_id)
                VALUES %s
                ON CONFLICT(email_address) DO UPDATE
                    SET owner_id=EXCLUDED.owner_id
                WHERE mail_analytics_schedule.owner_id IS DISTINCT FROM EXCLUDED.owner_id
            """, pairs, page_size=300)
            cur.execute(
                "DELETE FROM mail_analytics_live WHERE NOT (email_address = ANY(%s))",
                (addresses,),
            )
            cur.execute(
                "DELETE FROM mail_analytics_scans WHERE NOT (email_address = ANY(%s))",
                (addresses,),
            )
            cur.execute(
                "DELETE FROM mail_analytics_schedule WHERE NOT (email_address = ANY(%s))",
                (addresses,),
            )
        conn.commit()
        return True
    except Exception as error:
        conn.rollback()
        print(f"⚠️ تعذر تحديث جدول المراقبة: {error}")
        return False
    finally:
        conn.close()


def scheduled_work(connect):
    """Fetch a small due batch and category counts; one connection per wake."""
    conn = connect()
    if not conn:
        return None
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT state, COUNT(*) AS total
                FROM mail_analytics_schedule GROUP BY state
            """)
            categories = {row["state"]: int(row["total"]) for row in cur.fetchall()}
            cur.execute("""
                SELECT COUNT(*) AS total FROM mail_analytics_schedule
                WHERE next_check_at <= NOW()
            """)
            due_count = int(cur.fetchone()["total"])
            cur.execute("""
                SELECT email_address, owner_id, state FROM mail_analytics_schedule
                WHERE next_check_at <= NOW()
                ORDER BY CASE WHEN state = 'new' THEN 0
                              WHEN state = 'active' THEN 1 ELSE 2 END,
                         next_check_at, email_address
                LIMIT %s
            """, (DUE_BATCH_SIZE,))
            rows = [dict(row) for row in cur.fetchall()]
            cur.execute("""
                SELECT MIN(next_check_at) AS next_check FROM mail_analytics_schedule
                WHERE next_check_at > NOW()
            """)
            next_check = cur.fetchone()["next_check"]
        return {
            "rows": rows, "due_count": due_count, "categories": categories,
            "next_check": next_check,
        }
    except Exception as error:
        print(f"⚠️ تعذر قراءة جدول المراقبة: {error}")
        return None
    finally:
        conn.close()


def defer_failed_mailbox(connect, owner_id, address, error_code):
    """Persist failure backoff; never delete snapshots on a mail.tm failure."""
    address = str(address or "").strip().lower()
    error_code = str(error_code or "unknown")[:80]
    if not address:
        return False
    conn = connect()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT failures FROM mail_analytics_schedule "
                "WHERE email_address=%s FOR UPDATE", (address,)
            )
            prior = cur.fetchone()
            failures = min(30, (int(prior[0]) if prior else 0) + 1)
            if error_code in ("http_429", "rate_limited"):
                minutes = min(360, 15 * (2 ** min(failures - 1, 5)))
            elif error_code in ("token_invalid", "email_missing"):
                minutes = DORMANT_DAYS * 24 * 60
            else:
                minutes = 12 * 60
            cur.execute("""
                INSERT INTO mail_analytics_schedule
                    (email_address, owner_id, state, next_check_at, last_error, failures)
                VALUES (%s, %s, 'error', NOW() + (%s * INTERVAL '1 minute'), %s, %s)
                ON CONFLICT(email_address) DO UPDATE SET
                    owner_id=EXCLUDED.owner_id,
                    state='error',
                    next_check_at=EXCLUDED.next_check_at,
                    last_error=EXCLUDED.last_error,
                    failures=EXCLUDED.failures
            """, (address, int(owner_id), minutes, error_code, failures))
        conn.commit()
        return True
    except Exception as error:
        conn.rollback()
        print(f"⚠️ تعذر حفظ تأجيل فحص البريد: {error}")
        return False
    finally:
        conn.close()


def _acquire_scan(connect):
    """Hold a session lock across the pass, without an idle transaction."""
    conn = connect()
    if not conn:
        return None, "تعذر الاتصال بقاعدة البيانات"
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(81722, 2026)")
            if not cur.fetchone()[0]:
                conn.close()
                return None, "يوجد فحص جارٍ بالفعل"
            cur.execute("""
                INSERT INTO mail_analytics_control AS c(name, updated_at)
                VALUES ('manual_full_scan', NOW())
                ON CONFLICT(name) DO UPDATE SET updated_at=NOW()
                WHERE c.updated_at <= NOW() - %s * INTERVAL '1 minute'
                RETURNING updated_at
            """, (MANUAL_SCAN_COOLDOWN_MINUTES,))
            if cur.fetchone() is None:
                conn.close()
                return None, f"انتظر {MANUAL_SCAN_COOLDOWN_MINUTES} دقيقة بين طلبات الفحص"
        return conn, None
    except Exception:
        conn.close()
        raise


def _save_completion(conn, status):
    keys = ("cycle", "processed", "total", "ok", "failed", "empty",
            "with_messages", "messages_found", "errors", "skipped")
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO mail_analytics_control(name, updated_at, summary)
            VALUES ('manual_completed', NOW(), %s)
            ON CONFLICT(name) DO UPDATE SET updated_at=NOW(), summary=EXCLUDED.summary
        """, (Json({key: status[key] for key in keys}),))


async def scan_once(connect, user_database, fetch_all, status):
    """Only invoked by the admin button. Freeze the address list for one pass."""
    if status.get("wave_active"):
        return
    status["wave_active"] = True
    lock = None
    try:
        targets = {}
        for uid, member in list(user_database.items()):
            for record in list(member.get("emails") or []):
                address = str(record.get("address") or "").strip().lower()
                if address:
                    targets[address] = int(uid)
        if not targets:
            status["state"] = "لا توجد إيميلات محفوظة للفحص"
            return
        lock, reason = await asyncio.to_thread(_acquire_scan, connect)
        if not lock:
            status["state"] = reason
            return
        status.update(state="جاري الفحص اليدوي", cycle=status.get("cycle", 0) + 1,
                      total=len(targets), processed=0, ok=0, failed=0, skipped=0,
                      empty=0, with_messages=0, messages_found=0, errors={}, examples=[])
        for address, uid in targets.items():
            def current_index():
                records = user_database.get(str(uid), {}).get("emails") or []
                return next((i for i, item in enumerate(records)
                             if str(item.get("address") or "").strip().lower() == address), None)

            index = current_index()
            if index is None:
                status["skipped"] += 1
                status["processed"] += 1
                continue
            try:
                result = await asyncio.to_thread(fetch_all, uid, index, address)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(f"⚠️ خطأ فحص البريد للعضو {uid}: {type(error).__name__}")
                result = {"messages": None, "error": "unexpected_error"}

            if current_index() is None:
                status["skipped"] += 1
                status["processed"] += 1
                continue
            if isinstance(result, dict):
                messages = result.get("messages")
                error_code = str(result.get("error") or "mailbox_error")
            else:
                messages = result
                error_code = "mailbox_error"

            if isinstance(messages, list):
                saved = await asyncio.to_thread(
                    save_mailbox_snapshot, connect, uid, address, messages
                )
                if saved:
                    status["ok"] += 1
                    status["messages_found"] += len(messages)
                    if messages:
                        status["with_messages"] += 1
                    else:
                        status["empty"] += 1
                else:
                    messages = None
                    error_code = "database_error"

            if not isinstance(messages, list):
                await asyncio.to_thread(
                    defer_failed_mailbox, connect, uid, address, error_code
                )
                status["failed"] += 1
                errors = status["errors"]
                errors[error_code] = int(errors.get(error_code, 0)) + 1
                if len(status["examples"]) < 8:
                    status["examples"].append({
                        "owner_id": uid, "email": address,
                        "error": error_code,
                    })
            status["processed"] += 1
            if status["processed"] < len(targets):
                await asyncio.sleep(POLL_PAUSE_SECONDS)
                if error_code in ("http_429", "rate_limited"):
                    status["state"] = "تهدئة ضغط mail.tm"
                    await asyncio.sleep(GLOBAL_429_PAUSE_SECONDS)
                    status["state"] = "جاري الفحص اليدوي"
        await asyncio.to_thread(_save_completion, lock, status)
        status["state"] = "اكتمل الفحص اليدوي"
    except asyncio.CancelledError:
        status["state"] = "توقف الفحص"
        raise
    except Exception as error:
        status["state"] = "تعثر الفحص اليدوي"
        print(f"⚠️ تعثر الفحص اليدوي: {type(error).__name__}")
    finally:
        status["wave_active"] = False
        if lock is not None:
            lock.close()
