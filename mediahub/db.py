import sqlite3
from pathlib import Path

from .config import settings


def connect():
    db_file = Path(settings.database_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            module TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            source_url TEXT,
            category TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            published_at TEXT,
            ai_status TEXT NOT NULL DEFAULT 'unknown',
            photo_file_id TEXT,
            photo_path TEXT,
            video_file_id TEXT,
            video_path TEXT,
            moderation_status TEXT NOT NULL DEFAULT 'unchecked',
            moderation_reason TEXT,
            moderation_checked_at TEXT,
            content_fingerprint TEXT,
            is_ad INTEGER NOT NULL DEFAULT 0,
            ad_reason TEXT,
            ad_source TEXT,
            ad_checked_at TEXT,
            quality_score REAL,
            quality_reason TEXT,
            quality_scored_at TEXT,
            autopublish_checked_at TEXT
        )""")

        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(drafts)").fetchall()
        }
        migrations = {
            "ai_status": "TEXT NOT NULL DEFAULT 'unknown'",
            "photo_file_id": "TEXT",
            "photo_path": "TEXT",
            "video_file_id": "TEXT",
            "video_path": "TEXT",
            "moderation_status": "TEXT NOT NULL DEFAULT 'unchecked'",
            "moderation_reason": "TEXT",
            "moderation_checked_at": "TEXT",
            "content_fingerprint": "TEXT",
            "is_ad": "INTEGER NOT NULL DEFAULT 0",
            "ad_reason": "TEXT",
            "ad_source": "TEXT",
            "ad_checked_at": "TEXT",
            "quality_score": "REAL",
            "quality_reason": "TEXT",
            "quality_scored_at": "TEXT",
            "autopublish_checked_at": "TEXT",
        }
        for name, definition in migrations.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE drafts ADD COLUMN {name} {definition}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_drafts_fingerprint_created "
            "ON drafts(content_fingerprint, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_drafts_status_created "
            "ON drafts(status, created_at)"
        )

        conn.execute("""CREATE TABLE IF NOT EXISTS seen_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")

        conn.execute("""CREATE TABLE IF NOT EXISTS seen_fingerprints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT UNIQUE NOT NULL,
            sample_title TEXT,
            seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")

        conn.execute("""CREATE TABLE IF NOT EXISTS autopublish_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id INTEGER,
            decision TEXT NOT NULL,
            reason TEXT,
            confidence REAL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")

        conn.execute("""CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )""")


def add_draft(
    module,
    title,
    body,
    source_url="",
    category="",
    ai_status="unknown",
    content_fingerprint=None,
    photo_path=None,
    video_path=None,
):
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO drafts
            (module, title, body, source_url, category, ai_status,
             content_fingerprint, photo_path, video_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                module, title, body, source_url, category, ai_status,
                content_fingerprint, photo_path, video_path,
            ),
        )
        return cur.lastrowid


def list_pending(limit=10):
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM drafts
            WHERE status='pending'
            ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()


def get_queue_summary():
    with connect() as conn:
        row = conn.execute("""
            SELECT
                COUNT(*) AS total_drafts,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                SUM(CASE WHEN status = 'pending' AND moderation_status = 'green' THEN 1 ELSE 0 END) AS checked_green_count,
                SUM(CASE WHEN status = 'pending' AND moderation_status = 'yellow' THEN 1 ELSE 0 END) AS pending_yellow_count,
                SUM(CASE WHEN status = 'pending' AND moderation_status IN ('unchecked', 'error', 'red') THEN 1 ELSE 0 END) AS needs_check_count,
                SUM(CASE WHEN status = 'published' THEN 1 ELSE 0 END) AS published_count,
                SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected_count
            FROM drafts
        """).fetchone()

        return {
            "total_drafts": row["total_drafts"] or 0,
            "pending": row["pending_count"] or 0,
            "checked_green": row["checked_green_count"] or 0,
            "pending_yellow": row["pending_yellow_count"] or 0,
            "needs_check": row["needs_check_count"] or 0,
            "published": row["published_count"] or 0,
            "rejected": row["rejected_count"] or 0,
        }


def get_daily_stats(days_back=0):
    offset_days = max(0, int(days_back))
    modifier = f"-{offset_days} days"
    with connect() as conn:
        date_row = conn.execute(
            "SELECT date('now', ?) AS target_date", (modifier,)
        ).fetchone()
        target_date = date_row["target_date"]

        created_row = conn.execute(
            """
            SELECT
                COUNT(*) AS processed_total,
                SUM(CASE WHEN ai_status = 'gemini' THEN 1 ELSE 0 END) AS ai_gemini,
                SUM(CASE WHEN ai_status = 'manual' THEN 1 ELSE 0 END) AS ai_manual,
                SUM(CASE WHEN moderation_status = 'green' THEN 1 ELSE 0 END) AS mod_green,
                SUM(CASE WHEN moderation_status = 'yellow' THEN 1 ELSE 0 END) AS mod_yellow,
                SUM(CASE WHEN moderation_status = 'red' THEN 1 ELSE 0 END) AS mod_red
            FROM drafts
            WHERE date(created_at) = ?
            """,
            (target_date,),
        ).fetchone()

        published_count = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM drafts
            WHERE status = 'published'
              AND date(COALESCE(published_at, created_at)) = ?
            """,
            (target_date,),
        ).fetchone()["cnt"]

        rejected_count = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM drafts
            WHERE status = 'rejected'
              AND date(created_at) = ?
            """,
            (target_date,),
        ).fetchone()["cnt"]

        pending_created_today = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM drafts
            WHERE status = 'pending'
              AND date(created_at) = ?
            """,
            (target_date,),
        ).fetchone()["cnt"]

        return {
            "date": target_date,
            "processed": created_row["processed_total"] or 0,
            "published": published_count or 0,
            "rejected": rejected_count or 0,
            "pending_today": pending_created_today or 0,
            "ai_gemini": created_row["ai_gemini"] or 0,
            "ai_manual": created_row["ai_manual"] or 0,
            "mod_green": created_row["mod_green"] or 0,
            "mod_yellow": created_row["mod_yellow"] or 0,
            "mod_red": created_row["mod_red"] or 0,
        }


def latest_draft_id():
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS last_id FROM drafts"
        ).fetchone()
        return row["last_id"]


def list_drafts_after(draft_id):
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM drafts
            WHERE id > ? AND status='pending'
            ORDER BY id ASC""",
            (draft_id,),
        ).fetchall()


def list_recent_processed(limit=20):
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM drafts
            WHERE status IN ('published', 'rejected')
            ORDER BY COALESCE(published_at, created_at) DESC, id DESC
            LIMIT ?""",
            (limit,),
        ).fetchall()


def get_draft(draft_id):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM drafts WHERE id=?", (draft_id,)
        ).fetchone()


def update_draft_fields(draft_id, title, body, source_url=""):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET title=?, body=?, source_url=?, moderation_status='unchecked',
                moderation_reason=NULL, moderation_checked_at=NULL,
                autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (title, body, source_url, draft_id),
        )
        return cur.rowcount > 0


def update_draft(draft_id, title, body):
    item = get_draft(draft_id)
    current_source = item["source_url"] if item else ""
    return update_draft_fields(draft_id, title, body, current_source)


def set_ai_status(draft_id, ai_status):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET ai_status=?, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (ai_status, draft_id),
        )
        return cur.rowcount > 0


def set_draft_photo(draft_id, photo_file_id):
    item = get_draft(draft_id)
    if not item or item["status"] != "pending":
        return False
    old_video_path = item["video_path"]

    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET photo_file_id=?, photo_path=NULL,
                video_file_id=NULL, video_path=NULL,
                moderation_status='unchecked', moderation_reason=NULL,
                moderation_checked_at=NULL, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (photo_file_id, draft_id),
        )
        changed = cur.rowcount > 0

    if changed and old_video_path:
        Path(old_video_path).unlink(missing_ok=True)
    return changed


def remove_draft_photo(draft_id):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET photo_file_id=NULL, photo_path=NULL,
                moderation_status='unchecked', moderation_reason=NULL,
                moderation_checked_at=NULL, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (draft_id,),
        )
        return cur.rowcount > 0


def set_draft_video(draft_id, video_file_id):
    item = get_draft(draft_id)
    if not item or item["status"] != "pending":
        return False
    old_photo_path = item["photo_path"]

    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET video_file_id=?, video_path=NULL,
                photo_file_id=NULL, photo_path=NULL,
                moderation_status='unchecked', moderation_reason=NULL,
                moderation_checked_at=NULL, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (video_file_id, draft_id),
        )
        changed = cur.rowcount > 0

    if changed and old_photo_path:
        Path(old_photo_path).unlink(missing_ok=True)
    return changed


def remove_draft_video(draft_id):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET video_file_id=NULL, video_path=NULL,
                moderation_status='unchecked', moderation_reason=NULL,
                moderation_checked_at=NULL, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (draft_id,),
        )
        return cur.rowcount > 0


def remove_draft_media(draft_id):
    item = get_draft(draft_id)
    if not item or item["status"] != "pending":
        return False
    photo_path = item["photo_path"]
    video_path = item["video_path"]

    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET photo_file_id=NULL, photo_path=NULL,
                video_file_id=NULL, video_path=NULL,
                moderation_status='unchecked', moderation_reason=NULL,
                moderation_checked_at=NULL, autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (draft_id,),
        )
        changed = cur.rowcount > 0

    if changed:
        for path in (photo_path, video_path):
            if path:
                Path(path).unlink(missing_ok=True)
    return changed


def set_moderation_result(draft_id, status, reason):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET moderation_status=?, moderation_reason=?,
                moderation_checked_at=CURRENT_TIMESTAMP,
                autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (status, reason, draft_id),
        )
        return cur.rowcount > 0


def set_ad_result(draft_id, is_ad, reason, source):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET is_ad=?, ad_reason=?, ad_source=?,
                ad_checked_at=CURRENT_TIMESTAMP,
                autopublish_checked_at=NULL
            WHERE id=?""",
            (1 if is_ad else 0, (reason or "")[:500], source, draft_id),
        )
        return cur.rowcount > 0


def clear_ad_flag(draft_id):
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET is_ad=0, ad_reason='Помечено как «не реклама» вручную',
                ad_source='manual', ad_checked_at=CURRENT_TIMESTAMP,
                autopublish_checked_at=NULL
            WHERE id=? AND status='pending'""",
            (draft_id,),
        )
        return cur.rowcount > 0


def count_pending_ads():
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM drafts WHERE status='pending' AND is_ad=1"
        ).fetchone()
        return row["cnt"] or 0


def set_draft_quality(draft_id, score, reason):
    with connect() as conn:
        conn.execute(
            """UPDATE drafts
            SET quality_score=?, quality_reason=?, quality_scored_at=CURRENT_TIMESTAMP
            WHERE id=?""",
            (score, (reason or "")[:400], draft_id),
        )


def mark_autopublish_checked(draft_id):
    with connect() as conn:
        conn.execute(
            "UPDATE drafts SET autopublish_checked_at=CURRENT_TIMESTAMP WHERE id=?",
            (draft_id,),
        )


def reset_autopublish_checks():
    with connect() as conn:
        cur = conn.execute(
            """UPDATE drafts
            SET autopublish_checked_at=NULL
            WHERE status='pending' AND module='news'"""
        )
        return cur.rowcount


def count_autopublished_since(hours=1):
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS cnt FROM autopublish_log
            WHERE decision='published'
              AND datetime(created_at) >= datetime('now', ?)""",
            (f"-{int(hours)} hours",),
        ).fetchone()
        return row["cnt"] or 0


def count_autopublished_today():
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS cnt FROM autopublish_log
            WHERE decision='published'
              AND date(created_at) = date('now')"""
        ).fetchone()
        return row["cnt"] or 0


def list_autopublish_candidates(limit=10):
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM drafts
            WHERE status='pending'
              AND module='news'
              AND is_ad=0
              AND moderation_status='green'
              AND ai_status='gemini'
              AND autopublish_checked_at IS NULL
            ORDER BY id ASC
            LIMIT ?""",
            (limit,),
        ).fetchall()


def log_autopublish(draft_id, decision, reason, confidence=0.0):
    with connect() as conn:
        conn.execute(
            """INSERT INTO autopublish_log(draft_id, decision, reason, confidence)
            VALUES (?, ?, ?, ?)""",
            (draft_id, decision, (reason or "")[:500], confidence),
        )


def list_autopublish_log(limit=20):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM autopublish_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()


def get_setting(key, default=None):
    with connect() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row and row["value"] is not None else default


def set_setting(key, value):
    with connect() as conn:
        conn.execute(
            """INSERT INTO app_settings(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, value),
        )


def set_status(draft_id, status):
    with connect() as conn:
        if status == "published":
            cur = conn.execute(
                """UPDATE drafts
                SET status=?, published_at=CURRENT_TIMESTAMP
                WHERE id=? AND status='pending'""",
                (status, draft_id),
            )
        else:
            cur = conn.execute(
                "UPDATE drafts SET status=? WHERE id=? AND status='pending'",
                (status, draft_id),
            )
        return cur.rowcount > 0


def url_seen(url):
    with connect() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM seen_items WHERE url=?", (url,)
            ).fetchone()
            is not None
        )


def mark_url_seen(url):
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO seen_items(url) VALUES(?)", (url,)
        )


def fingerprint_seen(fingerprint, hours=48):
    if not fingerprint:
        return False
    with connect() as conn:
        row = conn.execute(
            """SELECT 1 FROM seen_fingerprints
            WHERE fingerprint=?
              AND datetime(seen_at) >= datetime('now', ?)""",
            (fingerprint, f"-{int(hours)} hours"),
        ).fetchone()
        if row is not None:
            return True

        draft_row = conn.execute(
            """SELECT 1 FROM drafts
            WHERE content_fingerprint=?
              AND datetime(created_at) >= datetime('now', ?)""",
            (fingerprint, f"-{int(hours)} hours"),
        ).fetchone()
        return draft_row is not None


def mark_fingerprint_seen(fingerprint, sample_title=""):
    if not fingerprint:
        return
    with connect() as conn:
        conn.execute(
            """INSERT INTO seen_fingerprints(fingerprint, sample_title, seen_at)
            VALUES(?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(fingerprint) DO UPDATE SET
                seen_at=CURRENT_TIMESTAMP,
                sample_title=COALESCE(NULLIF(excluded.sample_title, ''), seen_fingerprints.sample_title)""",
            (fingerprint, sample_title[:250]),
        )
