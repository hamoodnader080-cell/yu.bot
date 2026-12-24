import sqlite3
import secrets
import string
import re
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional, Any, Tuple
from contextlib import contextmanager
import config
from config import DATABASE_PATH, DATABASE_URL, MAX_COURSES_PER_USER
from security import seal, unseal, credential_cipher
from data_backup import backup_sqlite, backup_postgres

logger = logging.getLogger(__name__)

# فحص توفر مكتبة PostgreSQL
PSYCOPG2_AVAILABLE = False
try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2 import IntegrityError as PgIntegrityError
    PSYCOPG2_AVAILABLE = True
except ImportError:
    class PgIntegrityError(Exception):
        pass

_USE_POSTGRES: Optional[bool] = None


def is_postgres() -> bool:
    """Never silently switch storage backends when the configured database is unavailable."""
    if DATABASE_URL and not PSYCOPG2_AVAILABLE:
        raise RuntimeError("DATABASE_URL is configured but psycopg2 is not installed.")
    return bool(DATABASE_URL)


@contextmanager
def get_db_cursor():
    """Context manager يوفر مؤشر قاعدة البيانات المناسب (PostgreSQL أو SQLite)"""
    if is_postgres():
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        try:
            yield cursor, True
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()
    else:
        conn = sqlite3.connect(DATABASE_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            yield cursor, False
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()


def _format_sql(sql: str, is_pg: bool) -> str:
    """تحويل المعاملات من ? إلى %s في حال كانت قاعدة البيانات PostgreSQL"""
    if is_pg:
        return sql.replace("?", "%s")
    return sql


def _get_scalar(row: Any) -> Any:
    """استخراج قيمة مفردة بأمان من الصف سواء كان Dict أو sqlite3.Row أو Tuple"""
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    try:
        return row[0]
    except Exception:
        return None


def _sync_seed_data(cursor, is_pg: bool) -> None:
    """Explicit recovery only: insert missing records, never replace live data."""
    seed_file = config.BASE_DIR / "seed_data.json"
    if not seed_file.exists():
        return
    with seed_file.open(encoding="utf-8") as stream:
        data = json.load(stream)
    columns = {
        "activation_keys": ("key_code", "duration_days", "max_courses", "is_used", "used_by_user_id", "used_by_username", "used_by_first_name", "used_at", "expires_at"),
        "activated_users": ("user_id", "username", "first_name", "key_code", "is_active", "max_courses", "activated_at", "expires_at"),
        "tracked_courses": ("user_id", "chat_id", "course_no", "course_name", "section_no", "capacity", "registered", "available_seats", "last_status", "is_active", "notified"),
        "bot_settings": ("setting_key", "setting_val"),
    }
    for table, names in columns.items():
        for record in data.get(table, []):
            fields = [name for name in names if name in record]
            if not fields:
                continue
            sql = "INSERT INTO " + table + " (" + ", ".join(fields) + ") VALUES (" + ", ".join("?" for _ in fields) + ") ON CONFLICT DO NOTHING"
            cursor.execute(_format_sql(sql, is_pg), tuple(record[name] for name in fields))


SIS_SECRET_FIELDS = ("student_password", "session_id", "cookies_json", "report_req_id", "protected_val", "salt_val")
_UNSET = object()


def _decode_account(row) -> Dict[str, Any]:
    account = dict(row)
    for field in SIS_SECRET_FIELDS:
        account[field] = unseal(account.get(field) or "")
    try:
        account["cookies"] = json.loads(account.get("cookies_json") or "{}")
    except (ValueError, TypeError):
        account["cookies"] = {}
    account["major_name"] = account.get("major_name") or "تخصص عام"
    return account


def _migrate_credentials(cursor, is_pg: bool) -> None:
    cursor.execute("SELECT * FROM user_sis_accounts")
    rows = [dict(row) for row in cursor.fetchall()]
    # Validate every existing token first. A missing/wrong key must never erase data.
    for row in rows:
        for field in SIS_SECRET_FIELDS:
            unseal(row.get(field) or "")
    assignments = ", ".join(field + " = ?" for field in SIS_SECRET_FIELDS)
    sql = _format_sql("UPDATE user_sis_accounts SET " + assignments + " WHERE id = ?", is_pg)
    for row in rows:
        values = [seal(row.get(field) or "") for field in SIS_SECRET_FIELDS]
        cursor.execute(sql, (*values, row["id"]))


def _is_expired(value) -> bool:
    if not value:
        return False
    try:
        deadline = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        now = datetime.now(deadline.tzinfo) if deadline.tzinfo else datetime.now()
        return deadline <= now
    except (TypeError, ValueError):
        return True


def _upgrade_postgres_accounts(cursor) -> None:
    """Upgrade the old user_id-primary-key schema without deleting account rows."""
    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'user_sis_accounts'")
    names = {row["column_name"] for row in cursor.fetchall()}
    if "id" not in names:
        cursor.execute("ALTER TABLE user_sis_accounts ADD COLUMN id BIGSERIAL")
    cursor.execute("SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint WHERE conrelid = 'user_sis_accounts'::regclass AND contype = 'p'")
    primary = cursor.fetchone()
    if primary and primary["definition"] != "PRIMARY KEY (id)":
        if primary["definition"] != "PRIMARY KEY (user_id)":
            raise RuntimeError("Unexpected SIS primary key; migration stopped without removing data.")
        quoted = '"' + primary["conname"].replace('"', '""') + '"'
        cursor.execute("ALTER TABLE user_sis_accounts DROP CONSTRAINT " + quoted)
        primary = None
    if not primary:
        cursor.execute("ALTER TABLE user_sis_accounts ADD PRIMARY KEY (id)")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS user_sis_accounts_user_student_unique ON user_sis_accounts (user_id, student_id)")


def init_db() -> None:
    """إنشاء جداول قاعدة البيانات إذا لم تكن موجودة (يدعم SQLite و PostgreSQL)"""
    credential_cipher()
    if not is_postgres():
        backup_sqlite()
    with get_db_cursor() as (cursor, is_pg):
        if is_pg:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("SELECT pg_advisory_xact_lock(76120424)")
            backup_postgres(cursor)
            # جداول PostgreSQL السحابية
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tracked_courses (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    chat_id BIGINT NOT NULL,
                    course_no TEXT NOT NULL,
                    course_name TEXT,
                    section_no TEXT NOT NULL,
                    capacity INTEGER DEFAULT 0,
                    registered INTEGER DEFAULT 0,
                    available_seats INTEGER DEFAULT 0,
                    last_status TEXT DEFAULT 'UNKNOWN',
                    is_active INTEGER DEFAULT 1,
                    notified INTEGER DEFAULT 0,
                    last_alert_msg_id BIGINT DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, course_no, section_no)
                );
            """)

            cursor.execute("ALTER TABLE tracked_courses ADD COLUMN IF NOT EXISTS last_alert_msg_id BIGINT DEFAULT NULL;")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS activation_keys (
                    id SERIAL PRIMARY KEY,
                    key_code TEXT UNIQUE NOT NULL,
                    duration_days INTEGER DEFAULT 0,
                    max_courses INTEGER DEFAULT 10,
                    is_used INTEGER DEFAULT 0,
                    used_by_user_id BIGINT DEFAULT NULL,
                    used_by_username TEXT DEFAULT NULL,
                    used_at TIMESTAMP DEFAULT NULL,
                    expires_at TIMESTAMP DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            cursor.execute("ALTER TABLE activation_keys ADD COLUMN IF NOT EXISTS used_by_first_name TEXT DEFAULT NULL;")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS activated_users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    key_code TEXT,
                    is_active INTEGER DEFAULT 1,
                    max_courses INTEGER DEFAULT 10,
                    activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP DEFAULT NULL
                );
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bot_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_val TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bot_users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_sis_accounts (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    student_id TEXT NOT NULL,
                    student_password TEXT,
                    major_name TEXT DEFAULT 'تخصص عام',
                    session_id TEXT,
                    cookies_json TEXT,
                    report_req_id TEXT,
                    protected_val TEXT,
                    salt_val TEXT,
                    is_active INTEGER DEFAULT 1,
                    is_selected INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, student_id)
                );
            """)
            cursor.execute("ALTER TABLE user_sis_accounts ADD COLUMN IF NOT EXISTS major_name TEXT DEFAULT 'تخصص عام';")
            cursor.execute("ALTER TABLE user_sis_accounts ADD COLUMN IF NOT EXISTS is_selected INTEGER DEFAULT 1;")
            _upgrade_postgres_accounts(cursor)
            logger.info("✅ PostgreSQL Database Initialized and Synced Successfully!")
        else:
            # جداول SQLite المحلية
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tracked_courses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    course_no TEXT NOT NULL,
                    course_name TEXT,
                    section_no TEXT NOT NULL,
                    capacity INTEGER DEFAULT 0,
                    registered INTEGER DEFAULT 0,
                    available_seats INTEGER DEFAULT 0,
                    last_status TEXT DEFAULT 'UNKNOWN',
                    is_active INTEGER DEFAULT 1,
                    notified INTEGER DEFAULT 0,
                    last_alert_msg_id INTEGER DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, course_no, section_no)
                );
            """)

            try:
                cursor.execute("ALTER TABLE tracked_courses ADD COLUMN last_alert_msg_id INTEGER DEFAULT NULL;")
            except Exception:
                pass

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS activation_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_code TEXT UNIQUE NOT NULL,
                    duration_days INTEGER DEFAULT 0,
                    max_courses INTEGER DEFAULT 10,
                    is_used INTEGER DEFAULT 0,
                    used_by_user_id INTEGER DEFAULT NULL,
                    used_by_username TEXT DEFAULT NULL,
                    used_by_first_name TEXT DEFAULT NULL,
                    used_at TIMESTAMP DEFAULT NULL,
                    expires_at TIMESTAMP DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            try:
                cursor.execute("ALTER TABLE activation_keys ADD COLUMN used_by_first_name TEXT DEFAULT NULL;")
            except Exception:
                pass

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS activated_users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    key_code TEXT,
                    is_active INTEGER DEFAULT 1,
                    max_courses INTEGER DEFAULT 10,
                    activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP DEFAULT NULL
                );
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bot_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_val TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bot_users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # فحص وهيكلة جدول user_sis_accounts لدعم تعدد الحسابات
            cursor.execute("PRAGMA table_info(user_sis_accounts);")
            col_rows = cursor.fetchall()
            col_names = [r[1] for r in col_rows] if col_rows else []

            if not col_names:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS user_sis_accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        student_id TEXT NOT NULL,
                        student_password TEXT,
                        major_name TEXT DEFAULT 'تخصص عام',
                        session_id TEXT,
                        cookies_json TEXT,
                        report_req_id TEXT,
                        protected_val TEXT,
                        salt_val TEXT,
                        is_active INTEGER DEFAULT 1,
                        is_selected INTEGER DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, student_id)
                    );
                """)
            elif "id" not in col_names:
                # ترحيل الجدول القديم إلى الهيكل الجديد متعدد الحسابات
                cursor.execute("""
                    CREATE TABLE user_sis_accounts_v2 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        student_id TEXT NOT NULL,
                        student_password TEXT,
                        major_name TEXT DEFAULT 'تخصص عام',
                        session_id TEXT,
                        cookies_json TEXT,
                        report_req_id TEXT,
                        protected_val TEXT,
                        salt_val TEXT,
                        is_active INTEGER DEFAULT 1,
                        is_selected INTEGER DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, student_id)
                    );
                """)
                cursor.execute("""
                    INSERT INTO user_sis_accounts_v2 (
                        user_id, student_id, student_password, major_name, session_id,
                        cookies_json, report_req_id, protected_val, salt_val, is_active, is_selected,
                        created_at, updated_at
                    )
                    SELECT user_id, student_id, student_password, 'تخصص عام', session_id,
                           cookies_json, report_req_id, protected_val, salt_val, is_active, 1,
                           created_at, updated_at
                    FROM user_sis_accounts;
                """)
                cursor.execute("DROP TABLE user_sis_accounts;")
                cursor.execute("ALTER TABLE user_sis_accounts_v2 RENAME TO user_sis_accounts;")
            else:
                if "major_name" not in col_names:
                    try:
                        cursor.execute("ALTER TABLE user_sis_accounts ADD COLUMN major_name TEXT DEFAULT 'تخصص عام';")
                    except Exception:
                        pass
                if "is_selected" not in col_names:
                    try:
                        cursor.execute("ALTER TABLE user_sis_accounts ADD COLUMN is_selected INTEGER DEFAULT 1;")
                    except Exception:
                        pass

            logger.info("✅ SQLite Database Initialized Successfully!")

        # Additive migrations preserve subscription/course identifiers and state.
        for name, sql_type in (("last_error", "TEXT"), ("last_checked_at", "TIMESTAMP"), ("last_success_at", "TIMESTAMP")):
            if is_pg:
                cursor.execute(f"ALTER TABLE tracked_courses ADD COLUMN IF NOT EXISTS {name} {sql_type}")
            else:
                cursor.execute("PRAGMA table_info(tracked_courses)")
                if name not in [row[1] for row in cursor.fetchall()]:
                    cursor.execute(f"ALTER TABLE tracked_courses ADD COLUMN {name} {sql_type}")
        _migrate_credentials(cursor, is_pg)
        # Older versions saved missing sections as active subscriptions. Keep their
        # rows/history, but require a fresh successful check before resuming them.
        cursor.execute("""
            UPDATE tracked_courses
            SET is_active = 0,
                last_error = CASE WHEN last_error IN ('NOT_FOUND', 'SECTION_NOT_FOUND')
                                  THEN last_error ELSE last_status END
            WHERE is_active = 1 AND (
                last_error IN ('NOT_FOUND', 'SECTION_NOT_FOUND') OR
                last_status IN ('NOT_FOUND', 'SECTION_NOT_FOUND')
            )
        """)


# ==========================================
# إدارة جلسات وحسابات الطلاب للـ SIS (Multi-Accounts)
# ==========================================

def save_user_sis_session(
    user_id: int,
    student_id: str,
    student_password: str = "",
    session_id: str = "",
    cookies_dict: Optional[Dict[str, str]] = None,
    report_req_id: str = "",
    protected_val: str = "",
    salt_val: str = "",
    major_name: str = ""
) -> bool:
    """حفظ أو تحديث جلسة الطالب في نظام SIS وجعل هذا الحساب هو الحساب النشط والمحدد تلقائياً"""
    student_password = seal(student_password)
    session_id = seal(session_id)
    report_req_id = seal(report_req_id)
    protected_val = seal(protected_val)
    salt_val = seal(salt_val)
    cookies_str = seal(json.dumps(cookies_dict or {}))
    clean_major = major_name.strip() if major_name else ""
    with get_db_cursor() as (cursor, is_pg):
        # 1. إزالة التحديد عن باقي الحسابات التابعة لنفس المستخدم
        sql_unselect = _format_sql("UPDATE user_sis_accounts SET is_selected = 0 WHERE user_id = ?;", is_pg)
        cursor.execute(sql_unselect, (user_id,))

        if is_pg:
            sql = """
                INSERT INTO user_sis_accounts (
                    user_id, student_id, student_password, major_name, session_id,
                    cookies_json, report_req_id, protected_val, salt_val, is_active, is_selected, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, student_id) DO UPDATE SET
                    student_password = CASE WHEN EXCLUDED.student_password != '' THEN EXCLUDED.student_password ELSE user_sis_accounts.student_password END,
                    major_name = CASE WHEN EXCLUDED.major_name != '' THEN EXCLUDED.major_name ELSE user_sis_accounts.major_name END,
                    session_id = EXCLUDED.session_id,
                    cookies_json = EXCLUDED.cookies_json,
                    report_req_id = EXCLUDED.report_req_id,
                    protected_val = EXCLUDED.protected_val,
                    salt_val = EXCLUDED.salt_val,
                    is_active = 1,
                    is_selected = 1,
                    updated_at = CURRENT_TIMESTAMP;
            """
            cursor.execute(sql, (user_id, student_id, student_password, clean_major or "تخصص عام", session_id, cookies_str, report_req_id, protected_val, salt_val))
        else:
            sql = """
                INSERT INTO user_sis_accounts (
                    user_id, student_id, student_password, major_name, session_id,
                    cookies_json, report_req_id, protected_val, salt_val, is_active, is_selected, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, student_id) DO UPDATE SET
                    student_password = CASE WHEN excluded.student_password != '' THEN excluded.student_password ELSE user_sis_accounts.student_password END,
                    major_name = CASE WHEN excluded.major_name != '' THEN excluded.major_name ELSE user_sis_accounts.major_name END,
                    session_id = excluded.session_id,
                    cookies_json = excluded.cookies_json,
                    report_req_id = excluded.report_req_id,
                    protected_val = excluded.protected_val,
                    salt_val = excluded.salt_val,
                    is_active = 1,
                    is_selected = 1,
                    updated_at = CURRENT_TIMESTAMP;
            """
            cursor.execute(sql, (user_id, student_id, student_password, clean_major or "تخصص عام", session_id, cookies_str, report_req_id, protected_val, salt_val))
        return True


def update_sis_account_major(user_id: int, student_id: str, major_name: str) -> bool:
    """تحديث اسم التخصص لحساب معين"""
    clean_major = major_name.strip()
    if not clean_major:
        return False
    with get_db_cursor() as (cursor, is_pg):
        sql = _format_sql("UPDATE user_sis_accounts SET major_name = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND student_id = ?;", is_pg)
        cursor.execute(sql, (clean_major, user_id, student_id))
        return True


def get_user_sis_accounts(user_id: int) -> List[Dict[str, Any]]:
    """استرجاع كافة حسابات الـ SIS المربوطة بالمستخدم مرتبة حسب الحساب المحدد ثم الأحدث"""
    with get_db_cursor() as (cursor, is_pg):
        sql = _format_sql("SELECT * FROM user_sis_accounts WHERE user_id = ? ORDER BY is_selected DESC, updated_at DESC;", is_pg)
        cursor.execute(sql, (user_id,))
        rows = cursor.fetchall()
        return [_decode_account(row) for row in rows]


def get_user_sis_session(user_id: int) -> Optional[Dict[str, Any]]:
    """استرجاع جلسة الحساب النشط المحدد حالياً للـ SIS"""
    with get_db_cursor() as (cursor, is_pg):
        # البحث عن الحساب المحدد والنشط
        sql = _format_sql("SELECT * FROM user_sis_accounts WHERE user_id = ? AND is_selected = 1 AND is_active = 1 LIMIT 1;", is_pg)
        cursor.execute(sql, (user_id,))
        row = cursor.fetchone()
        if not row:
            # محاولة البحث عن أي حساب نشط آخر
            sql_alt = _format_sql("SELECT * FROM user_sis_accounts WHERE user_id = ? AND is_active = 1 ORDER BY updated_at DESC LIMIT 1;", is_pg)
            cursor.execute(sql_alt, (user_id,))
            row = cursor.fetchone()
        if not row:
            return None
        return _decode_account(row)


def get_user_sis_account(user_id: int, student_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """استرجاع حساب الطالب المحدد حالياً أو برقم جامعي محدد"""
    with get_db_cursor() as (cursor, is_pg):
        if student_id:
            sql = _format_sql("SELECT * FROM user_sis_accounts WHERE user_id = ? AND student_id = ? LIMIT 1;", is_pg)
            cursor.execute(sql, (user_id, student_id))
        else:
            sql = _format_sql("SELECT * FROM user_sis_accounts WHERE user_id = ? ORDER BY is_selected DESC, updated_at DESC LIMIT 1;", is_pg)
            cursor.execute(sql, (user_id,))
        row = cursor.fetchone()
        if not row:
            return None
        return _decode_account(row)


def get_sis_account_by_id(account_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    """استرجاع حساب SIS بواسطة المعرف ID"""
    with get_db_cursor() as (cursor, is_pg):
        sql = _format_sql("SELECT * FROM user_sis_accounts WHERE id = ? AND user_id = ? LIMIT 1;", is_pg)
        cursor.execute(sql, (account_id, user_id))
        row = cursor.fetchone()
        if not row:
            return None
        return _decode_account(row)


def select_user_sis_account(user_id: int, account_id: int) -> bool:
    """تعيين حساب معين كـ الحساب النشط والمحدد حالياً"""
    with get_db_cursor() as (cursor, is_pg):
        sql_unselect = _format_sql("UPDATE user_sis_accounts SET is_selected = 0 WHERE user_id = ?;", is_pg)
        cursor.execute(sql_unselect, (user_id,))
        sql_select = _format_sql("UPDATE user_sis_accounts SET is_selected = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?;", is_pg)
        cursor.execute(sql_select, (account_id, user_id))
        return cursor.rowcount > 0


def set_user_sis_session_expired(user_id: int, student_id: Optional[str] = None) -> bool:
    """تعيين جلسة الطالب كـ منتهية الصلاحية (فاصل)"""
    with get_db_cursor() as (cursor, is_pg):
        if student_id:
            sql = _format_sql("UPDATE user_sis_accounts SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND student_id = ?;", is_pg)
            cursor.execute(sql, (user_id, student_id))
        else:
            sql = _format_sql("UPDATE user_sis_accounts SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND is_selected = 1;", is_pg)
            cursor.execute(sql, (user_id,))
        return True


def delete_user_sis_session(user_id: int) -> bool:
    """إلغاء ربط أو حذف جميع حسابات الطالب"""
    with get_db_cursor() as (cursor, is_pg):
        sql = _format_sql("DELETE FROM user_sis_accounts WHERE user_id = ?;", is_pg)
        cursor.execute(sql, (user_id,))
        return True


def delete_user_sis_account_by_id(account_id: int, user_id: int) -> bool:
    """حذف حساب SIS معين مع إعادة تعيين التحديد على حساب آخر إن وجد"""
    with get_db_cursor() as (cursor, is_pg):
        sql = _format_sql("DELETE FROM user_sis_accounts WHERE id = ? AND user_id = ?;", is_pg)
        cursor.execute(sql, (account_id, user_id))
        # إعادة تحديد الحساب الأحدث إذا لم يعد هناك حساب محدد
        sql_check = _format_sql("SELECT id FROM user_sis_accounts WHERE user_id = ? AND is_selected = 1 LIMIT 1;", is_pg)
        cursor.execute(sql_check, (user_id,))
        if not cursor.fetchone():
            sql_fix = _format_sql("UPDATE user_sis_accounts SET is_selected = 1 WHERE id = (SELECT id FROM user_sis_accounts WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1);", is_pg)
            cursor.execute(sql_fix, (user_id,))
        return True


def add_tracked_course(
    user_id: int,
    chat_id: int,
    course_no: str,
    course_name: str,
    section_no: str,
    max_courses: Optional[int] = None
) -> Dict[str, Any]:
    """إضافة مادة وشعبة جديدة للمراقبة أو إعادة تفعيلها"""
    course_no = course_no.strip().upper()
    section_no = section_no.strip()
    course_name = course_name.strip() if course_name else "غير محدد"

    sql_insert = """
        INSERT INTO tracked_courses (
            user_id, chat_id, course_no, course_name, section_no, 
            is_active, notified, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, course_no, section_no) 
        DO UPDATE SET 
            is_active = 1,
            notified = 0,
            chat_id = excluded.chat_id,
            course_name = CASE WHEN excluded.course_name = excluded.course_no THEN tracked_courses.course_name ELSE excluded.course_name END,
            updated_at = CURRENT_TIMESTAMP
    """
    sql_select = "SELECT * FROM tracked_courses WHERE user_id = ? AND course_no = ? AND section_no = ?"

    with get_db_cursor() as (cursor, is_pg):
        if is_pg:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (user_id,))
        else:
            cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(_format_sql("SELECT course_no, section_no, is_active FROM tracked_courses WHERE user_id = ? AND REPLACE(UPPER(course_no), ' ', '') = ? AND LTRIM(section_no, '0') = ? ORDER BY id LIMIT 1", is_pg), (user_id, course_no.replace(" ", ""), section_no.lstrip("0")))
        existing = cursor.fetchone()
        if existing:
            course_no = dict(existing)["course_no"]
            section_no = dict(existing)["section_no"]
        if existing and dict(existing)["is_active"]:
            cursor.execute(_format_sql(sql_select, is_pg), (user_id, course_no, section_no))
            return dict(cursor.fetchone())
        if max_courses is not None:
            cursor.execute(_format_sql("SELECT COUNT(*) FROM tracked_courses WHERE user_id = ? AND is_active = 1", is_pg), (user_id,))
            if int(_get_scalar(cursor.fetchone())) >= max_courses:
                raise ValueError("COURSE_LIMIT_REACHED")
        cursor.execute(_format_sql(sql_insert, is_pg), (user_id, chat_id, course_no, course_name, section_no))
        cursor.execute(_format_sql(sql_select, is_pg), (user_id, course_no, section_no))
        row = cursor.fetchone()
        return dict(row) if row else {}


def find_user_course(user_id: int, course_no: str, section_no: str) -> Optional[Dict[str, Any]]:
    """Find a saved course without inserting or reactivating it."""
    with get_db_cursor() as (cursor, is_pg):
        sql = "SELECT * FROM tracked_courses WHERE user_id = ? AND REPLACE(UPPER(course_no), ' ', '') = ? AND LTRIM(section_no, '0') = ? ORDER BY id LIMIT 1"
        cursor.execute(_format_sql(sql, is_pg), (user_id, course_no.upper().replace(" ", ""), str(section_no).lstrip("0")))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_user_courses(user_id: int, active_only: bool = False) -> List[Dict[str, Any]]:
    """جلب قائمة المواد الخاصة بمستخدم معين"""
    with get_db_cursor() as (cursor, is_pg):
        if active_only:
            sql = "SELECT * FROM tracked_courses WHERE user_id = ? AND is_active = 1 ORDER BY id DESC"
        else:
            sql = "SELECT * FROM tracked_courses WHERE user_id = ? ORDER BY is_active DESC, id DESC"
        cursor.execute(_format_sql(sql, is_pg), (user_id,))
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def get_all_active_courses() -> List[Dict[str, Any]]:
    """جلب جميع المواد المراقبة لجميع المستخدمين لتنفيذ الفحص الدوري"""
    with get_db_cursor() as (cursor, is_pg):
        sql = "SELECT * FROM tracked_courses WHERE is_active = 1"
        cursor.execute(sql)
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def update_course_status(
    course_id: int,
    capacity: int,
    registered: int,
    available_seats: int,
    last_status: str,
    notified: Optional[int] = None,
    course_name: Optional[str] = None,
    last_alert_msg_id: Any = _UNSET
) -> None:
    """تحديث نتائج الفحص الأخيرة لمادة معينة واسمها الحقيقي ومعرف رسالة التنبيه الحية"""
    if last_status not in ("OPEN", "CLOSED", "DEMO_OPEN", "DEMO_CLOSED"):
        record_course_error(course_id, last_status)
        return
    with get_db_cursor() as (cursor, is_pg):
        set_clauses = [
            "capacity = ?",
            "registered = ?",
            "available_seats = ?",
            "last_status = ?",
            "updated_at = CURRENT_TIMESTAMP",
            "last_checked_at = CURRENT_TIMESTAMP",
            "last_success_at = CURRENT_TIMESTAMP",
            "last_error = NULL"
        ]
        params = [capacity, registered, available_seats, last_status]

        if notified is not None:
            set_clauses.append("notified = ?")
            params.append(notified)

        if course_name:
            set_clauses.append("course_name = ?")
            params.append(course_name)

        if last_alert_msg_id is not _UNSET:
            set_clauses.append("last_alert_msg_id = ?")
            params.append(last_alert_msg_id)

        params.append(course_id)
        sql = f"UPDATE tracked_courses SET {', '.join(set_clauses)} WHERE id = ?"
        cursor.execute(_format_sql(sql, is_pg), tuple(params))


def record_course_error(course_id: int, status: str) -> None:
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql("UPDATE tracked_courses SET last_error = ?, last_checked_at = CURRENT_TIMESTAMP WHERE id = ?", is_pg), (status, course_id))


def pause_missing_course(course_id: int, user_id: int, status: str) -> None:
    """Preserve the row and last successful data, but stop polling a missing section."""
    if status not in ("NOT_FOUND", "SECTION_NOT_FOUND"):
        raise ValueError("Only a confirmed missing course/section can be paused here.")
    with get_db_cursor() as (cursor, is_pg):
        sql = "UPDATE tracked_courses SET is_active = 0, last_error = ?, last_checked_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?"
        cursor.execute(_format_sql(sql, is_pg), (status, course_id, user_id))


def stop_tracking_course(course_id: int, user_id: int) -> bool:
    """إيقاف مراقبة مادة محددة"""
    sql = "UPDATE tracked_courses SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (course_id, user_id))
        return cursor.rowcount > 0


def delete_course(course_id: int, user_id: int) -> bool:
    """حذف مادة نهائياً من قائمة المراقبة"""
    sql = "DELETE FROM tracked_courses WHERE id = ? AND user_id = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (course_id, user_id))
        return cursor.rowcount > 0


def get_course_by_id(course_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """جلب مادة بواسطة المعرف ID"""
    with get_db_cursor() as (cursor, is_pg):
        if user_id:
            sql = "SELECT * FROM tracked_courses WHERE id = ? AND user_id = ?"
            params = (course_id, user_id)
        else:
            sql = "SELECT * FROM tracked_courses WHERE id = ?"
            params = (course_id,)
        cursor.execute(_format_sql(sql, is_pg), params)
        row = cursor.fetchone()
        return dict(row) if row else None


def get_user_course_count(user_id: int) -> int:
    """حساب عدد المواد المراقبة حالياً للمستخدم"""
    sql = "SELECT COUNT(*) FROM tracked_courses WHERE user_id = ? AND is_active = 1"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (user_id,))
        row = cursor.fetchone()
        return int(_get_scalar(row) or 0)


def is_already_tracking(user_id: int, course_no: str, section_no: str) -> bool:
    """التحقق مما إذا كانت الشعبة مراقبة مسبقاً من قبل المستخدم"""
    sql = """
        SELECT 1 FROM tracked_courses 
        WHERE user_id = ? AND UPPER(course_no) = UPPER(?) AND section_no = ? AND is_active = 1
    """
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (user_id, course_no.strip(), section_no.strip()))
        return cursor.fetchone() is not None


# ========================================================
# دوال إدارة التفعيل ومفاتيح الاشتراكات (Activation Keys)
# ========================================================

def _generate_random_key_code(prefix: str = "YU") -> str:
    """توليد كود تفعيل مميز مثل YU-8A9F-7D21-B45C"""
    chars = string.ascii_uppercase + string.digits
    # استبعاد الأحرف المتشابهة لتسهيل القراءة (0, O, I, 1)
    clean_chars = "".join([c for c in chars if c not in ("O", "0", "I", "1")])
    part1 = "".join(secrets.choice(clean_chars) for _ in range(4))
    part2 = "".join(secrets.choice(clean_chars) for _ in range(4))
    part3 = "".join(secrets.choice(clean_chars) for _ in range(4))
    return f"{prefix}-{part1}-{part2}-{part3}"


def create_activation_key(
    duration_days: int = 0,
    max_courses: int = 10,
    prefix: str = "YU"
) -> str:
    """توليد مفتاح تفعيل جديد وتخزينه بقاعدة البيانات"""
    if duration_days < 0 or max_courses < 1:
        raise ValueError("Subscription duration must be nonnegative and max_courses must be positive.")
    sql = "INSERT INTO activation_keys (key_code, duration_days, max_courses, is_used) VALUES (?, ?, ?, 0)"
    for _ in range(5):
        key_code = _generate_random_key_code(prefix)
        try:
            with get_db_cursor() as (cursor, is_pg):
                cursor.execute(_format_sql(sql, is_pg), (key_code, duration_days, max_courses))
                return key_code
        except (sqlite3.IntegrityError, PgIntegrityError):
            continue
    raise RuntimeError("Unable to allocate a unique activation key.")


def create_bulk_activation_keys(
    count: int,
    duration_days: int = 0,
    max_courses: int = 10,
    prefix: str = "YU"
) -> List[str]:
    """توليد عدة مفاتيح دفعة واحدة"""
    keys = []
    for _ in range(count):
        keys.append(create_activation_key(duration_days, max_courses, prefix))
    return keys


def activate_user_with_key(
    user_id: int,
    username: Optional[str],
    first_name: Optional[str],
    raw_key: str
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    تفعيل مستخدم باستخدام مفتاح:
    - يستخرج الكود بذكاء عبر Regex حتى لو تم لصق رسالة كاملة
    - يتحقق من وجود المفتاح
    - يتأكد أنه غير مستخدم من حساب آخر
    - يربط المفتاح بحساب هذا المستخدم بشكل دائم لا ينحذف إطلاقاً
    """
    cleaned_input = raw_key.strip().upper()
    match = re.search(r'YU-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}', cleaned_input, re.IGNORECASE)
    key_code = match.group(0).upper() if match else cleaned_input
    
    username_clean = username or ""
    first_name_clean = first_name or ""

    with get_db_cursor() as (cursor, is_pg):
        # البحث عن المفتاح
        if not is_pg:
            cursor.execute("BEGIN IMMEDIATE")
        sql_find = "SELECT * FROM activation_keys WHERE UPPER(key_code) = ?" + (" FOR UPDATE" if is_pg else "")
        cursor.execute(_format_sql(sql_find, is_pg), (key_code,))
        key_row = cursor.fetchone()

        if not key_row:
            return False, "❌ كود التفعيل غير صالح! تأكد من كتابة الكود بدقة كما وصلك.", None

        key_data = dict(key_row)

        if key_data.get("is_used") == 1:
            if key_data.get("used_by_user_id") != user_id:
                return False, "❌ هذا المفتاح مستخدم لحساب آخر.", None
            cursor.execute(_format_sql("SELECT * FROM activated_users WHERE user_id = ?", is_pg), (user_id,))
            row = cursor.fetchone()
            if row and not dict(row).get("is_active"):
                return False, "❌ تم إلغاء الاشتراك. تواصل مع الإدارة.", None
            if _is_expired((dict(row) if row else key_data).get("expires_at")):
                return False, "⌛ انتهت صلاحية الاشتراك. استخدم مفتاحاً جديداً.", None
            if row:
                return True, "✅ حسابك مفعّل مسبقاً.", dict(row)
            # Recover a missing profile only; never reactivate a revoked profile.
            max_c = key_data.get("max_courses") or MAX_COURSES_PER_USER
            cursor.execute(_format_sql("INSERT INTO activated_users (user_id, username, first_name, key_code, is_active, max_courses, expires_at) VALUES (?, ?, ?, ?, 1, ?, ?)", is_pg), (user_id, username_clean, first_name_clean, key_code, max_c, key_data.get("expires_at")))
            return True, "✅ تم استرجاع الاشتراك بنفس صلاحيته الأصلية.", key_data

        # حساب مدة المفتاح (دائم مفتوح افتراضياً)
        expires_at_val = None
        expires_at_str = "دائم ومفتوح ♾️ (طوال الفصل)"
        if key_data.get("duration_days") and int(key_data["duration_days"]) > 0:
            exp_date = datetime.now() + timedelta(days=int(key_data["duration_days"]))
            expires_at_val = exp_date if is_pg else exp_date.strftime("%Y-%m-%d %H:%M:%S")
            expires_at_str = exp_date.strftime("%Y-%m-%d %H:%M:%S")

        # تحديث حالة المفتاح ليصبح مستخدماً ومربوطاً بـ user_id
        sql_update_key = """
            UPDATE activation_keys 
            SET is_used = 1, used_by_user_id = ?, used_by_username = ?, used_by_first_name = ?,
                used_at = CURRENT_TIMESTAMP, expires_at = ?
            WHERE id = ?
        """
        cursor.execute(_format_sql(sql_update_key, is_pg), (user_id, username_clean, first_name_clean, expires_at_val, key_data["id"]))

        # إضافة أو تحديث المستخدم في جدول المستخدمين المفعّلين بشكل دائم
        max_c = key_data.get("max_courses") or 999
        sql_upsert_user = """
            INSERT INTO activated_users (
                user_id, username, first_name, key_code, is_active, 
                max_courses, activated_at, expires_at
            )
            VALUES (?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                key_code = excluded.key_code,
                username = excluded.username,
                first_name = excluded.first_name,
                is_active = 1,
                max_courses = excluded.max_courses,
                activated_at = CURRENT_TIMESTAMP,
                expires_at = excluded.expires_at
        """
        cursor.execute(_format_sql(sql_upsert_user, is_pg), (user_id, username_clean, first_name_clean, key_code, max_c, expires_at_val))

        return True, "🎉 تم تفعيل اشتراكك بنجاح! تم حفظ تفعيل حسابك بشكل دائم ولا ينحذف إطلاقاً. يمكنك الآن استخدام البوت ومراقبة المقاعد بحرية.", {
            "key_code": key_code,
            "duration_days": key_data.get("duration_days", 0),
            "expires_at": expires_at_str,
            "max_courses": max_c
        }


def is_user_activated(user_id: int) -> Tuple[bool, str, int]:
    """Read-only access check: honour revocation and the stored expiration."""
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql("SELECT * FROM activated_users WHERE user_id = ?", is_pg), (user_id,))
        row = cursor.fetchone()
        if row:
            account = dict(row)
            if not account.get("is_active"):
                return False, "REVOKED", 0
        else:
            # Legacy installations can have an intact used key but no profile.
            cursor.execute(_format_sql("SELECT * FROM activation_keys WHERE used_by_user_id = ? AND is_used = 1 ORDER BY id DESC LIMIT 1", is_pg), (user_id,))
            row = cursor.fetchone()
            if not row:
                return False, "NOT_ACTIVATED", 0
            account = dict(row)
        if _is_expired(account.get("expires_at")):
            return False, "EXPIRED", 0
        return True, "ACTIVE", max(0, int(account.get("max_courses") or MAX_COURSES_PER_USER))


def sync_user_profile(user_id: int, username: Optional[str] = None, first_name: Optional[str] = None) -> None:
    """تحديث الاسم الشخصي واسم المستخدم في قاعدة البيانات عند أي تفاعل"""
    if not user_id:
        return
    u_clean = username.strip() if username else ""
    f_clean = first_name.strip() if first_name else ""
    if not u_clean and not f_clean:
        return
    try:
        with get_db_cursor() as (cursor, is_pg):
            if f_clean and u_clean:
                sql_u = "UPDATE activated_users SET username = ?, first_name = ? WHERE user_id = ?"
                cursor.execute(_format_sql(sql_u, is_pg), (u_clean, f_clean, user_id))
                sql_k = "UPDATE activation_keys SET used_by_username = ?, used_by_first_name = ? WHERE used_by_user_id = ?"
                cursor.execute(_format_sql(sql_k, is_pg), (u_clean, f_clean, user_id))
            elif f_clean:
                sql_u = "UPDATE activated_users SET first_name = ? WHERE user_id = ?"
                cursor.execute(_format_sql(sql_u, is_pg), (f_clean, user_id))
                sql_k = "UPDATE activation_keys SET used_by_first_name = ? WHERE used_by_user_id = ?"
                cursor.execute(_format_sql(sql_k, is_pg), (f_clean, user_id))
            elif u_clean:
                sql_u = "UPDATE activated_users SET username = ? WHERE user_id = ?"
                cursor.execute(_format_sql(sql_u, is_pg), (u_clean, user_id))
                sql_k = "UPDATE activation_keys SET used_by_username = ? WHERE used_by_user_id = ?"
                cursor.execute(_format_sql(sql_k, is_pg), (u_clean, user_id))
    except Exception:
        pass


def get_user_activation_details(user_id: int) -> Optional[Dict[str, Any]]:
    """جلب تفاصيل تفعيل مستخدم محدد"""
    sql = "SELECT * FROM activated_users WHERE user_id = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (user_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_all_keys(filter_status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """
    جلب المفاتيح مع بيانات المستخدم المرتبط (إن وُجد) مع إمكانية الفلترة:
    filter_status: 'unused', 'used', or None (all)
    """
    where_clause = ""
    if filter_status == "unused":
        where_clause = "WHERE k.is_used = 0"
    elif filter_status == "used":
        where_clause = "WHERE k.is_used = 1"

    sql = f"""
        SELECT 
            k.id, k.key_code, k.duration_days, k.max_courses, 
            k.is_used, k.used_by_user_id, k.used_by_username, 
            k.used_at, k.expires_at, k.created_at,
            COALESCE(NULLIF(u.first_name, ''), NULLIF(k.used_by_first_name, '')) as user_first_name,
            u.is_active as user_is_active
        FROM activation_keys k
        LEFT JOIN activated_users u ON k.used_by_user_id = u.user_id
        {where_clause}
        ORDER BY k.id DESC
        LIMIT ?
    """
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (limit,))
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def get_all_keys_paginated(
    filter_status: Optional[str] = None,
    page: int = 1,
    per_page: int = 5
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    جلب المفاتيح بنظام الصفحات (Pagination) للأدمن:
    يرجع: (قائمة المفاتيح, إجمالي العدد, إجمالي الصفحات)
    """
    page = max(1, page)
    offset = (page - 1) * per_page

    where_clause = ""
    if filter_status == "unused":
        where_clause = "WHERE k.is_used = 0"
    elif filter_status == "used":
        where_clause = "WHERE k.is_used = 1"

    count_sql = f"SELECT COUNT(*) FROM activation_keys k {where_clause}"

    data_sql = f"""
        SELECT 
            k.id, k.key_code, k.duration_days, k.max_courses, 
            k.is_used, k.used_by_user_id, k.used_by_username, 
            k.used_at, k.expires_at, k.created_at,
            COALESCE(NULLIF(u.first_name, ''), NULLIF(k.used_by_first_name, '')) as user_first_name,
            u.is_active as user_is_active
        FROM activation_keys k
        LEFT JOIN activated_users u ON k.used_by_user_id = u.user_id
        {where_clause}
        ORDER BY k.id DESC
        LIMIT ? OFFSET ?
    """

    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(count_sql, is_pg))
        total_count = int(_get_scalar(cursor.fetchone()) or 0)

        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
            offset = (page - 1) * per_page

        cursor.execute(_format_sql(data_sql, is_pg), (per_page, offset))
        rows = cursor.fetchall()
        keys = [dict(r) for r in rows]

        return keys, total_count, total_pages


def get_key_by_id(key_id: int) -> Optional[Dict[str, Any]]:
    """جلب تفاصيل مفتاح عبر رقمه التعريفي ID"""
    sql = """
        SELECT 
            k.*, 
            COALESCE(NULLIF(u.first_name, ''), NULLIF(k.used_by_first_name, '')) as user_first_name,
            u.is_active as user_is_active
        FROM activation_keys k
        LEFT JOIN activated_users u ON k.used_by_user_id = u.user_id
        WHERE k.id = ?
    """
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_key_by_code(key_code: str) -> Optional[Dict[str, Any]]:
    """جلب تفاصيل مفتاح عبر كود المفتاح"""
    sql = """
        SELECT 
            k.*, 
            COALESCE(NULLIF(u.first_name, ''), NULLIF(k.used_by_first_name, '')) as user_first_name,
            u.is_active as user_is_active
        FROM activation_keys k
        LEFT JOIN activated_users u ON k.used_by_user_id = u.user_id
        WHERE UPPER(k.key_code) = ?
    """
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key_code.strip().upper(),))
        row = cursor.fetchone()
        return dict(row) if row else None


def delete_key_by_id(key_id: int) -> bool:
    """حذف مفتاح من النظام عبر الـ ID"""
    sql = "DELETE FROM activation_keys WHERE id = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key_id,))
        return cursor.rowcount > 0


def delete_key(key_code: str) -> bool:
    """حذف مفتاح من النظام عبر الكود"""
    sql = "DELETE FROM activation_keys WHERE UPPER(key_code) = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key_code.strip().upper(),))
        return cursor.rowcount > 0


def get_all_activated_users() -> List[Dict[str, Any]]:
    """جلب قائمة جميع المستخدمين المفعّلين"""
    sql = "SELECT * FROM activated_users ORDER BY activated_at DESC"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(sql)
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def revoke_user_activation(user_id: int) -> bool:
    """Persist an explicit revocation even for legacy key-only subscriptions."""
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql("INSERT INTO activated_users (user_id, is_active, max_courses) VALUES (?, 0, 0) ON CONFLICT(user_id) DO UPDATE SET is_active = 0", is_pg), (user_id,))
        cursor.execute(_format_sql("UPDATE tracked_courses SET is_active = 0 WHERE user_id = ?", is_pg), (user_id,))
        return True


def get_system_stats() -> Dict[str, Any]:
    """إحصائيات عامة عن الاشتراكات والمواد المراقبة"""
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute("SELECT COUNT(*) FROM activated_users WHERE is_active = 1")
        active_users_count = int(_get_scalar(cursor.fetchone()) or 0)

        cursor.execute("SELECT COUNT(*) FROM activation_keys WHERE is_used = 0")
        unused_keys_count = int(_get_scalar(cursor.fetchone()) or 0)

        cursor.execute("SELECT COUNT(*) FROM activation_keys WHERE is_used = 1")
        used_keys_count = int(_get_scalar(cursor.fetchone()) or 0)

        cursor.execute("SELECT COUNT(*) FROM tracked_courses WHERE is_active = 1")
        active_courses_count = int(_get_scalar(cursor.fetchone()) or 0)

        return {
            "active_users": active_users_count,
            "unused_keys": unused_keys_count,
            "used_keys": used_keys_count,
            "total_keys": unused_keys_count + used_keys_count,
            "active_courses": active_courses_count
        }


def get_setting(key: str, default: str = "") -> str:
    """جلب قيمة إعداد معين من قاعدة البيانات"""
    sql = "SELECT setting_val FROM bot_settings WHERE setting_key = ?"
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key,))
        row = cursor.fetchone()
        val = _get_scalar(row)
        return str(val) if val is not None else default


def set_setting(key: str, value: str) -> None:
    """تعيين أو تحديث قيمة إعداد في قاعدة البيانات"""
    sql = """
        INSERT INTO bot_settings (setting_key, setting_val, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(setting_key)
        DO UPDATE SET setting_val = excluded.setting_val, updated_at = CURRENT_TIMESTAMP
    """
    with get_db_cursor() as (cursor, is_pg):
        cursor.execute(_format_sql(sql, is_pg), (key, value))


def get_sub_admins_detailed() -> List[Dict[str, Any]]:
    """جلب قائمة الأدمنز الإضافيين مع تفاصيل أسمائهم ويوزراتهم"""
    raw = get_setting("sub_admins_data", "")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    # في حال وجود بيانات قديمة في sub_admins
    simple_ids = get_sub_admins()
    return [{"user_id": uid, "name": f"مشرف {uid}", "username": ""} for uid in simple_ids]


def get_sub_admins() -> List[int]:
    """جلب قائمة معرفات الأدمنز الإضافيين من قاعدة البيانات"""
    raw_data = get_setting("sub_admins_data", "")
    if raw_data:
        try:
            data = json.loads(raw_data)
            return [int(item["user_id"]) for item in data if "user_id" in item]
        except Exception:
            pass
    raw = get_setting("sub_admins", "")
    if not raw:
        return []
    return [int(x.strip()) for x in raw.split(",") if x.strip().isdigit()]


def add_sub_admin(user_id: int, name: str = "", username: str = "") -> bool:
    """إضافة أدمن جديد للنظام مع حفظ اسمه ويوزره"""
    admins_data = get_sub_admins_detailed()
    existing = next((item for item in admins_data if int(item.get("user_id", 0)) == user_id), None)
    if existing:
        if name:
            existing["name"] = name
        if username:
            existing["username"] = username
    else:
        admins_data.append({
            "user_id": user_id,
            "name": name or f"مشرف {user_id}",
            "username": username or "",
            "added_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        })
    set_setting("sub_admins_data", json.dumps(admins_data, ensure_ascii=False))
    uids = [str(item["user_id"]) for item in admins_data]
    set_setting("sub_admins", ",".join(uids))
    return True


def remove_sub_admin(user_id: int) -> bool:
    """إزالة أدمن من النظام"""
    admins_data = get_sub_admins_detailed()
    new_data = [item for item in admins_data if int(item.get("user_id", 0)) != user_id]
    if len(new_data) == len(admins_data):
        # محاولة فحص sub_admins العادية
        simple_ids = get_sub_admins()
        if user_id in simple_ids:
            simple_ids = [x for x in simple_ids if x != user_id]
            set_setting("sub_admins", ",".join(str(x) for x in simple_ids))
            return True
        return False
    set_setting("sub_admins_data", json.dumps(new_data, ensure_ascii=False))
    uids = [str(item["user_id"]) for item in new_data]
    set_setting("sub_admins", ",".join(uids))
    return True


def record_bot_user(user_id: int, username: Optional[str] = None, first_name: Optional[str] = None) -> None:
    """تسجيل أو تحديث ظهور المستخدم في البوت لإرسال الإذاعات والإشعارات"""
    try:
        with get_db_cursor() as (cursor, is_pg):
            now_iso = datetime.now().isoformat()
            if is_pg:
                cursor.execute("""
                    INSERT INTO bot_users (user_id, username, first_name, last_seen)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        first_name = EXCLUDED.first_name,
                        last_seen = EXCLUDED.last_seen;
                """, (user_id, username, first_name, now_iso))
            else:
                cursor.execute("""
                    INSERT INTO bot_users (user_id, username, first_name, last_seen)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username=excluded.username,
                        first_name=excluded.first_name,
                        last_seen=excluded.last_seen;
                """, (user_id, username, first_name, now_iso))
    except Exception as e:
        logger.error(f"Error in record_bot_user: {e}")


def get_all_broadcast_users() -> List[int]:
    """جلب جميع معرّفات المستخدمين (IDs) المسجلين في البوت للإذاعة الجماعية"""
    users_set = set()
    try:
        with get_db_cursor() as (cursor, is_pg):
            # 1. من جدول bot_users
            try:
                cursor.execute("SELECT user_id FROM bot_users;")
                for r in cursor.fetchall():
                    uid = _get_scalar(r)
                    if uid:
                        users_set.add(int(uid))
            except Exception:
                pass

            # 2. من جدول activated_users
            try:
                cursor.execute("SELECT user_id FROM activated_users;")
                for r in cursor.fetchall():
                    uid = _get_scalar(r)
                    if uid:
                        users_set.add(int(uid))
            except Exception:
                pass

            # 3. من جدول tracked_courses
            try:
                cursor.execute("SELECT DISTINCT user_id FROM tracked_courses;")
                for r in cursor.fetchall():
                    uid = _get_scalar(r)
                    if uid:
                        users_set.add(int(uid))
            except Exception:
                pass

            # 4. من جدول user_sis_accounts
            try:
                cursor.execute("SELECT DISTINCT user_id FROM user_sis_accounts;")
                for r in cursor.fetchall():
                    uid = _get_scalar(r)
                    if uid:
                        users_set.add(int(uid))
            except Exception:
                pass

    except Exception as e:
        logger.error(f"Error getting broadcast users: {e}")

    return list(users_set)

