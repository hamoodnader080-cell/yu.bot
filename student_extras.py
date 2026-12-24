# -*- coding: utf-8 -*-
"""
student_extras.py — إضافات بوت اليرموك:
  ١) حسابات SIS متعددة لكل حساب تيليجرام (جلسة + علامات + تسجيل + مراقبة لكل حساب لحاله)
  ٢) استطلاع العلامات (يحل الكابتشا تلقائياً)
  ٣) تسجيل المواد: قائمة مواد + زر «ابدأ التسجيل» + حالة مباشرة (⏳ / ✅ / ⚠️ / ❌)
     مع إعادة المحاولة حتى ٨ مرات لكل مادة
  ٤) /diag لتشخيص الصفحات (يبعتلك أسماء الحقول والأزرار)

التركيب على السيرفر (بنفس فولدر bot.py):
    pip install ddddocr pillow
    ثم بملف bot.py:
        import student_extras            # فوق مع باقي الاستيرادات
    وبداخل build_application() قبل return application:
        student_extras.setup(application, check_access=check_user_access)

    (اختياري) بأزرار القائمة الرئيسية تشوف كيف تضيف أزرار: حساباتي / العلامات / تسجيل المواد
"""

import asyncio
import html as _html
import io
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

import config
from scraper import (
    YarmoukScraper,
    login_student_step1,
    login_student_step2_otp,
)

logger = logging.getLogger(__name__)

BASE = str(getattr(config, "YU_PORTAL_URL", "https://sis.yu.edu.jo")).rstrip("/")
TIMEOUT = int(getattr(config, "REQUEST_TIMEOUT", 25) or 25)
UA = str(getattr(config, "USER_AGENT", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                         "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"))
DEMO = bool(getattr(config, "DEMO_MODE", False))
COOKIE_DOMAIN = urllib.parse.urlparse(BASE).hostname or "sis.yu.edu.jo"

DB_PATH = Path(__file__).resolve().with_name("extras.db")
CONF_PATH = Path(__file__).resolve().with_name("extras_config.json")

_scraper = YarmoukScraper()
_check_access = None          # دالة صلاحية المستخدم من bot.py (تُمرر عند setup)
_STATE = {}                   # uid -> {"flow": ...}
_PENDING = {}                 # uid -> جلسة OTP بانتظار الرمز
_RUNNING = set()              # uid -> فيه تسجيل شغال حالياً
_OCR = None
_OCR_LOCK = threading.Lock()

TZ_NOW = datetime.now


# ====================================================================
# قاعدة بيانات صغيرة خاصة بهذا الموديول (extras.db)
# ====================================================================

_db_lock = threading.Lock()


def _conn():
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _init_db():
    with _db_lock:
        with _conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    uid INTEGER NOT NULL,
                    sid TEXT NOT NULL,
                    label TEXT DEFAULT '',
                    password TEXT DEFAULT '',
                    session_id TEXT DEFAULT '',
                    cookies TEXT DEFAULT '{}',
                    report_req_id TEXT DEFAULT '',
                    protected_val TEXT DEFAULT '',
                    salt_val TEXT DEFAULT '',
                    active INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT '',
                    PRIMARY KEY (uid, sid)
                );
                CREATE TABLE IF NOT EXISTS reg_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid INTEGER, sid TEXT,
                    course_no TEXT, section_no TEXT,
                    status TEXT DEFAULT 'pending',
                    note TEXT DEFAULT '',
                    attempts INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS watch (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid INTEGER, sid TEXT,
                    course_no TEXT, section_no TEXT,
                    last_seats INTEGER DEFAULT -1,
                    last_status TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS meta (
                    k TEXT PRIMARY KEY,
                    v TEXT DEFAULT ''
                );
                """
            )


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _meta_get(k, default=""):
    with _conn() as c:
        row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def _meta_set(k, v):
    with _db_lock:
        with _conn() as c:
            c.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def list_accounts(uid):
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM accounts WHERE uid=? ORDER BY active DESC, created_at", (uid,))]


def get_account(uid, sid):
    with _conn() as c:
        row = c.execute("SELECT * FROM accounts WHERE uid=? AND sid=?", (uid, str(sid))).fetchone()
    return dict(row) if row else None


def get_active_account(uid):
    with _conn() as c:
        row = c.execute("SELECT * FROM accounts WHERE uid=? ORDER BY active DESC, created_at LIMIT 1", (uid,)).fetchone()
    return dict(row) if row else None


def _count_accounts(uid):
    with _conn() as c:
        return c.execute("SELECT COUNT(*) n FROM accounts WHERE uid=?", (uid,)).fetchone()["n"]


def save_account(uid, sid, label, password, result):
    with _db_lock:
        with _conn() as c:
            existed = c.execute("SELECT 1 FROM accounts WHERE uid=? AND sid=?", (uid, str(sid))).fetchone() is not None
            c.execute(
                "INSERT INTO accounts(uid,sid,label,password,session_id,cookies,report_req_id,protected_val,salt_val,"
                "active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(uid,sid) DO UPDATE SET label=excluded.label, password=excluded.password, "
                "session_id=excluded.session_id, cookies=excluded.cookies, report_req_id=excluded.report_req_id, "
                "protected_val=excluded.protected_val, salt_val=excluded.salt_val, "
                "updated_at=excluded.updated_at",
                (
                    uid, str(sid), label or "", password or "",
                    result.get("session_id", ""),
                    json.dumps(result.get("cookies") or {}),
                    result.get("report_req_id", ""),
                    result.get("protected_val", ""),
                    result.get("salt_val", ""),
                    1 if not existed else 0,
                    _now(), _now(),
                ),
            )
            if not existed:
                c.execute("UPDATE accounts SET active=0 WHERE uid=?", (uid,))
                c.execute("UPDATE accounts SET active=1 WHERE uid=? AND sid=?", (uid, str(sid)))


def set_active(uid, sid):
    with _db_lock:
        with _conn() as c:
            c.execute("UPDATE accounts SET active=0 WHERE uid=?", (uid,))
            c.execute("UPDATE accounts SET active=1 WHERE uid=? AND sid=?", (uid, str(sid)))


def delete_account(uid, sid):
    with _db_lock:
        with _conn() as c:
            c.execute("DELETE FROM accounts WHERE uid=? AND sid=?", (uid, str(sid)))
            c.execute("DELETE FROM reg_queue WHERE uid=? AND sid=?", (uid, str(sid)))
            c.execute("DELETE FROM watch WHERE uid=? AND sid=?", (uid, str(sid)))
            rest = c.execute("SELECT sid FROM accounts WHERE uid=? ORDER BY created_at LIMIT 1", (uid,)).fetchone()
            if rest:
                c.execute("UPDATE accounts SET active=1 WHERE uid=? AND sid=?", (uid, rest["sid"]))


# ----------------------------- طابور التسجيل -----------------------------

def queue_add(uid, sid, course_no, section_no):
    with _db_lock:
        with _conn() as c:
            ex = c.execute(
                "SELECT id FROM reg_queue WHERE uid=? AND sid=? AND upper(course_no)=upper(?) AND section_no=?",
                (uid, sid, course_no, str(section_no)),
            ).fetchone()
            if ex:
                c.execute("UPDATE reg_queue SET status='pending', note='' WHERE id=?", (ex["id"],))
            else:
                c.execute(
                    "INSERT INTO reg_queue(uid,sid,course_no,section_no,status,created_at) VALUES(?,?,?,?,'pending',?)",
                    (uid, sid, course_no.upper(), str(section_no), _now()),
                )


def queue_list(uid, sid):
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM reg_queue WHERE uid=? AND sid=? ORDER BY id", (uid, sid))]


def queue_set(item_id, status, note="", attempts=None):
    with _db_lock:
        with _conn() as c:
            if attempts is None:
                c.execute("UPDATE reg_queue SET status=?, note=? WHERE id=?", (status, note, item_id))
            else:
                c.execute("UPDATE reg_queue SET status=?, note=?, attempts=? WHERE id=?",
                          (status, note, attempts, item_id))


def queue_clear(uid, sid):
    with _db_lock:
        with _conn() as c:
            c.execute("DELETE FROM reg_queue WHERE uid=? AND sid=?", (uid, sid))


# ----------------------------- قائمة المراقبة -----------------------------

def watch_add(uid, sid, course_no, section_no):
    with _db_lock:
        with _conn() as c:
            ex = c.execute("SELECT id FROM watch WHERE uid=? AND sid=? AND upper(course_no)=upper(?) AND section_no=?",
                           (uid, sid, course_no, str(section_no))).fetchone()
            if not ex:
                c.execute("INSERT INTO watch(uid,sid,course_no,section_no) VALUES(?,?,?,?)",
                          (uid, sid, course_no.upper(), str(section_no)))


def watch_list(uid, sid):
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM watch WHERE uid=? AND sid=? ORDER BY id", (uid, sid))]


def watch_del(uid, wid):
    with _db_lock:
        with _conn() as c:
            c.execute("DELETE FROM watch WHERE uid=? AND id=?", (uid, wid))


def watch_all():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM watch")]


# ====================================================================
# أدوات HTTP / APEX
# ====================================================================

def make_session(acc):
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "ar,en-US;q=0.7,en;q=0.3"})
    try:
        ck = json.loads(acc.get("cookies") or "{}")
    except Exception:
        ck = {}
    for k, v in ck.items():
        s.cookies.set(k, v, domain=COOKIE_DOMAIN)
    return s


def user_session_data(acc):
    """الشكل اللي يفهمه scraper.check_course."""
    return {
        "user_id": acc["uid"],
        "student_id": acc["sid"],
        "student_password": acc.get("password", ""),
        "session_id": acc.get("session_id", ""),
        "cookies": json.loads(acc.get("cookies") or "{}"),
        "report_req_id": acc.get("report_req_id", ""),
        "protected_val": acc.get("protected_val", ""),
        "salt_val": acc.get("salt_val", ""),
        "major_name": "",
    }


def _is_login_wall(text):
    return ("P9999_USERNAME" in text) or ("P9990_OTP_CODE" in text) or ("تفعيل رمز التحقق" in text)


def page_url(page_key, session_id):
    return f"{BASE}/ords/r/sis/sis/{page_key}?session={session_id}"


def _with_session(url, session_id):
    """يحط رقم الجلسة الحالي بالرابط (ويستبدل القديم إذا موجود)."""
    if not url:
        return url
    if not session_id:
        return url
    p = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    q = [(k, v) for k, v in q if k != "session"]
    q.append(("session", str(session_id)))
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))


def _nav_links(html_text):
    """روابط القائمة الجانبية/الأزرار من الصفحة: [(نص الرابط, href)] — بدون تكرار."""
    out, seen = [], set()
    try:
        soup = BeautifulSoup(html_text or "", "html.parser")
    except Exception:
        return out
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript"):
            continue
        if "/ords/" not in href and "?p=" not in href and "/r/" not in href:
            continue
        t = re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:80]
        if not t:
            continue
        full = urllib.parse.urljoin(BASE + "/", href)
        path = urllib.parse.unquote(urllib.parse.urlparse(full).path or "")
        sig = (t, path)
        if sig in seen:
            continue
        seen.add(sig)
        out.append((t, href))
    return out


_ATTR_RE = re.compile(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")


def _attrs(tag_html):
    out = {}
    for m in _ATTR_RE.finditer(tag_html):
        k = m.group(1).lower()
        v = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        out[k] = _html.unescape(v or "")
    return out


def text_of(fragment):
    t = re.sub(r"<script.*?</script>", " ", fragment, flags=re.S | re.I)
    t = re.sub(r"<style.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", _html.unescape(t)).strip()


class ApexPage:
    """صفحة Oracle APEX مقروءة: عناصرها + أزرارها + صورها + توكنز الإرسال."""

    def __init__(self, html_text, url="", page_key=""):
        self.html = html_text or ""
        self.url = url
        self.page_key = page_key
        self.items = {}        # اسم العنصر -> القيمة الحالية
        self.options = {}      # اسم select -> [(value, text)]
        self.placeholders = {} # نص placeholder -> اسم العنصر
        self.labels = {}       # نص label -> اسم العنصر
        self.imgs = []
        self.requests = []     # [(request, نص الزر)]
        self.hidden = {}
        self.body_text = text_of(self.html)
        self.title = ""
        self._parse()

    # ---------- parsing ----------
    def _parse(self):
        h = self.html
        m = re.search(r"<title[^>]*>(.*?)</title>", h, flags=re.S | re.I)
        if m:
            self.title = text_of(m.group(1))

        for m in re.finditer(r"<input\b[^>]*>", h, flags=re.I):
            tag = m.group(0)
            a = _attrs(tag)
            iid = a.get("id") or ""
            name = a.get("name") or iid
            typ = (a.get("type") or "text").lower()
            val = a.get("value") or ""
            if iid in ("pFlowId", "pFlowStepId", "pInstance", "pPageSubmissionId",
                       "pRequest", "pContext", "pSalt", "pPageItemsProtected"):
                self.hidden[iid] = val
            if re.match(r"^P\d+_", name or "") and not name.endswith("_HIDDENVALUE"):
                if typ in ("checkbox", "radio"):
                    if "checked" in tag.lower():
                        self.items[name] = val or "Y"
                    else:
                        self.items.setdefault(name, "")
                elif typ != "hidden" or True:
                    self.items[name] = self.items.get(name, val)
            ph = (a.get("placeholder") or "").strip()
            if ph and re.match(r"^P\d+_", name or ""):
                self.placeholders[ph] = name
            aria = (a.get("aria-label") or "").strip()
            if aria and re.match(r"^P\d+_", name or ""):
                self.placeholders.setdefault(aria, name)

        for m in re.finditer(r"<select\b[^>]*>.*?</select>", h, flags=re.S | re.I):
            blk = m.group(0)
            a = _attrs(blk[: blk.find(">") + 1])
            name = a.get("id") or a.get("name") or ""
            if not re.match(r"^P\d+_", name):
                continue
            opts, sel = [], None
            for om in re.finditer(r"<option\b([^>]*)>(.*?)</option>", blk, flags=re.S | re.I):
                oa = _attrs("<option " + om.group(1) + ">")
                oval = _html.unescape(oa.get("value", ""))
                otext = text_of(om.group(2))
                if oval == "" and otext:
                    oval = otext
                opts.append((oval, otext))
                if "selected" in om.group(1).lower():
                    sel = oval
            self.options[name] = opts
            self.items[name] = sel if sel is not None else (opts[0][0] if opts else "")

        for m in re.finditer(r"<textarea\b[^>]*>", h, flags=re.I):
            a = _attrs(m.group(0))
            name = a.get("id") or a.get("name") or ""
            if re.match(r"^P\d+_", name):
                self.items.setdefault(name, "")

        for m in re.finditer(r"<label\b[^>]*for\s*=\s*[\"'](P\d+_[^\"']+)[\"'][^>]*>(.*?)</label>", h, flags=re.S | re.I):
            self.labels[text_of(m.group(2))] = m.group(1)

        for m in re.finditer(r"<img\b[^>]*>", h, flags=re.I):
            a = _attrs(m.group(0))
            src = a.get("src") or ""
            if src:
                self.imgs.append(src)

        for m in re.finditer(r"background-image\s*:\s*url\([\"']?([^\"')]+)[\"']?\)", h, flags=re.I):
            self.imgs.append(_html.unescape(m.group(1)))

        # أزرار + request تبعها
        for m in re.finditer(r"<button\b[^>]*>(.*?)</button>", h, flags=re.S | re.I):
            blk = m.group(0)
            req = self._req_in(blk)
            self.requests.append((req or "", text_of(m.group(1))[:60]))
        for m in re.finditer(r"<a\b[^>]*class\s*=\s*[\"'][^\"']*t-Button[^\"']*[\"'][^>]*>(.*?)</a>", h, flags=re.S | re.I):
            blk = m.group(0)
            req = self._req_in(blk)
            self.requests.append((req or "", text_of(m.group(1))[:60]))
        item_names = set(self.items.keys())
        for req in re.findall(r"apex\.submit\(\s*\{[^}]*?request\s*:\s*[\"']([^\"']+)[\"']", h):
            if req in item_names:
                continue
            if not any(r == req for r, _ in self.requests):
                self.requests.append((req, ""))

    @staticmethod
    def _req_in(blk):
        mm = re.search(r"request\s*:\s*[\"']([^\"']+)[\"']", blk)
        if mm:
            return mm.group(1)
        mm = re.search(r"data-request\s*=\s*[\"']([^\"']+)[\"']", blk)
        return mm.group(1) if mm else ""

    # ---------- helpers ----------
    def item_by_label(self, *words):
        for text, iid in list(self.placeholders.items()) + list(self.labels.items()):
            if any(w in text for w in words):
                return iid
        return None

    def item_by_name(self, pattern):
        rx = re.compile(pattern, re.I)
        for name in self.items:
            if rx.search(name):
                return name
        return None

    def request_by_text(self, *words):
        for req, txt in self.requests:
            if req and any(w in txt for w in words):
                return req
        for req, txt in self.requests:
            if req:
                return req
        return ""

    def captcha_item(self):
        it = self.item_by_label("رمز التحقق", "التحقق", "كابتشا", "captcha")
        if it:
            return it
        return self.item_by_name(r"(CAPTCHA|VERIF|VAL_?CODE|CHECK_?CODE|SEC_?CODE|CAP_?CODE|RANDOM)")

    def captcha_image_urls(self):
        out = []
        for src in self.imgs:
            low = src.lower()
            if any(x in low for x in ("icon", "logo", ".css", "theme", "font", "avatar", "flag")):
                continue
            score = 0
            if any(x in low for x in ("captcha", "verify", "securimage", "random", "get_image", "captcha_")):
                score += 5
            if src.startswith("data:image"):
                score += 4
            out.append((score, src))
        out.sort(key=lambda x: -x[0])
        return [s for _, s in out]

    def form_items(self):
        return {k: v for k, v in self.items.items() if re.match(r"^P\d+_", k)}


def apex_submit(session, page, overrides, request, page_key):
    """إرسال صفحة APEX بنفس طريقة المتصفح."""
    items = dict(page.form_items())
    items.update({k: str(v) for k, v in (overrides or {}).items()})
    protected = page.hidden.get("pPageItemsProtected", "")
    salt = page.hidden.get("pSalt", "")
    inst = page.hidden.get("pInstance", "")
    ctx = page.hidden.get("pContext") or f"sis/{page_key}/{inst}"
    payload = {
        "p_flow_id": page.hidden.get("pFlowId", "1010"),
        "p_flow_step_id": page.hidden.get("pFlowStepId", ""),
        "p_instance": inst,
        "p_page_submission_id": page.hidden.get("pPageSubmissionId", ""),
        "p_request": request or "",
        "p_reload_on_submit": "S",
        "p_json": json.dumps({
            "pageItems": {
                "itemsToSubmit": [{"n": k, "v": v} for k, v in items.items()],
                "protected": protected,
                "rowVersion": "",
                "formRegionChecksums": [],
            },
            "salt": salt,
        }),
    }
    url = f"{BASE}/ords/wwv_flow.accept?p_context={urllib.parse.quote(ctx, safe='/')}"
    headers = {
        "Accept": "text/html, */*; q=0.01",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": BASE,
        "Referer": page.url or page_url(page_key, inst),
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": UA,
    }
    return session.post(url, data=payload, headers=headers, timeout=TIMEOUT, allow_redirects=True)


# ====================================================================
# حل الكابتشا (ddddocr محلياً — بدون خدمة مدفوعة)
# ====================================================================

def _get_ocr():
    global _OCR
    with _OCR_LOCK:
        if _OCR is None:
            import ddddocr  # pip install ddddocr pillow
            _OCR = ddddocr.DdddOcr(show_ad=False)
    return _OCR


def solve_captcha_bytes(blob):
    """يقرأ صورة الكابتشا ويرجع الكود (أرقام غالباً)."""
    from PIL import Image
    img = Image.open(io.BytesIO(blob)).convert("RGB")
    w, h = img.size
    if h < 90:
        img2 = img.resize((int(w * 2.2), int(h * 2.2)), Image.LANCZOS)
    else:
        img2 = img
    buf = io.BytesIO()
    img2.save(buf, "PNG")
    raw = _get_ocr().classification(buf.getvalue())
    code = re.sub(r"[^0-9A-Za-z]", "", raw or "")
    # جرّب نسخة رمادية لو الناتج فاضي
    if not code:
        buf2 = io.BytesIO()
        img2.convert("L").point(lambda p: 255 if p > 140 else 0).save(buf2, "PNG")
        raw = _get_ocr().classification(buf2.getvalue())
        code = re.sub(r"[^0-9A-Za-z]", "", raw or "")
    return code


def fetch_captcha_code(session, page):
    """يجرب صور الصفحة لحد ما يلاقي وحدة الكابتشا ويحلّها."""
    urls = page.captcha_image_urls()[:5]
    best = ""
    for src in urls:
        try:
            if src.startswith("data:image"):
                import base64
                blob = base64.b64decode(src.split(",", 1)[1])
            else:
                url = urllib.parse.urljoin(page.url or BASE, src)
                r = session.get(url, headers={"Referer": page.url or BASE, "User-Agent": UA}, timeout=TIMEOUT)
                if r.status_code != 200 or len(r.content) < 200:
                    continue
                blob = r.content
            code = solve_captcha_bytes(blob)
        except Exception as exc:
            logger.debug("captcha try failed: %s", type(exc).__name__)
            continue
        if code and len(code) >= 3:
            # الأرقام أولوية: الكابتشا بالبوابة أرقام
            if code.isdigit():
                return code
            if not best:
                best = code
    return best


# ====================================================================
# اكتشاف صفحات التطبيق (أرقام الصفحات + عناوينها)
# ====================================================================

PAGES_KEY = "pages_map_v2"   # نسخة جديدة من الخريطة (قديمة كانت تخزن "head" يلخبط التصنيف)


def _load_pages_map():
    raw = _meta_get(PAGES_KEY, "")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _open_url(pm, key, sid):
    """رابط فتح الصفحة: من الرابط المحفوظ بالخريطة إذا موجود، وإلا من رقم/اسم الصفحة."""
    info = (pm or {}).get(str(key)) if isinstance(pm, dict) else None
    u = (info or {}).get("url") if isinstance(info, dict) else ""
    if u:
        return _with_session(u, sid)
    return page_url(key, sid)


def _probe_page_url(session, url, session_id, key=""):
    """يفتح رابط صفحة ويقرأها فقط إذا طلعت صفحة حقيقية (مش تسجيل دخول/صفحة خطأ)."""
    try:
        r = session.get(_with_session(url, session_id), timeout=TIMEOUT)
    except Exception:
        return None
    if r.status_code != 200 or _is_login_wall(r.text):
        return None
    pg = ApexPage(r.text, r.url, str(key))
    title = (pg.title or "").strip()
    low = title.lower()
    if "sorry" in low and ("available" in low or "page" in low):
        return None
    return {
        "title": title,
        "url": r.url,
        "path": urllib.parse.unquote(urllib.parse.urlparse(r.url).path or ""),
        "head": pg.body_text[:300],
        "buttons": [t for _, t in pg.requests if t][:8],
        "items": list(pg.form_items().keys())[:30],
        "has_table": "<table" in r.text.lower(),
    }


def discover_pages(session, session_id):
    """يمشي على صفحات التطبيق (1..33) + روابط القائمة الجانبية، ويرجع خريطة: مفتاح -> عنوان/رابط/أزرار."""
    from concurrent.futures import ThreadPoolExecutor

    cookies = session.cookies.get_dict()
    nav = []

    def one(n):
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept-Language": "ar,en-US;q=0.7,en;q=0.3"})
        for k, v in cookies.items():
            s.cookies.set(k, v, domain=COOKIE_DOMAIN)
        try:
            r = s.get(page_url(n, session_id), timeout=TIMEOUT)
        except Exception:
            return None
        if r.status_code != 200:
            return None
        if _is_login_wall(r.text):
            return "EXPIRED"
        pg = ApexPage(r.text, r.url, str(n))
        title = (pg.title or "").strip()
        low = title.lower()
        # صفحات «Sorry, this page isn't available» مش صفحات حقيقية — نتجاهلها
        if "sorry" in low and ("available" in low or "page" in low):
            return None
        if n == 1:
            nav[:] = _nav_links(r.text)
        return {str(n): {
            "title": title,
            "url": r.url,
            "path": urllib.parse.unquote(urllib.parse.urlparse(r.url).path or ""),
            "head": pg.body_text[:300],
            "buttons": [t for _, t in pg.requests if t][:8],
            "items": list(pg.form_items().keys())[:30],
            "has_table": "<table" in r.text.lower(),
        }}

    out = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(one, range(1, 34)):
            if res == "EXPIRED":
                return None
            if res:
                out.update(res)
    # روابط القائمة الجانبية: أسماء الصفحات العربية (مثل «استطلاع العلامات») غالباً مو من أرقام 1..33
    _add_nav_pages(out, nav, session_id)
    return out


def _add_nav_pages(pm, links, session_id):
    """يضيف روابط القائمة الجانبية للخريطة (بدون طلب زيادة) حتى ينعرف عنوان الصفحة من نص الرابط."""
    seen_paths = set()
    for info in pm.values():
        p = str(info.get("path") or "").rstrip("/")
        if p:
            seen_paths.add(p)
    for text, href in links or []:
        try:
            full = urllib.parse.urljoin(BASE + "/", href)
            path = urllib.parse.unquote(urllib.parse.urlparse(full).path or "").rstrip("/")
        except Exception:
            continue
        if not path or path in seen_paths:
            continue
        seen_paths.add(path)
        key = path.rsplit("/", 1)[-1] or ""
        if not key or key in pm:
            key = f"nav{len(pm) + 1}"
            while key in pm:
                key += "x"
        pm[key] = {
            "title": text[:100],
            "url": _with_session(full, session_id),
            "path": path,
            "head": "",
            "buttons": [],
            "items": [],
            "has_table": False,
            "nav": True,
        }
    return pm


def get_pages_map(session, session_id, refresh=False):
    pm = {} if refresh else _load_pages_map()
    if pm:
        return pm
    pm = discover_pages(session, session_id)
    if pm:
        _meta_set(PAGES_KEY, json.dumps(pm, ensure_ascii=False))
    return pm or {}


_PAGE_NOISE = ("إشعار", "اشعار", "تنبيه", "كلمة المرور", "كلمة السر", "notification", "notice")
_GRADES_TITLES = ("استطلاع العلامات", "كشف العلامات", "علامات المواد", "سجل العلامات", "العلامات", "علامات")
_GRADES_URL = ("علامات", "grades", "marks", "results")
_GRADES_BTNS = ("استطلاع", "علامات")
_REG_TITLES = ("تسجيل المواد", "تسجيل المساق", "تسجيل المادة", "تسجيل مساق", "التسجيل")
_REG_URL = ("تسجيل", "register", "registration")
_REG_BTNS = ("تسجيل", "إضافة")


def _pg_fields(info):
    title = str(info.get("title") or "")
    raw_url = str(info.get("url") or "")
    path = str(info.get("path") or "")
    if not path and raw_url:
        path = urllib.parse.unquote(urllib.parse.urlparse(raw_url).path or raw_url)
    buttons = " ".join(str(b) for b in (info.get("buttons") or []))
    return title, path, buttons


def _match_score(info, title_keys, url_keys, btn_keys=(), noise=_PAGE_NOISE):
    """التصنيف يعتمد على عنوان الصفحة ورابطها فقط — مو نص الصفحة (القائمة الجانبية بتحوي كل الأسماء)."""
    title, path, buttons = _pg_fields(info)
    tl, pl, bl = title.lower(), path.lower(), buttons.lower()
    if any(k.lower() in tl or k.lower() in pl for k in noise):
        return 0
    s = 0
    for i, k in enumerate(title_keys):
        if k.lower() in tl:
            s += 80 if i == 0 else 45
            break
    for k in url_keys:
        if k.lower() in pl:
            s += 40
            break
    if btn_keys and any(k.lower() in bl for k in btn_keys):
        s += 5
    return s


def classify_pages(pm):
    """يرجع (رقم صفحة العلامات، رقم صفحة تسجيل المواد) — None إذا مش واضحة."""
    grades = reg = None
    g_best = r_best = 0
    for n, info in (pm or {}).items():
        if not isinstance(info, dict):
            continue
        title, _, _ = _pg_fields(info)
        tl = title.lower()
        if "دخول" in tl or "login" in tl:
            continue
        gs = _match_score(info, _GRADES_TITLES, _GRADES_URL, _GRADES_BTNS)
        if gs > g_best:
            g_best, grades = gs, n
        rs = _match_score(info, _REG_TITLES, _REG_URL, _REG_BTNS)
        if rs > r_best:
            r_best, reg = rs, n
    if g_best < 30:
        grades = None
    if r_best < 30:
        reg = None
    return grades, reg


_ALIASES = {
    "grades": ("إستطلاع-العلامات", "استطلاع-العلامات", "استطلاع العلامات",
               "العلامات", "علامات", "grades"),
    "reg": ("تسجيل-المواد", "تسجيل المواد", "تسجيل-المساقات", "التسجيل", "registration"),
}


def _probe_aliases(session, sid, want, pm):
    """يجرّب أسماء الصفحات المعروفة (عربية/إنجليزية) إذا ما ظهرت بالخريطة."""
    words = _GRADES_TITLES if want == "grades" else _REG_TITLES
    for slug in _ALIASES.get(want, ()):
        info = _probe_page_url(session, page_url(slug, sid), sid, slug)
        if not info:
            continue
        title = str(info.get("title") or "")
        if any(w in title for w in words) or any(w in slug for w in words):
            pm[slug] = info
            return slug
    return None


def _probe_from_home(session, sid, want, pm):
    """يفتح الرئيسية ويلاقي رابط الصفحة المطلوبة من القائمة الجانبية (النص مكتوب عليه)."""
    words = _GRADES_TITLES if want == "grades" else _REG_TITLES
    home_urls = []
    info1 = pm.get("1") if isinstance(pm.get("1"), dict) else None
    if info1 and info1.get("url"):
        home_urls.append(info1["url"])
    home_urls.append(page_url(1, sid))
    htmls = []
    for u in home_urls[:2]:
        try:
            r = session.get(_with_session(u, sid), timeout=TIMEOUT)
            if r.status_code == 200 and not _is_login_wall(r.text):
                htmls.append(r.text)
        except Exception:
            pass
    for h in htmls:
        for text, href in _nav_links(h):
            if not any(w in text for w in words):
                continue
            full = urllib.parse.urljoin(BASE + "/", href)
            path = urllib.parse.unquote(urllib.parse.urlparse(full).path or "").rstrip("/")
            key = path.rsplit("/", 1)[-1] if path else ""
            if not key:
                key = f"nav{len(pm) + 1}"
            info = _probe_page_url(session, full, sid, key)
            if not info:
                continue
            # نتأكد إنها فعلاً صفحة الصفحة المطلوبة (مو صفحة إشعارات/خطأ)
            if any(n in str(info.get("title") or "") for n in _PAGE_NOISE):
                continue
            pm[key] = info
            return key
    return None


def _resolve_pages(session, sid, want):
    """يرجع (pm, page_key). إذا الصفحة المطلوبة مش واضحة بالخريطة المحفوظة يعيد الاكتشاف."""
    pm = get_pages_map(session, sid)
    if not pm:
        return None, None
    g, r = classify_pages(pm)
    key = g if want == "grades" else r
    if key:
        return pm, key
    fresh = discover_pages(session, sid)
    if fresh is None:
        return None, None
    if fresh:
        pm = fresh
        g, r = classify_pages(pm)
        key = g if want == "grades" else r
        if not key:
            key = _probe_from_home(session, sid, want, pm) or _probe_aliases(session, sid, want, pm)
        try:
            _meta_set(PAGES_KEY, json.dumps(pm, ensure_ascii=False))
        except Exception:
            pass
        return pm, key
    return pm, None


def _conf():
    if CONF_PATH.exists():
        try:
            return json.loads(CONF_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


# ====================================================================
# العلامات
# ====================================================================

_CAPTCHA_ERR = ("رمز التحقق غير صحيح", "رمز التحقق المدخل غير صحيح", "الرمز غير صحيح",
                "invalid captcha", "كابتشا غير صحيح")


def _flatten_resp(text):
    """رد APEX أحياناً يجي JSON جواه HTML المناطق — نفكّه لنص واحد."""
    t = (text or "").strip()
    if t[:1] in ("{", "["):
        try:
            data = json.loads(t)
        except Exception:
            return text
        parts = []

        def walk(o):
            if isinstance(o, dict):
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
            elif isinstance(o, str):
                parts.append(o)

        walk(data)
        return "\n".join(parts)
    return text


_GRADE_HEAD = ("العلامة", "العلامات", "التقدير", "النتيجة", "الدرجة", "علامة")


def _find_link(html_text, words):
    """يلاقي أول رابط بالقائمة نصّه فيه إحدى الكلمات ويرجع الرابط الكامل."""
    try:
        soup = BeautifulSoup(html_text or "", "html.parser")
    except Exception:
        return None
    for a in soup.find_all("a", href=True):
        t = a.get_text(" ", strip=True)
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript"):
            continue
        if t and any(w in t for w in words):
            return urllib.parse.urljoin(BASE + "/", href)
    return None


_COL_KEYS = {
    "mid": ("المنتصف", "منتصف", "ميد", "mid"),
    "work": ("الأعمال", "الاعمال", "أعمال", "اعمال", "مشاركة", "مشاركه", "ورقة", "coursework", "work"),
    "final": ("النهائي", "نهائي", "فاينل", "final"),
    "total": ("المجموع", "مجموع", "total"),
    "status": ("حالة", "الحالة", "status"),
    "code": ("رمز", "رقم المساق", "code"),
    "name": ("المساق", "المادة", "course", "subject"),
    "hours": ("الساعات", "ساعات", "hours"),
    "grade": ("علامة", "علامات", "تقدير", "نتيجة", "درجة", "grade", "mark"),
}


def _col_map(header):
    """يرجع خريطة: نوع العمود -> رقمه داخل صف الجدول (عربي أو إنجليزي)."""
    idx, used = {}, set()

    def find(keys):
        for i, h in enumerate(header):
            if i in used:
                continue
            t = re.sub(r"\s+", " ", h or "").strip()
            if not t:
                continue
            if any(k in t for k in keys):
                return i
        return None

    # الأعمدة الجزئية أولاً (ميد/مشاركة/فاينل/المجموع/الحالة) حتى ما ياخدها عمود «العلامة» العام
    for k in ("mid", "work", "final", "total", "status"):
        i = find(_COL_KEYS[k])
        if i is not None:
            idx[k] = i
            used.add(i)
    for k in ("code", "name", "hours", "grade"):
        i = find(_COL_KEYS[k])
        if i is not None:
            idx[k] = i
            used.add(i)
    return idx


def _grade_table(html_text):
    """يلاقي جدول العلامات الأفضل ويرجع (header, rows) أو (None, None)."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    best = None
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
            if cells:
                rows.append(cells)
        if len(rows) < 2:
            continue
        cols = _col_map(rows[0])
        if not cols:
            cols = _col_map(rows[1]) if len(rows) > 2 else {}
            if cols:
                rows = rows[1:]
        if not cols:
            continue
        if not any(k in cols for k in ("mid", "work", "final", "total", "status", "grade")):
            continue
        score = min(len(rows), 40)
        for k, w in (("mid", 30), ("work", 30), ("final", 30), ("total", 40), ("status", 20),
                     ("code", 20), ("name", 20), ("grade", 30)):
            if k in cols:
                score += w
        if best is None or score > best[0]:
            best = (score, rows[0], rows[1:])
    if not best:
        return None, None
    return best[1], best[2]


def _norm_code(s):
    return re.sub(r"[^0-9A-Za-z\u0621-\u064A]", "", (s or "")).upper()


def _parse_tables(html_text, finals=None):
    """يقرأ جدول العلامات: كل مادة مع ميد/مشاركة/فاينل/المجموع/الحالة — أي جدول بلا أعمدة علامات يتجاهل."""
    header, rows = _grade_table(html_text)
    if not header:
        return None
    cols = _col_map(header)
    out = []
    for r in rows[:80]:
        def cell(k):
            i = cols.get(k)
            return r[i].strip() if i is not None and i < len(r) and r[i] else ""

        code, name = cell("code"), cell("name")
        if not (code or name):
            continue
        title = f"{code} — {name}" if code and name else (name or code)
        fin = cell("final") or cell("grade")
        if not fin and finals:
            fin = finals.get(_norm_code(code)) or finals.get(_norm_code(name)) or ""
        parts = [
            f"ميد: {cell('mid') or '—'}",
            f"مشاركة: {cell('work') or '—'}",
            f"فاينل: {fin or '—'}",
        ]
        if "total" in cols:
            parts.append(f"المجموع: {cell('total') or '—'}")
        if cell("status"):
            parts.append(f"الحالة: {cell('status')}")
        out.append(f"• <b>{_html.escape(title)}</b>\n   " + " | ".join(parts))
    return out or None


_RECORD_WORDS = ("السجل الأكاديمي", "السجل الاكاديمي", "سجل أكاديمي", "سجل اكاديمي",
                 "Academic Record", "Academic Transcript", "كشف العلامات")


def _record_finals(session, sid, pm):
    """العلامات النهائية من صفحة السجل الأكاديمي: {رمز المادة: العلامة} — ترجع {} إذا ما زبطت."""
    urls = []
    for info in (pm or {}).values():
        if isinstance(info, dict) and info.get("url") and any(w in str(info.get("title") or "") for w in _RECORD_WORDS):
            urls.append(info["url"])
    if not urls:
        try:
            home = (pm or {}).get("1") if isinstance((pm or {}).get("1"), dict) else {}
            u = _with_session(home.get("url") or page_url(1, sid), sid)
            r = session.get(u, timeout=TIMEOUT)
            if r.status_code == 200:
                for text, href in _nav_links(r.text):
                    if any(w in text for w in _RECORD_WORDS):
                        urls.append(urllib.parse.urljoin(BASE + "/", href))
        except Exception:
            pass
    for u in urls[:3]:
        try:
            r = session.get(_with_session(u, sid), timeout=TIMEOUT)
        except Exception:
            continue
        if r.status_code != 200 or _is_login_wall(r.text):
            continue
        header, rows = _grade_table(r.text)
        if not header:
            continue
        cols = _col_map(header)
        ci = cols.get("code", cols.get("name"))
        gi = cols.get("final", cols.get("grade"))
        if ci is None or gi is None:
            continue
        got = {}
        for row in rows:
            if max(ci, gi) >= len(row):
                continue
            code, g = _norm_code(row[ci]), (row[gi] or "").strip()
            if code and g and g not in ("-", "—"):
                got[code] = g
        if got:
            return got
    return {}


def grades_sync(acc):
    """يرجع {"ok":True,"lines":[...]} أو {"ok":False,"error":"expired|..."}"""
    if DEMO:
        return {"ok": True, "lines": ["• <b>CS 101 — مادة تجريبية</b>\n   ميد: 26 | مشاركة: 10 | فاينل: 55 | المجموع: 91"]}
    session = make_session(acc)
    sid = acc["session_id"]
    conf = _conf()
    pm, grades_no = _resolve_pages(session, sid, "grades")
    if pm is None:
        return {"ok": False, "error": "expired"}
    grades_no = conf.get("grades_page") or grades_no
    if not grades_no:
        return {"ok": False, "error": "no_grades_page"}
    g_url = _open_url(pm, grades_no, sid)

    last_err = "?"
    for attempt in range(1, 9):
        r = session.get(g_url, timeout=TIMEOUT)
        if r.status_code != 200 or _is_login_wall(r.text):
            return {"ok": False, "error": "expired"}
        page = ApexPage(r.text, r.url, str(grades_no))
        # تأكد إنها فعلاً صفحة العلامات وإذا لأ نمشي على رابط «استطلاع العلامات» بالقائمة
        if "علامات" not in page.title:
            href = _find_link(r.text, ("استطلاع العلامات", "العلامات", "علامات"))
            if href:
                r = session.get(_with_session(href, sid), timeout=TIMEOUT)
                if r.status_code != 200 or _is_login_wall(r.text):
                    return {"ok": False, "error": "expired"}
                page = ApexPage(r.text, r.url, str(grades_no))
                g_url = r.url
        c_item = conf.get("grades_captcha_item") or page.captcha_item()
        overrides = {}
        if c_item:
            code = fetch_captcha_code(session, page)
            if not code:
                last_err = "ما قدرت أقرأ صورة الكابتشا"
                continue
            overrides[c_item] = code
        req = conf.get("grades_request") or page.request_by_text("استطلاع", "عرض", "بحث", "علامات", "Submit")
        resp = apex_submit(session, page, overrides, req, str(grades_no))
        blob = _flatten_resp(resp.text)
        txt = text_of(blob)
        low = txt.lower()
        if any(w in txt for w in _CAPTCHA_ERR) or ("captcha" in low and "incorrect" in low):
            last_err = "الكابتشا غلط"
            continue
        html_data = blob
        lines = _parse_tables(html_data)
        # إذا الرد مش جواه الجدول نجيب الصفحة مرة ثانية
        if not lines:
            try:
                r2 = session.get(g_url, timeout=TIMEOUT)
                if r2.status_code == 200:
                    html_data = r2.text
                    lines = _parse_tables(html_data)
            except Exception:
                pass
        if not lines:
            r3_text = text_of(html_data)
            if "لا توجد" in r3_text or "لا يوجد" in r3_text:
                return {"ok": True, "lines": ["ما في علامات معروضة على الصفحة حالياً."]}
            return {"ok": False, "error": "no_table", "html": html_data[:200000]}
        # إذا الصفحة ما فيها عمود فاينل، نجيب العلامة النهائية من السجل الأكاديمي (لو موجودة)
        try:
            if any("فاينل: —" in ln for ln in lines):
                finals = _record_finals(session, sid, pm)
                if finals:
                    lines2 = _parse_tables(html_data, finals=finals)
                    if lines2:
                        lines = lines2
        except Exception as exc:
            logger.debug("record finals failed: %s", type(exc).__name__)
        return {"ok": True, "lines": lines}
    return {"ok": False, "error": last_err or "unknown"}


# ====================================================================
# تسجيل المواد
# ====================================================================

_OK_WORDS = ("تم التسجيل", "تم تسجيل", "تمت الإضافة", "تم إضافة", "تم تسجيل المساق",
             "successfully", "تم بنجاح", "تم قبول")
_FAIL_WORDS = ("لم يتم", "غير مسموح", "ممتلئ", "ممتلئة", "مغلق", "مغلقة", "غير متاح",
               "غير متاحة", "لا يوجد مقعد", "تعارض", "فشل", "مكرر", "مسجل مسبقا", "مسجل مسبقاً",
               "لا يمكن", "خطأ", "rejected")


def _split_code(course_no):
    m = re.match(r"^\s*([A-Za-z\u0621-\u064A]+)\s*(\d+[A-Za-z\u0621-\u064A]?)\s*$", course_no.strip())
    if m:
        return m.group(1).upper(), m.group(2).upper()
    return "", course_no.strip().upper()


def _detect_form(page):
    """يرجع dict: course / course_no2 / section / captcha / req"""
    conf = _conf()
    course_item = conf.get("course_item") or page.item_by_label("رمز المساق", "رقم المساق", "المساق", "المادة")
    section_item = conf.get("section_item") or page.item_by_label("الشعبة", "رقم الشعبة", "الشعبة الدراسية")
    if not course_item:
        course_item = (page.item_by_name(r"(COURSE|CRS|CRE|SUBJ|MNEM|MNF).*(CODE|NO|NUM)") or
                       page.item_by_name(r"(CODE|CRS|COURSE)") or
                       page.item_by_label("المساق", "المادة"))
    if not section_item:
        section_item = page.item_by_name(r"(SECTION|SEC|SHN|CLASS_?NO|SHABA)")
    captcha_item = conf.get("captcha_item") or page.captcha_item()
    submit_req = conf.get("submit_request") or page.request_by_text(
        "تسجيل", "إضافة", "اضافة", "حفظ", "add", "submit")

    # لو الصفحة فيها حقلين: رمز المساق + رقم المساق
    course_no2 = conf.get("course_no2_item")
    if course_item and not course_no2:
        m = re.match(r"^(P\d+)_(.+?)_(CODE|CRS|SYMBOL)$", course_item, re.I)
        if m:
            course_no2 = page.item_by_name(rf"^{m.group(1)}_{m.group(2)}_(NO|NUM|NUMBER)$")
        else:
            m = re.match(r"^(P\d+)_(.+?)_(NO|NUM)$", course_item, re.I)
            if m:
                cand = page.item_by_name(rf"^{m.group(1)}_{m.group(2)}_(CODE|CRS|SYMBOL)$")
                if cand:
                    course_no2, course_item = course_item, cand
    return {
        "course": course_item,
        "course_no2": course_no2,
        "section": section_item,
        "captcha": captcha_item,
        "req": submit_req,
    }


_CLOSED_WORDS = ("التسجيل مغلق", "التسجيل غير متاح", "التسجيل غير مفعل", "التسجيل مو فاتح",
                 "لم يفتح التسجيل", "التسجيل مسكر", "registration is closed",
                 "registration is not open", "فترة التسجيل")


def _is_closed_page(page, html_text=None):
    """صفحة تسجيل المواد بتطلع فاضية (بس القائمة الجانبية) لما التسجيل مسكّر."""
    body = page.body_text or ""
    if any(w in body for w in _CLOSED_WORDS):
        return True
    items = page.form_items() or {}
    pk = str(page.page_key or "")
    if pk.isdigit():
        mine = [k for k in items if k.startswith(f"P{pk}_")]
    else:
        mine = list(items)
    if mine:
        return False
    low = (html_text if html_text is not None else (page.html or "")).lower()
    if re.search(r"<select\b", low) or re.search(r"<textarea\b", low):
        return False
    # عناصر خاصة بهاي الصفحة (P<رقم الصفحة>_...) معناه الصفحة مو فاضية
    if pk.isdigit():
        if re.search(rf"""(?:id|name)\s*=\s*["']p{pk}_""", low):
            return False
    elif re.search(r"""(?:id|name)\s*=\s*["']p\d+_""", low):
        return False
    return True


def _pick_option(page, item, want):
    opts = page.options.get(item) or []
    want_s = str(want).strip()
    for oval, otext in opts:
        if want_s.upper() == str(oval).strip().upper():
            return oval
    for oval, otext in opts:
        if want_s.upper() in (str(oval) + " " + str(otext)).upper():
            return oval
    return None


def _fill_values(page, form, course_no, section_no):
    """يحط رمز المادة + رقم الشعبة (حقل كتابة أو قائمة)."""
    vals = {}
    sym, num = _split_code(course_no)
    pairs = []
    if form.get("course_no2"):
        pairs = [(form["course_no2"], num), (form["course"], sym)]
    elif form.get("course"):
        pairs = [(form["course"], f"{sym} {num}".strip() if sym else num)]
    if form.get("section"):
        pairs.append((form["section"], str(section_no)))

    for item, want in pairs:
        if not item:
            continue
        if item in page.options:
            hit = _pick_option(page, item, want)
            if hit is None:
                rest = [o[0] for o in page.options[item] if o[0]]
                hit = rest[0] if rest else ""
            vals[item] = hit
        else:
            vals[item] = str(want)
    return vals


def register_one_sync(acc, course_no, section_no, max_tries=8):
    """يحاول يسجل مادة واحدة، ويرجع {"status": "ok|fail|uncertain|expired|notfound", "note": ...}"""
    if DEMO:
        return {"status": "ok", "note": "وضع تجريبي"}
    session = make_session(acc)
    sid = acc["session_id"]
    conf = _conf()
    pm, reg_no = _resolve_pages(session, sid, "reg")
    if pm is None:
        return {"status": "expired", "note": "الجلسة منتهية"}
    reg_no = conf.get("reg_page") or reg_no
    if not reg_no:
        return {"status": "notfound", "note": "ما لقيت صفحة تسجيل المواد — شغّل /diag"}
    r_url = _open_url(pm, reg_no, sid)

    note = ""
    for attempt in range(1, max_tries + 1):
        r = session.get(r_url, timeout=TIMEOUT)
        if r.status_code != 200 or _is_login_wall(r.text):
            return {"status": "expired", "note": "الجلسة منتهية"}
        page = ApexPage(r.text, r.url, str(reg_no))
        form = _detect_form(page)
        if not form.get("course"):
            if _is_closed_page(page, r.text):
                return {"status": "closed", "note": "التسجيل مو فاتح حالياً"}
            return {"status": "notfound", "note": "ما عرفت حقل المادة — شغّل /diag"}
        overrides = _fill_values(page, form, course_no, section_no)
        cap_item = form.get("captcha")
        req = form.get("req")

        if cap_item:
            code = fetch_captcha_code(session, page)
            if not code:
                note = "ما قدرت أقرأ الكابتشا"
                time.sleep(0.4)
                continue
            overrides[cap_item] = code

        resp = apex_submit(session, page, overrides, req, str(reg_no))
        txt = text_of(_flatten_resp(resp.text))

        if any(w in txt for w in _CAPTCHA_ERR):
            note = "الكابتشا غلط"
            time.sleep(0.4)
            continue

        if any(w in txt for w in _OK_WORDS):
            return {"status": "ok", "note": "تم التسجيل", "tries": attempt}

        if any(w in txt for w in _FAIL_WORDS):
            # نقتطع جملة قصيرة من الرسالة
            snippet = ""
            for w in _FAIL_WORDS:
                i = txt.find(w)
                if i >= 0:
                    snippet = txt[max(0, i - 40): i + 90].strip()
                    break
            return {"status": "fail", "note": snippet[:180] or "رفض الموقع الطلب", "tries": attempt}

        # ما في كلمة واضحة: نتأكد إذا المادة ظهرت بصفحة المواد المسجلة
        try:
            r2 = session.get(r_url, timeout=TIMEOUT)
            tok = (course_no.upper().split()[-1] if " " in course_no.strip() else course_no.upper())
            if r2.status_code == 200 and tok in r2.text.upper():
                return {"status": "uncertain", "note": "أرسل الطلب والمادة ظاهرة بالصفحة — تأكد بنفسك", "tries": attempt}
        except Exception:
            pass
        note = "رد غير واضح من الموقع"
        time.sleep(0.3)
    return {"status": "fail", "note": note or "ما نجح بعد ٨ محاولات"}


def reg_open_sync(acc):
    """True = التسجيل فاتح · False = مسكّر · None = الجلسة منتهية / مشكلة."""
    if DEMO or not acc or not acc.get("session_id"):
        return None
    try:
        session = make_session(acc)
        sid = acc["session_id"]
        pm, reg_no = _resolve_pages(session, sid, "reg")
        if pm is None:
            return None
        reg_no = _conf().get("reg_page") or reg_no
        if not reg_no:
            return None
        r = session.get(_open_url(pm, reg_no, sid), timeout=TIMEOUT)
        if r.status_code != 200 or _is_login_wall(r.text):
            return None
        page = ApexPage(r.text, r.url, str(reg_no))
        if _detect_form(page).get("course"):
            return True
        if _is_closed_page(page, r.text):
            return False
        return None
    except Exception as exc:
        logger.debug("reg_open check failed: %s", type(exc).__name__)
        return None


def regw_all():
    out = {}
    with _conn() as c:
        for r in c.execute("SELECT k, v FROM meta WHERE k LIKE 'regw:%'"):
            out[r["k"][5:]] = r["v"]
    return out


def regw_set(uid, sid, on=True, last=None):
    k = f"regw:{uid}:{sid}"
    if on:
        _meta_set(k, str(last if last is not None else 0.0))
    else:
        with _db_lock:
            with _conn() as c:
                c.execute("DELETE FROM meta WHERE k=?", (k,))


# ====================================================================
# تجديد الجلسة / OTP
# ====================================================================

async def _ans(q, *args, **kwargs):
    try:
        await q.answer(*args, **kwargs)
    except Exception:
        pass


def _pretty_account(acc):
    return f"{_html.escape(acc.get('label') or 'حساب')} — <code>{_html.escape(str(acc['sid']))}</code>"


async def _ask_otp(update, context, pend):
    _PENDING[update.effective_user.id] = pend
    kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="x_cancel")]]
    await update.effective_message.reply_text(
        "📩 وصلك رمز التحقق (OTP) من الجامعة؟\nاكتبه هون هلق (أرقام فقط).\n"
        "<i>الرمز صالح لهالمحاولة بس.</i>",
        reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.HTML,
    )


async def _finish_login(update, context, pend, result):
    uid = update.effective_user.id
    sid = pend["sid"]
    if result.get("status") == "SUCCESS":
        save_account(uid, sid, pend.get("label") or (get_account(uid, sid) or {}).get("label", ""),
                     pend.get("password", ""), result)
        _PENDING.pop(uid, None)
        kb = [[InlineKeyboardButton("📊 العلامات", callback_data=f"x_g:{sid}"),
               InlineKeyboardButton("📝 تسجيل المواد", callback_data=f"x_reg:{sid}")],
              [InlineKeyboardButton("👥 حساباتي", callback_data="x_accounts")]]
        await update.effective_message.reply_text(
            f"✅ تم ربط الحساب وحفظ الجلسة.\n👤 {pend.get('label') or ''} — <code>{_html.escape(sid)}</code>",
            reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.HTML)
        return
    err = result.get("error") or "تعذر تأكيد الدخول"
    if result.get("status") == "INVALID_OTP":
        pend["attempts"] = pend.get("attempts", 0) + 1
        if pend["attempts"] < 3:
            await update.effective_message.reply_text(f"⚠️ {_html.escape(err)}\nأعد كتابة الرمز أو اضغط إلغاء.")
            return
        _PENDING.pop(uid, None)
    await update.effective_message.reply_text(f"❌ {_html.escape(err)}")


# ====================================================================
# الواجهة (رسائل + أزرار)
# ====================================================================

def _kb_accounts(uid):
    rows, accs = [], list_accounts(uid)
    for a in accs:
        star = "⭐" if a["active"] else "▫️"
        rows.append([InlineKeyboardButton(
            f"{star} {a['label'] or a['sid']} · {a['sid']}", callback_data=f"x_pick:{a['sid']}")])
    rows.append([InlineKeyboardButton("➕ إضافة حساب جامعي", callback_data="x_acc_add")])
    rows.append([InlineKeyboardButton("🔙 القائمة", callback_data="x_home")])
    return InlineKeyboardMarkup(rows)


async def show_accounts(update, context):
    uid = update.effective_user.id
    accs = list_accounts(uid)
    if not accs:
        text = ("👥 <b>حساباتي الجامعية</b>\n\nما في ولا حساب مربوط بعد.\n"
                "اضغط «➕ إضافة حساب جامعي» وببعتلك خطوات الربط (رقم جامعي + باسورد + OTP).")
    else:
        lines = ["👥 <b>حساباتي الجامعية</b>", ""]
        for a in accs:
            star = "⭐" if a["active"] else "▫️"
            lines.append(f"{star} <b>{_html.escape(a['label'] or 'حساب')}</b> — <code>{a['sid']}</code>")
        lines += ["", "اضغط على الحساب لتفعيله، أو أضف حساب جديد 👇"]
        text = "\n".join(lines)
    kb = _kb_accounts(uid)
    if update.callback_query:
        await _ans(update.callback_query)
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except Exception:
            pass
    await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def _kb_account(uid, sid):
    rows = [
        [InlineKeyboardButton("📊 العلامات", callback_data=f"x_g:{sid}"),
         InlineKeyboardButton("📝 تسجيل المواد", callback_data=f"x_reg:{sid}")],
        [InlineKeyboardButton("👁️ مراقبة المواد", callback_data=f"x_w:{sid}"),
         InlineKeyboardButton("🔄 تجديد الجلسة", callback_data=f"x_rn:{sid}")],
        [InlineKeyboardButton("🗑️ حذف الحساب", callback_data=f"x_del:{sid}")],
        [InlineKeyboardButton("👥 كل الحسابات", callback_data="x_accounts")],
    ]
    return InlineKeyboardMarkup(rows)


async def show_account(update, context, sid):
    uid = update.effective_user.id
    acc = get_account(uid, sid)
    if not acc:
        await show_accounts(update, context)
        return
    q = update.callback_query
    if q:
        await _ans(q)
    text = (f"🎓 <b>{_html.escape(acc['label'] or 'حساب')}</b>\n"
            f"🆔 <code>{acc['sid']}</code>\n"
            f"🔑 الجلسة: {'🟢 نشطة' if acc['session_id'] else '🔴 غير مربوطة'}\n\n"
            "اختار شو بدك تعمل:")
    kb = _kb_account(uid, sid)
    if q:
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except Exception:
            pass
    await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def _kb_queue(uid, sid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة مواد", callback_data=f"x_add:{sid}"),
         InlineKeyboardButton("🚀 ابدأ التسجيل", callback_data=f"x_go:{sid}")],
        [InlineKeyboardButton("🔔 بلّغني لما يفتح التسجيل", callback_data=f"x_rw:{sid}")],
        [InlineKeyboardButton("🧹 تفريغ القائمة", callback_data=f"x_clr:{sid}")],
        [InlineKeyboardButton("🔙 رجوع", callback_data=f"x_acc:{sid}")],
    ])


def _render_queue(uid, sid, acc):
    items = queue_list(uid, sid)
    lines = [f"📝 <b>تسجيل المواد</b> — {_html.escape(acc.get('label') or acc['sid'])} (<code>{sid}</code>)", ""]
    if not items:
        lines.append("القائمة فاضية. اضغط «➕ إضافة مواد» واكتب لكل مادة:")
        lines.append("<code>CS 111L 4</code>  (رمز المادة + رقم الشعبة)")
    else:
        marks = {"pending": "⏳", "running": "⏳", "ok": "✅", "fail": "❌", "uncertain": "⚠️"}
        for it in items:
            m = marks.get(it["status"], "⏳")
            line = f"{m} <code>{_html.escape(it['course_no'])}</code> — شعبة <code>{_html.escape(str(it['section_no']))}</code>"
            if it.get("note") and it["status"] in ("fail", "uncertain"):
                line += f"\n    ↳ {_html.escape(it['note'][:140])}"
            lines.append(line)
    return "\n".join(lines)


async def show_queue(update, context, sid):
    uid = update.effective_user.id
    acc = get_account(uid, sid)
    if not acc:
        await show_accounts(update, context)
        return
    q = update.callback_query
    if q:
        await _ans(q)
    text = _render_queue(uid, sid, acc)
    kb = _kb_queue(uid, sid)
    if q:
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except Exception:
            pass
    await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


# ====================================================================
# تنفيذ التسجيل (متسلسل مادة مادة مع تحديث الرسالة)
# ====================================================================

async def run_registration(update, context, sid):
    uid = update.effective_user.id
    acc = get_account(uid, sid)
    q = update.callback_query
    if q:
        await _ans(q)
    if not acc:
        await show_accounts(update, context)
        return
    if uid in _RUNNING:
        await update.effective_message.reply_text("⏳ في تسجيل شغال هلق، خلصه الأول.")
        return
    pending = [it for it in queue_list(uid, sid)]
    if not pending:
        await update.effective_message.reply_text("القائمة فاضية — ضيف مواد أول.")
        return
    _RUNNING.add(uid)
    msg = update.callback_query.message if update.callback_query else update.effective_message
    try:
        for it in pending:
            queue_set(it["id"], "running", "")
            try:
                await msg.edit_text(_render_queue(uid, sid, acc), reply_markup=_kb_queue(uid, sid),
                                    parse_mode=ParseMode.HTML)
            except Exception:
                pass
            res = await asyncio.to_thread(register_one_sync, acc, it["course_no"], str(it["section_no"]))
            st = res.get("status")
            note = res.get("note", "")
            if st == "closed":
                queue_set(it["id"], "pending", "التسجيل مو فاتح")
                regw_set(uid, sid, True)
                await msg.edit_text(
                    _render_queue(uid, sid, acc) +
                    "\n\n🔒 <b>التسجيل مو فاتح حالياً</b> — الصفحة فاضية من الموقع نفسه.\n"
                    "ما ضاع شي: المواد محفوظة عندك، وفعّلت المراقبة ✅\n"
                    "أول ما يفتح التسجيل برن عليك وبرسلك زر «روح سجّل» 🚀",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔙 رجوع للقائمة", callback_data=f"x_reg:{sid}")]]),
                    parse_mode=ParseMode.HTML)
                return
            if st == "expired":
                queue_set(it["id"], "pending", "الجلسة منتهية")
                await msg.edit_text(
                    _render_queue(uid, sid, acc) +
                    "\n\n🔴 <b>الجلسة خلصت</b> — جدّد الجلسة أول وبعدين اضغط «ابدأ التسجيل».",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔄 تجديد الجلسة", callback_data=f"x_rn:{sid}")],
                        [InlineKeyboardButton("🔙 رجوع", callback_data=f"x_reg:{sid}")]]),
                    parse_mode=ParseMode.HTML)
                return
            if st == "ok":
                queue_set(it["id"], "ok", note, res.get("tries", 0))
            elif st == "uncertain":
                queue_set(it["id"], "uncertain", note, res.get("tries", 0))
            else:
                queue_set(it["id"], "fail", note, res.get("tries", 0))
            try:
                await msg.edit_text(_render_queue(uid, sid, acc), reply_markup=_kb_queue(uid, sid),
                                    parse_mode=ParseMode.HTML)
            except Exception:
                pass
            await asyncio.sleep(0.4)
        ok = sum(1 for i in queue_list(uid, sid) if i["status"] == "ok")
        tot = len(queue_list(uid, sid))
        await msg.edit_text(_render_queue(uid, sid, acc) + f"\n\n📊 خلصنا: <b>{ok}/{tot}</b> مسجّلة ✅",
                            reply_markup=_kb_queue(uid, sid), parse_mode=ParseMode.HTML)
    finally:
        _RUNNING.discard(uid)


# ====================================================================
# المراقبة الدورية لكل الحسابات
# ====================================================================

async def watch_job(context):
    rows = watch_all()
    if not rows or DEMO:
        return
    by_acc = {}
    for r in rows:
        by_acc.setdefault((r["uid"], r["sid"]), []).append(r)
    for (uid, sid), items in by_acc.items():
        acc = get_account(uid, sid)
        if not acc or not acc["session_id"]:
            continue
        usd = user_session_data(acc)
        for it in items:
            try:
                res = await asyncio.to_thread(
                    _scraper._sync_check_course, it["course_no"], it["section_no"], "", True, usd)
            except Exception as exc:
                logger.debug("watch check failed: %s", type(exc).__name__)
                continue
            if res.raw_status in ("SESSION_EXPIRED", "ERROR"):
                continue
            seats = int(res.available_seats or 0)
            old = int(it["last_seats"] if it["last_seats"] is not None else -1)
            if seats != old:
                with _db_lock:
                    with _conn() as c:
                        c.execute("UPDATE watch SET last_seats=?, last_status=? WHERE id=?",
                                  (seats, res.raw_status, it["id"]))
                if seats > 0 and old <= 0:
                    try:
                        await context.bot.send_message(
                            uid,
                            f"🟢 <b>مقعد فاضي!</b>\n{_html.escape(acc.get('label') or sid)} — "
                            f"<code>{_html.escape(it['course_no'])}</code> شعبة {_html.escape(str(it['section_no']))}\n"
                            f"المقاعد: <b>{seats}</b> · {_html.escape(res.course_name or '')}",
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                "📝 سجّلها الآن", callback_data=f"x_reg:{sid}")]]))
                    except Exception as exc:
                        logger.debug("watch notify failed: %s", type(exc).__name__)


async def regwatch_job(context):
    """يفحص صفحة التسجيل لحسابات طلبوا «بلّغني لما يفتح»."""
    if DEMO:
        return
    subs = regw_all()
    if not subs:
        return
    now = time.time()
    for key, last in list(subs.items()):
        uid_s, _, sid = key.partition(":")
        try:
            uid = int(uid_s)
            last = float(last or 0)
        except Exception:
            continue
        if now - last < 150:
            continue
        acc = get_account(uid, sid)
        if not acc or not acc.get("session_id"):
            continue
        regw_set(uid, sid, True, last=now)
        st = await asyncio.to_thread(reg_open_sync, acc)
        if st is not True:
            continue
        regw_set(uid, sid, False)
        try:
            await context.bot.send_message(
                uid,
                f"🔔 <b>التسجيل فتح!</b>\n"
                f"🎓 {_html.escape(acc.get('label') or sid)} — <code>{_html.escape(sid)}</code>\n"
                "ادخل على «📝 تسجيل المواد» واضغط «🚀 ابدأ التسجيل» بسرعة 🏃‍♂️",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    "📝 روح سجّل المواد", callback_data=f"x_reg:{sid}")]]))
        except Exception as exc:
            logger.debug("reg open notify failed: %s", type(exc).__name__)


# ====================================================================
# /diag — تشخيص الصفحات
# ====================================================================

def diag_sync(acc):
    session = make_session(acc)
    sid = acc["session_id"]
    pm = discover_pages(session, sid)
    if pm is None:
        return {"error": "expired"}
    grades, reg = classify_pages(pm)
    if not grades:
        grades = _probe_from_home(session, sid, "grades", pm) or _probe_aliases(session, sid, "grades", pm)
    if not reg:
        reg = _probe_from_home(session, sid, "reg", pm) or _probe_aliases(session, sid, "reg", pm)
    try:
        _meta_set(PAGES_KEY, json.dumps(pm, ensure_ascii=False))
    except Exception:
        pass
    files = {}
    for key, label in ((grades, "grades"), (reg, "reg")):
        if key:
            try:
                r = session.get(_open_url(pm, key, sid), timeout=TIMEOUT)
                p = ApexPage(r.text, r.url, str(key))
                files[label] = {
                    "html": r.text,
                    "items": list(p.form_items().keys()),
                    "selects": {k: [o[0] for o in v][:20] for k, v in p.options.items()},
                    "labels": p.labels,
                    "placeholders": p.placeholders,
                    "requests": p.requests[:20],
                }
            except Exception as exc:
                files[label] = {"error": type(exc).__name__}
    return {"pages": pm, "grades_page": grades, "reg_page": reg, "files": files}


# ====================================================================
# Handlers
# ====================================================================

def _allowed(uid):
    if _check_access is None:
        return True
    try:
        ok = _check_access(uid)
        return ok[0] if isinstance(ok, tuple) else bool(ok)
    except Exception:
        return True


def _need_access(update):
    if not _allowed(update.effective_user.id):
        return True
    return False


async def cmd_accounts(update, context):
    if _need_access(update):
        return
    await show_accounts(update, context)


async def cmd_grades(update, context):
    if _need_access(update):
        return
    uid = update.effective_user.id
    parts = (update.message.text or "").split()
    acc = get_account(uid, parts[1]) if len(parts) > 1 else get_active_account(uid)
    if not acc:
        await update.message.reply_text("ما في حساب مربوط — ابدأ بـ /accounts")
        return
    await _do_grades(update.effective_message, acc, update)


async def _do_grades(message, acc, update):
    wait = await message.reply_text("📊 جاري فتح صفحة العلامات وحل الكابتشا...")
    res = await asyncio.to_thread(grades_sync, acc)
    if res.get("ok"):
        body = "\n".join(res.get("lines", [])[:60])
        await wait.edit_text(
            f"📊 <b>علامات</b> — {_html.escape(acc['label'] or acc['sid'])}\n\n{body}",
            parse_mode=ParseMode.HTML)
        return
    err = res.get("error")
    if err == "expired":
        await wait.edit_text(
            "🔴 الجلسة خلصت — اضغط تجديد واكتب رمز الـ OTP.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "🔄 تجديد الجلسة", callback_data=f"x_rn:{acc['sid']}")]]),
            parse_mode=ParseMode.HTML)
    elif err == "no_grades_page":
        await wait.edit_text("ما لقيت صفحة العلامات — شغّل /diag وبعتلي الناتج.")
    elif err == "no_table":
        await wait.edit_text("فتحت الصفحة بس ما لقيت جدول علامات — شغّل /diag وبعتلي الناتج.")
    else:
        await wait.edit_text(f"⚠️ ما زبطت: {_html.escape(str(err))}", parse_mode=ParseMode.HTML)


async def cmd_reg(update, context):
    if _need_access(update):
        return
    uid = update.effective_user.id
    parts = (update.message.text or "").split()
    acc = get_account(uid, parts[1]) if len(parts) > 1 else get_active_account(uid)
    if not acc:
        await update.message.reply_text("ما في حساب مربوط — ابدأ بـ /accounts")
        return
    await update.message.reply_text(_render_queue(uid, acc["sid"], acc),
                                    reply_markup=_kb_queue(uid, acc["sid"]), parse_mode=ParseMode.HTML)


async def cmd_diag(update, context):
    if _need_access(update):
        return
    uid = update.effective_user.id
    acc = get_active_account(uid)
    if not acc:
        await update.message.reply_text("ما في حساب مربوط — ابدأ بـ /accounts")
        return
    wait = await update.message.reply_text("🔎 جاري فحص صفحات البوابة... (بدها شوي)")
    res = await asyncio.to_thread(diag_sync, acc)
    if res.get("error") == "expired":
        await wait.edit_text("🔴 الجلسة خلصت — اضغط تجديد من /accounts.")
        return
    pm = res["pages"]
    lines = ["🔎 <b>نتيجة التشخيص</b>", ""]
    def _diag_key(kv):
        k = str(kv[0])
        return (0, int(k), "") if k.isdigit() else (1, 0, k)

    for n, info in sorted(pm.items(), key=_diag_key):
        if not info.get("title") and not info.get("buttons"):
            continue
        lines.append(f"<b>{n}</b> · {_html.escape(info.get('title', '')[:50])} · "
                     f"{_html.escape(' / '.join(info.get('buttons', []))[:70])}")
    lines += ["", f"صفحة العلامات: <b>{res.get('grades_page')}</b>",
              f"صفحة التسجيل: <b>{res.get('reg_page')}</b>"]
    await wait.edit_text("\n".join(lines)[:3900], parse_mode=ParseMode.HTML)

    for label, info in (res.get("files") or {}).items():
        if not info.get("html"):
            continue
        head = (f"{label}\nitems: {info.get('items')}\nlabels: {info.get('labels')}\n"
                f"placeholders: {info.get('placeholders')}\nrequests: {info.get('requests')}\n"
                f"selects: {info.get('selects')}")
        await wait.reply_text(head[:3800])
        buf = io.BytesIO(info["html"].encode("utf-8"))
        buf.name = f"{label}.html"
        try:
            await wait.reply_document(buf, filename=f"{label}.html")
        except Exception as exc:
            logger.debug("diag doc failed: %s", type(exc).__name__)


async def on_callback(update, context):
    q = update.callback_query
    data = q.data or ""
    uid = update.effective_user.id
    if not data.startswith("x_"):
        return
    if _need_access(update):
        await _ans(q, "⛔", show_alert=True)
        raise ApplicationHandlerStop

    if data == "x_accounts":
        await show_accounts(update, context)
    elif data == "x_grades_menu":
        acc = get_active_account(uid)
        await _ans(q, "📊 جاري...")
        if not acc:
            await q.message.reply_text("ما في حساب مربوط — اضغط 👥 حساباتي وأضف حساب.")
        else:
            await _do_grades(q.message, acc, update)
    elif data == "x_reg_menu":
        acc = get_active_account(uid)
        await _ans(q)
        if not acc:
            await q.message.reply_text("ما في حساب مربوط — اضغط 👥 حساباتي وأضف حساب.")
        else:
            await q.message.reply_text(_render_queue(uid, acc["sid"], acc),
                                       reply_markup=_kb_queue(uid, acc["sid"]), parse_mode=ParseMode.HTML)
    elif data == "x_home":
        await _ans(q)
        await q.message.reply_text("استخدم /accounts للرجوع للحسابات.")
    elif data == "x_acc_add":
        _STATE[uid] = {"flow": "add_account"}
        await _ans(q)
        await q.message.reply_text(
            "➕ <b>إضافة حساب جامعي</b>\n\nاكتب بسطر واحد وبالترتيب:\n"
            "<code>اللقب | الرقم الجامعي | كلمة المرور</code>\n\nمثال:\n"
            "<code>أنا | 2024123456 | 123456</code>\n<i>(/cancel للإلغاء)</i>",
            parse_mode=ParseMode.HTML)
    elif data.startswith("x_pick:"):
        sid = data.split(":", 1)[1]
        set_active(uid, sid)
        await show_account(update, context, sid)
    elif data.startswith("x_acc:"):
        await show_account(update, context, data.split(":", 1)[1])
    elif data.startswith("x_g:"):
        sid = data.split(":", 1)[1]
        acc = get_account(uid, sid)
        await _ans(q, "📊 جاري...")
        if acc:
            await _do_grades(q.message, acc, update)
    elif data.startswith("x_reg:"):
        await show_queue(update, context, data.split(":", 1)[1])
    elif data.startswith("x_add:"):
        sid = data.split(":", 1)[1]
        _STATE[uid] = {"flow": "reg_add", "sid": sid}
        await _ans(q)
        await q.message.reply_text(
            "✍️ اكتب المواد، كل مادة بسطر:\n<code>CS 111L 4</code>\n<code>FT 200 2</code>\n\n"
            "<i>(رمز المادة + رقم الشعبة) — /cancel للإلغاء</i>", parse_mode=ParseMode.HTML)
    elif data.startswith("x_go:"):
        await run_registration(update, context, data.split(":", 1)[1])
    elif data.startswith("x_rw:"):
        sid = data.split(":", 1)[1]
        regw_set(uid, sid, True)
        await _ans(q, "🔔 تمام")
        await q.message.reply_text(
            "🔔 <b>تمام</b> — رح أفحص صفحة التسجيل كل كم دقيقة،\n"
            "وأول ما يفتح برن عليك برسالة وزر «روح سجّل» 🚀",
            parse_mode=ParseMode.HTML)
    elif data.startswith("x_clr:"):
        queue_clear(uid, data.split(":", 1)[1])
        await _ans(q, "🧹 تفريغ")
        await show_queue(update, context, data.split(":", 1)[1])
    elif data.startswith("x_del:"):
        sid = data.split(":", 1)[1]
        delete_account(uid, sid)
        await _ans(q, "🗑️ حذف")
        await show_accounts(update, context)
    elif data.startswith("x_rn:"):
        sid = data.split(":", 1)[1]
        acc = get_account(uid, sid)
        if not acc or not acc.get("password"):
            await _ans(q, "ما في باسورد محفوظ — أضف الحساب من جديد", show_alert=True)
        else:
            await _ans(q, "🔄 تجديد الجلسة...")
            await q.message.reply_text("⏳ جاري تجديد جلسة الدخول...")
            res = await asyncio.to_thread(login_student_step1, acc["sid"], acc["password"])
            if res.get("status") == "OTP_REQUIRED":
                pend = {"kind": "otp", "sid": acc["sid"], "password": acc["password"],
                        "label": acc.get("label", ""), "session": res["session"],
                        "session_id": res["session_id"], "otp_tokens": res["otp_tokens"],
                        "deadline": time.time() + 600, "attempts": 0}
                await _ask_otp(update, context, pend)
            elif res.get("status") == "SUCCESS":
                save_account(uid, acc["sid"], acc.get("label", ""), acc["password"], res)
                await q.message.reply_text("✅ الجلسة تجددت.")
            else:
                await q.message.reply_text(f"❌ {_html.escape(res.get('error') or 'تعذر الدخول')}")
    elif data.startswith("x_w:"):
        sid = data.split(":", 1)[1]
        _STATE[uid] = {"flow": "watch_add", "sid": sid}
        await _ans(q)
        await q.message.reply_text("👁️ اكتب مواد المراقبة، كل مادة بسطر: <code>CS 111L 4</code>",
                                    parse_mode=ParseMode.HTML)
    elif data == "x_cancel":
        _STATE.pop(uid, None)
        _PENDING.pop(uid, None)
        await _ans(q, "تم الإلغاء")
    raise ApplicationHandlerStop


def _parse_courses(text):
    out = []
    for line in text.splitlines():
        line = line.strip().replace("،", " ").replace(",", " ").replace("|", " ").replace("-", " ")
        line = re.sub(r"\s+", " ", line)
        if not line:
            continue
        m = re.match(r"^([A-Za-z\u0621-\u064A]{2,6})\s*(\d{2,4}[A-Za-z\u0621-\u064A]?)\s+(\d{1,3})$", line)
        if m:
            out.append((f"{m.group(1).upper()} {m.group(2).upper()}", m.group(3)))
            continue
        parts = line.split(" ")
        if len(parts) == 2 and parts[0][:1].isalpha():
            out.append((parts[0].upper(), parts[1]))
            continue
        m2 = re.match(r"^(\S+)\s+(\S+)\s+(\S+)$", line)
        if m2:
            out.append((f"{m2.group(1).upper()} {m2.group(2).upper()}", m2.group(3)))
    return out


async def cmd_cancel(update, context):
    uid = update.effective_user.id
    if uid in _STATE or uid in _PENDING:
        _STATE.pop(uid, None)
        _PENDING.pop(uid, None)
        await update.message.reply_text("تم الإلغاء.")
        raise ApplicationHandlerStop


async def on_text(update, context):
    uid = update.effective_user.id
    text = (update.message.text or "").strip()

    # 1) بانتظار رمز OTP
    pend = _PENDING.get(uid)
    if pend:
        if text.lower() in ("/cancel", "cancel", "الغاء", "إلغاء"):
            _PENDING.pop(uid, None)
            await update.message.reply_text("تم الإلغاء.")
            raise ApplicationHandlerStop
        if not (text.isdigit() and 4 <= len(text) <= 8):
            await update.message.reply_text("ابعت رمز التحقق فقط (أرقام 4-8)، أو /cancel.")
            raise ApplicationHandlerStop
        if time.time() > pend.get("deadline", 0):
            _PENDING.pop(uid, None)
            await update.message.reply_text("انتهت مهلة الرمز — أعد المحاولة.")
            raise ApplicationHandlerStop
        try:
            await update.message.delete()
        except Exception:
            pass
        wait = await update.effective_message.reply_text("⏳ جاري تأكيد الرمز...")
        res = await asyncio.to_thread(login_student_step2_otp, pend["session"], pend["session_id"],
                                      pend["otp_tokens"], text)
        await _finish_login(update, context, pend, res)
        try:
            await wait.delete()
        except Exception:
            pass
        raise ApplicationHandlerStop

    state = _STATE.get(uid)
    if not state:
        return
    flow = state.get("flow")

    if text.lower() in ("/cancel", "cancel", "الغاء", "إلغاء"):
        _STATE.pop(uid, None)
        await update.message.reply_text("تم الإلغاء.")
        raise ApplicationHandlerStop

    if flow == "add_account":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 2:
            parts = text.split()
        if len(parts) == 3:
            label, sid, pwd = parts
        elif len(parts) == 2:
            sid, pwd = parts
            label = f"حساب {_count_accounts(uid) + 1}"
        else:
            await update.message.reply_text("الكتابة غلط. ابعت: <code>اللقب | الرقم الجامعي | كلمة المرور</code>",
                                            parse_mode=ParseMode.HTML)
            raise ApplicationHandlerStop
        sid = "".join(ch for ch in sid if ch.isalnum())
        if len(sid) < 5:
            await update.message.reply_text("الرقم الجامعي مش صحيح.")
            raise ApplicationHandlerStop
        _STATE.pop(uid, None)
        wait = await update.message.reply_text("⏳ جاري الدخول لبوابة الجامعة...")
        try:
            await update.message.delete()
        except Exception:
            pass
        res = await asyncio.to_thread(login_student_step1, sid, pwd)
        if res.get("status") == "OTP_REQUIRED":
            pend = {"kind": "otp", "sid": sid, "password": pwd, "label": label,
                    "session": res["session"], "session_id": res["session_id"],
                    "otp_tokens": res["otp_tokens"], "deadline": time.time() + 600, "attempts": 0}
            await wait.edit_text("📨 الجامعة طلبت رمز تحقق (OTP) عالإيميل.")
            await _ask_otp(update, context, pend)
        elif res.get("status") == "SUCCESS":
            await _finish_login(update, context, {"sid": sid, "label": label, "password": pwd}, res)
            try:
                await wait.delete()
            except Exception:
                pass
        else:
            await wait.edit_text(f"❌ {_html.escape(res.get('error') or 'تعذر الدخول')}")
        raise ApplicationHandlerStop

    if flow == "reg_add":
        sid = state.get("sid")
        if not sid:
            _STATE.pop(uid, None)
            raise ApplicationHandlerStop
        items = _parse_courses(text)
        if not items:
            await update.message.reply_text(
                "ما فهمت عليك 🙂 اكتب كل مادة بسطر بالشكل: <code>CS 111L 4</code>", parse_mode=ParseMode.HTML)
            raise ApplicationHandlerStop
        for cno, sec in items:
            queue_add(uid, sid, cno, sec)
        _STATE.pop(uid, None)
        acc = get_account(uid, sid) or {"uid": uid, "sid": sid, "label": ""}
        await update.message.reply_text(
            f"✅ انضافت {len(items)} مادة.\n\n" + _render_queue(uid, sid, acc),
            reply_markup=_kb_queue(uid, sid), parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    if flow == "watch_add":
        sid = state.get("sid")
        items = _parse_courses(text)
        if not items:
            await update.message.reply_text("اكتب: <code>CS 111L 4</code>", parse_mode=ParseMode.HTML)
            raise ApplicationHandlerStop
        for cno, sec in items:
            watch_add(uid, sid, cno, sec)
        _STATE.pop(uid, None)
        lines = [f"👁️ <b>المراقبة</b> — <code>{sid}</code>", ""]
        for w in watch_list(uid, sid):
            lines.append(f"• <code>{w['course_no']}</code> شعبة {w['section_no']}")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    return


# ====================================================================
# setup
# ====================================================================

def setup(application, check_access=None):
    """تُستدعى مرة واحدة داخل build_application()."""
    global _check_access
    _check_access = check_access
    _init_db()

    g = -3
    application.add_handler(CommandHandler("accounts", cmd_accounts), group=g)
    application.add_handler(CommandHandler("grades", cmd_grades), group=g)
    application.add_handler(CommandHandler("reg", cmd_reg), group=g)
    application.add_handler(CommandHandler("diag", cmd_diag), group=g)
    application.add_handler(CommandHandler("cancel", cmd_cancel), group=g)
    application.add_handler(CallbackQueryHandler(on_callback, pattern=r"^x_"), group=g)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=g)

    try:
        interval = max(60, int(getattr(config, "CHECK_INTERVAL_SECONDS", 60)))
        application.job_queue.run_repeating(watch_job, interval=interval, first=30)
        application.job_queue.run_repeating(regwatch_job, interval=max(120, interval), first=60)
    except Exception as exc:
        logger.warning("watch job not scheduled: %s", type(exc).__name__)

    logger.info("student_extras ready")
