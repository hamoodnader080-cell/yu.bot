import asyncio
import logging
import json
import re
import threading
import time
from typing import Dict, Any, Optional, Tuple, List
import requests
from bs4 import BeautifulSoup
from config import (
    DEMO_MODE,
    USER_AGENT,
    REQUEST_TIMEOUT,
    YU_PORTAL_URL,
    SIS_SESSION_ID,
    SIS_SESSION_COOKIE,
    STUDENT_ID,
    STUDENT_PASSWORD,
    EMAIL_USER,
    EMAIL_PASSWORD,
    EMAIL_HOST,
    EMAIL_PORT
)
from email_otp import fetch_latest_yu_otp

logger = logging.getLogger(__name__)


class CourseCheckResult:
    def __init__(
        self,
        course_no: str,
        section_no: str,
        course_name: str = "",
        capacity: int = 0,
        registered: int = 0,
        available_seats: int = 0,
        is_available: bool = False,
        instructor: str = "غير محدد",
        schedule_time: str = "غير محدد",
        hall: str = "غير محدد",
        raw_status: str = "UNKNOWN",
        error_message: Optional[str] = None
    ):
        self.course_no = course_no
        self.section_no = str(section_no).strip()
        self.course_name = course_name
        self.capacity = capacity
        self.registered = registered
        self.available_seats = max(0, available_seats)
        self.is_available = is_available or (self.available_seats > 0)
        self.instructor = instructor
        self.schedule_time = schedule_time
        self.hall = hall
        self.raw_status = raw_status
        self.error_message = error_message

    def to_dict(self) -> Dict[str, Any]:
        return {
            "course_no": self.course_no,
            "section_no": self.section_no,
            "course_name": self.course_name,
            "capacity": self.capacity,
            "registered": self.registered,
            "available_seats": self.available_seats,
            "is_available": self.is_available,
            "instructor": self.instructor,
            "schedule_time": self.schedule_time,
            "hall": self.hall,
            "raw_status": self.raw_status,
            "error_message": self.error_message,
        }


def parse_course_symbol_and_num(course_input: str) -> Tuple[str, str]:
    """
    تحليل مدخل المساق وفصل الرمز عن الرقم:
    يدعم:
    - "CS 111L" -> ("CS", "111L")
    - "CS111L"  -> ("CS", "111L")
    - "FT 200"  -> ("FT", "200")
    - "ACC 101" -> ("ACC", "101")
    - "101330"  -> ("", "101330")
    """
    clean = course_input.strip().upper()
    
    # محاولة مطابقة مثل CS 111L أو CS111L أو FT 200 أو ريض 101
    match = re.match(r"^([A-Z\u0621-\u064A]+)\s*(\d+[A-Z\u0621-\u064A]?)$", clean)
    if match:
        return match.group(1), match.group(2)
    
    parts = clean.split()
    if len(parts) == 2:
        return parts[0], parts[1]
    
    return "", clean


class YarmoukScraper:
    """
    محرك فحص شواغر جامعة اليرموك الحي والمباشر 🎓
    يدعم:
    1. الفحص الحي المباشر لجميع شعب ومقاعد جامعة اليرموك
    2. الدخول التلقائي الذكي وتجديد التوكنز وجلسة Oracle APEX الحية باستمرار
    """

    def __init__(self):
        self._lock_guard = threading.Lock()
        self._session_locks = {}
        self.session = requests.Session()
        self.session_id = SIS_SESSION_ID or ""
        self.report_req_id = ""
        self.protected_val = ""
        self.salt_val = ""
        
        # إذا تم تمرير كوكي مبدئي
        if SIS_SESSION_COOKIE:
            for cookie in SIS_SESSION_COOKIE.split(";"):
                if "=" in cookie:
                    k, v = cookie.strip().split("=", 1)
                    self.session.cookies.set(k.strip(), v.strip(), domain="sis.yu.edu.jo")

    def auto_relogin(self) -> bool:
        """Renew only the configured central account, retaining its exact OTP session."""
        if DEMO_MODE:
            return True
        if not STUDENT_ID or not STUDENT_PASSWORD:
            return False
        requested_after = time.time()
        result = login_student_step1(STUDENT_ID, STUDENT_PASSWORD)
        if result.get("status") == "OTP_REQUIRED" and EMAIL_USER and EMAIL_PASSWORD:
            code, _ = fetch_latest_yu_otp(EMAIL_USER, EMAIL_PASSWORD, EMAIL_HOST, EMAIL_PORT,
                                        max_wait_seconds=60, not_before=requested_after)
            if code:
                result = login_student_step2_otp(result["session"], result["session_id"], result["otp_tokens"], code)
        if result.get("status") != "SUCCESS":
            pending = result.get("session")
            if pending:
                pending.close()
            return False
        self.session.cookies.clear()
        self.session.cookies.update(result["cookies"])
        self.session_id = result["session_id"]
        self.report_req_id = result["report_req_id"]
        self.protected_val = result["protected_val"]
        self.salt_val = result["salt_val"]
        return True

    async def check_course(
        self, 
        course_no: str, 
        section_no: str, 
        course_name: str = "",
        user_session_data: Optional[Dict[str, Any]] = None
    ) -> CourseCheckResult:
        """فحص حالة المادة والشعبة بشكل غير متزامن (مع دعم جلسة الطالب الخاصة إن وجدت)"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._sync_check_course, course_no, section_no, course_name, True, user_session_data)

    def _sync_check_course(self, course_no, section_no, course_name="", retry_on_fail=True, user_session_data=None):
        if DEMO_MODE:
            return CourseCheckResult(course_no, str(section_no), course_name or course_no,
                                     available_seats=1, raw_status="DEMO_OPEN")
        key = (user_session_data.get("user_id"), user_session_data.get("student_id")) if user_session_data else ("central",)
        with self._lock_guard:
            lock = self._session_locks.setdefault(key, threading.RLock())
        with lock:
            return self._check_course_locked(course_no, section_no, course_name, retry_on_fail, user_session_data)

    def _check_course_locked(
        self, 
        course_no: str, 
        section_no: str, 
        course_name: str = "", 
        retry_on_fail: bool = True,
        user_session_data: Optional[Dict[str, Any]] = None
    ) -> CourseCheckResult:
        # إذا تم تمرير جلسة خاصة بالطالب وكانت مكتملة
        target_session = self.session
        target_session_id = self.session_id
        target_report_req_id = self.report_req_id
        target_protected_val = self.protected_val
        target_salt_val = self.salt_val

        if user_session_data:
            if not user_session_data.get("session_id") or not user_session_data.get("report_req_id"):
                return CourseCheckResult(course_no, section_no, course_name, raw_status="SESSION_EXPIRED", error_message="جلسة حسابك غير مكتملة. أعد ربط حساب SIS.")
            u_sess = requests.Session()
            u_cookies = user_session_data.get("cookies") or {}
            for k, v in u_cookies.items():
                u_sess.cookies.set(k, v, domain="sis.yu.edu.jo")
            target_session = u_sess
            target_session_id = user_session_data["session_id"]
            target_report_req_id = user_session_data["report_req_id"]
            target_protected_val = user_session_data.get("protected_val") or ""
            target_salt_val = user_session_data.get("salt_val") or ""
        else:
            # استخدام الجلسة المركزية والتأكد من تهيئتها
            if not self.session_id or not self.report_req_id or not self.protected_val:
                if not self.auto_relogin():
                    if not DEMO_MODE:
                        return CourseCheckResult(
                            course_no=course_no,
                            section_no=section_no,
                            course_name=course_name or course_no,
                            raw_status="ERROR",
                            error_message="تعذر الاتصال ببوابة الجامعة SIS لتسجيل الدخول."
                        )
            target_session = self.session
            target_session_id = self.session_id
            target_report_req_id = self.report_req_id
            target_protected_val = self.protected_val
            target_salt_val = self.salt_val

        cre_code, cre_no = parse_course_symbol_and_num(course_no)
        sec_clean = str(section_no).strip()
        display_code = f"{cre_code} {cre_no}".strip() if cre_code else course_no.strip()

        ajax_url = f"{YU_PORTAL_URL}/ords/wwv_flow.ajax?p_context=sis/class-rooms-information/{target_session_id}"
        class_url = f"{YU_PORTAL_URL}/ords/r/sis/sis/class-rooms-information?session={target_session_id}"

        # تجهيز عناصر البحث
        search_text = ""
        if not cre_code and not cre_no:
            search_text = course_no

        payload = {
            "p_flow_id": "1010",
            "p_flow_step_id": "3",
            "p_instance": target_session_id,
            "p_debug": "",
            "p_request": target_report_req_id,
            "p_json": json.dumps({
                "pageItems": {
                    "itemsToSubmit": [
                        {"n": "P3_SEARCH", "v": search_text},
                        {"n": "P3_CRE_DSCP", "v": ""},
                        {"n": "P3_CRE_CODE", "v": cre_code},
                        {"n": "P3_CRE_NO", "v": str(cre_no)},
                        {"n": "P3_LTR_NAME", "v": ""}
                    ],
                    "protected": target_protected_val,
                    "rowVersion": "",
                    "formRegionChecksums": []
                },
                "salt": target_salt_val
            })
        }

        headers = {
            "Accept": "text/html, */*; q=0.01",
            "Accept-Language": "ar,en-US;q=0.7,en;q=0.3",
            "Connection": "keep-alive",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": YU_PORTAL_URL,
            "Referer": class_url,
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest"
        }

        try:
            resp = target_session.post(ajax_url, headers=headers, data=payload, timeout=REQUEST_TIMEOUT)
            
            session_expired = (resp.status_code in (401, 403) or
                               "session expired" in resp.text.lower() or
                               "P9999_USERNAME" in resp.text or "P9990_OTP_CODE" in resp.text)
            if session_expired:
                if user_session_data:
                    import database as db
                    uid = user_session_data.get("user_id")
                    student_id = user_session_data.get("student_id")
                    password = user_session_data.get("student_password")
                    if retry_on_fail and uid and student_id and password:
                        renewal = login_student_step1(student_id, password)
                        if renewal.get("status") == "SUCCESS":
                            db.save_user_sis_session(uid, student_id, password, renewal["session_id"], renewal["cookies"],
                                                     renewal["report_req_id"], renewal["protected_val"], renewal["salt_val"],
                                                     major_name=user_session_data.get("major_name", ""))
                            renewed = db.get_user_sis_account(uid, student_id)
                            return self._sync_check_course(course_no, section_no, course_name, False, renewed)
                        if renewal.get("session"):
                            renewal["session"].close()
                    if uid:
                        db.set_user_sis_session_expired(uid, student_id)
                    return CourseCheckResult(course_no, section_no, course_name, raw_status="SESSION_EXPIRED", error_message="انتهت جلسة حساب SIS. يرجى تجديد الربط.")
                if retry_on_fail and self.auto_relogin():
                    return self._sync_check_course(course_no, section_no, course_name, False)
                return CourseCheckResult(course_no, section_no, course_name, raw_status="SESSION_EXPIRED", error_message="تعذر تجديد جلسة بوابة الجامعة.")
            if resp.status_code != 200 or '"error"' in resp.text:
                return CourseCheckResult(course_no, section_no, course_name, raw_status="ERROR", error_message="تعذر الحصول على بيانات الجامعة حالياً. ستستمر إعادة المحاولة.")

            soup = BeautifulSoup(resp.text, "html.parser")
            tables = soup.find_all("table")

            # استخراج الصفوف
            matched_course_desc = ""
            recognized_report = False
            for table in tables:
                rows = table.find_all("tr")
                for row in rows:
                    cells = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
                    if len(cells) < 14:
                        continue

                    # استخراج الحقول بالترتيب
                    if cells[0] == "رمز المساق" or cells[4] == "الشعبة":
                        recognized_report = True
                        continue

                    row_code = re.sub(r"\s+", "", cells[0]).upper()
                    row_number = cells[1].strip().upper()
                    if re.fullmatch(r"[A-Z\u0621-\u064A]+", row_code) and re.fullmatch(r"\d+[A-Z\u0621-\u064A]?", row_number):
                        recognized_report = True
                    if row_number != cre_no.upper() or (cre_code and row_code != cre_code):
                        continue
                    matched_course_desc = cells[2]
                    row_sec = cells[4].strip()
                    if row_sec.lstrip("0") == sec_clean.lstrip("0"):
                        instructor = cells[11] if len(cells) > 11 else "غير محدد"
                        from_time = cells[12] if len(cells) > 12 else ""
                        to_time = cells[13] if len(cells) > 13 else ""
                        if len(cells) <= 15:
                            return CourseCheckResult(course_no, section_no, course_name, raw_status="PARSE_ERROR", error_message="تغيّر تنسيق جدول الجامعة؛ لم يتم تأكيد عدد المقاعد.")
                        avail_str = cells[15].strip().replace(",", "")
                        hall = cells[16] if len(cells) > 16 else ""
                        method = cells[17] if len(cells) > 17 else ""

                        # استخراج أيام الدوام
                        days_list = []
                        day_names = ["س", "ح", "ن", "ث", "ر", "خ"]
                        for d_idx, d_char in enumerate(day_names, start=5):
                            if d_idx < len(cells) and cells[d_idx] and cells[d_idx] not in ["", " "]:
                                days_list.append(d_char)

                        days_str = " ".join(days_list)
                        time_str = f"{days_str} {from_time} - {to_time}".strip()
                        full_hall = f"{hall} ({method})".strip(" ()") if method else hall

                        if not re.fullmatch(r"-?\d+", avail_str):
                            return CourseCheckResult(course_no, section_no, course_name, raw_status="PARSE_ERROR", error_message="لم يتم تأكيد عدد المقاعد من جدول الجامعة.")
                        avail_seats = max(0, int(avail_str))
                        # Capacity/registration counts are unknown unless supplied by named columns.
                        capacity = registered = 0
                        headers_row = table.find("tr")
                        headers_text = [cell.get_text(" ", strip=True) for cell in headers_row.find_all(["th", "td"])] if headers_row else []
                        for index, label in enumerate(headers_text):
                            if index >= len(cells) or not cells[index].isdigit():
                                continue
                            if label in ("السعة", "سعة الشعبة", "الحد الأعلى"):
                                capacity = int(cells[index])
                            elif label in ("المسجلين", "عدد المسجلين"):
                                registered = int(cells[index])
                        if capacity and not registered and avail_seats <= capacity:
                            registered = capacity - avail_seats

                        is_open = avail_seats > 0
                        status_text = "OPEN" if is_open else "CLOSED"

                        return CourseCheckResult(
                            course_no=f"{cells[0]} {cells[1]}",
                            section_no=sec_clean,
                            course_name=matched_course_desc or course_name,
                            capacity=capacity,
                            registered=registered,
                            available_seats=avail_seats,
                            is_available=is_open,
                            instructor=instructor,
                            schedule_time=time_str or "حسب الجدول",
                            hall=full_hall or "جامعة اليرموك",
                            raw_status=status_text
                        )

            # إذا لم يتم العثور على الشعبة المحددة رغم وجود المادة
            if matched_course_desc:
                return CourseCheckResult(
                    course_no=display_code,
                    section_no=sec_clean,
                    course_name=matched_course_desc,
                    raw_status="SECTION_NOT_FOUND",
                    error_message=f"المادة {display_code} ({matched_course_desc}) مطروحة، لكن الشعبة {sec_clean} غير موجودة."
                )

            # An unrecognized/error page is not proof that a course does not exist.
            empty_markers = ("no data found", "no rows to display", "لا توجد بيانات", "لا توجد نتائج", "لم يتم العثور على بيانات")
            page_text = soup.get_text(" ", strip=True).lower()
            if not recognized_report and not any(marker in page_text for marker in empty_markers):
                return CourseCheckResult(course_no=display_code, section_no=sec_clean,
                                         course_name=course_name or display_code, raw_status="PARSE_ERROR",
                                         error_message="لم يتم التعرف على جدول الشعب من استجابة الجامعة. أعد المحاولة؛ لم يتم تأكيد وجود الشعبة أو غيابها.")

            # إذا لم يتم العثور على أي صف في تقرير صحيح
            return CourseCheckResult(
                course_no=display_code,
                section_no=sec_clean,
                course_name=course_name or display_code,
                raw_status="NOT_FOUND",
                error_message=f"لم يتم العثور على مادة برمز {display_code} في جدول اليرموك. تأكد من كتابة رمز ورقم المادة بدقة (مثال: CS 111L وليس CS 11L)."
            )

        except Exception as e:
            logger.warning("فشل الاتصال بجدول الجامعة (%s)", type(e).__name__)
            return CourseCheckResult(
                course_no=display_code,
                section_no=sec_clean,
                course_name=course_name or display_code,
                raw_status="ERROR",
                error_message="تعذر الاتصال ببوابة الجامعة حالياً. ستستمر إعادة المحاولة."
            )

        finally:
            if target_session is not self.session:
                target_session.close()


# ====================================================================
# وظائف تسجيل الدخول التفاعلي للطالب وربط الحساب (Student Login Flow)
# ====================================================================

def login_student_step1(student_id: str, student_password: str) -> Dict[str, Any]:
    """
    الخطوة 1: بدء تسجيل دخول الطالب في نظام SIS
    النتائج المحتملة:
    - {"status": "SUCCESS", "session_id": ..., "cookies": ..., "report_req_id": ..., "protected_val": ..., "salt_val": ...}
    - {"status": "OTP_REQUIRED", "session_id": ..., "session": requests.Session, "otp_tokens": {...}}
    - {"status": "INVALID_CREDENTIALS", "error": "..."}
    - {"status": "ERROR", "error": "..."}
    """
    if DEMO_MODE:
        return {"status": "ERROR", "error": "ربط SIS غير متاح في الوضع التجريبي."}
    session = requests.Session()
    headers_get = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    }

    try:
        login_url = f"{YU_PORTAL_URL}/ords/r/sis/sis/login"
        r = session.get(login_url, headers=headers_get, timeout=REQUEST_TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")

        p_instance = soup.find("input", {"id": "pInstance"})
        p_sub_id = soup.find("input", {"id": "pPageSubmissionId"})
        p_salt = soup.find("input", {"id": "pSalt"})
        p_prot = soup.find("input", {"id": "pPageItemsProtected"})

        inst_val = p_instance["value"] if p_instance else ""
        sub_val = p_sub_id["value"] if p_sub_id else ""
        salt_val = p_salt["value"] if p_salt else ""
        prot_val = p_prot["value"] if p_prot else ""

        login_payload = {
            "p_flow_id": "1010",
            "p_flow_step_id": "9999",
            "p_instance": inst_val,
            "p_page_submission_id": sub_val,
            "p_request": "LOGIN",
            "p_reload_on_submit": "S",
            "p_json": json.dumps({
                "pageItems": {
                    "itemsToSubmit": [
                        {"n": "P9999_USERNAME", "v": student_id.strip()},
                        {"n": "P9999_PASSWORD", "v": student_password.strip()},
                        {"n": "P9999_REMEMBER", "v": ["Y"]}
                    ],
                    "protected": prot_val,
                    "rowVersion": "",
                    "formRegionChecksums": []
                },
                "salt": salt_val
            })
        }

        post_url = f"{YU_PORTAL_URL}/ords/wwv_flow.accept?p_context=sis/login/{inst_val}"
        headers_post = {
            "User-Agent": USER_AGENT,
            "Referer": r.url,
            "Origin": YU_PORTAL_URL,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
        }
        resp_login = session.post(post_url, data=login_payload, headers=headers_post, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if r.status_code != 200 or resp_login.status_code != 200:
            return {"status": "ERROR", "error": "بوابة الجامعة غير متاحة حالياً."}

        m_new = re.search(r"session=(\d+)", resp_login.url) or re.search(r"session=(\d+)", resp_login.text)
        session_id = m_new.group(1) if m_new else inst_val

        # التحقق الأولي من خطأ بيانات الاعتماد
        if (
            "اسم المستخدم أو كلمة المرور غير صحيحة" in resp_login.text or 
            "invalid login" in resp_login.text.lower()
        ):
            return {"status": "INVALID_CREDENTIALS", "error": "الرقم الجامعي أو كلمة المرور غير صحيحة."}

        # فحص حالة الجلسة عبر زيارة الصفحة الرئيسية (لتجنب إجبار صفحة OTP إذا كان الدخول مباشراً)
        home_url = f"{YU_PORTAL_URL}/ords/r/sis/sis/home?session={session_id}"
        r_home = session.get(home_url, headers=headers_get, timeout=REQUEST_TIMEOUT)

        # التحقق إذا أعادت الصفحة إلى تسجيل الدخول
        if "اسم المستخدم أو كلمة المرور غير صحيحة" in r_home.text:
            return {"status": "INVALID_CREDENTIALS", "error": "الرقم الجامعي أو كلمة المرور غير صحيحة."}

        is_otp_page = (
            "تفعيل رمز التحقق" in r_home.text or
            "P9990_OTP_CODE" in r_home.text or
            "page-9990" in r_home.text or
            "تفعيل رمز التحقق" in resp_login.text or
            "P9990_OTP_CODE" in resp_login.text
        )

        if is_otp_page:
            otp_page = r_home.text if any(marker in r_home.text for marker in ("P9990_OTP_CODE", "page-9990", "تفعيل رمز التحقق")) else resp_login.text
            otp_soup = BeautifulSoup(otp_page, "html.parser")
            def token(name):
                element = otp_soup.find("input", {"id": name})
                return element.get("value", "") if element else ""
            return {"status": "OTP_REQUIRED", "session_id": token("pInstance") or session_id,
                    "session": session, "otp_tokens": {"sub_val": token("pPageSubmissionId"),
                    "prot_val": token("pPageItemsProtected"), "salt_val": token("pSalt")}}

        # في حال تم تسجيل الدخول مباشرة بدون طلب OTP
        tokens = _extract_classrooms_tokens(session, session_id)
        if tokens:
            return {
                "status": "SUCCESS",
                "session_id": tokens.get("session_id", session_id),
                "cookies": session.cookies.get_dict(),
                "report_req_id": tokens["report_req_id"],
                "protected_val": tokens["protected_val"],
                "salt_val": tokens["salt_val"]
            }

        # التحقق النهائي من حالة الاعتماد
        if "P9999_USERNAME" in resp_login.text or "P9999_USERNAME" in r_home.text:
            return {"status": "INVALID_CREDENTIALS", "error": "الرقم الجامعي أو كلمة المرور غير صحيحة."}
        
        return {"status": "INVALID_CREDENTIALS", "error": "تعذر تسجيل الدخول. يرجى التأكد من الرقم الجامعي وكلمة المرور."}

    except Exception as e:
        logger.warning("SIS login failed (%s)", type(e).__name__)
        return {"status": "ERROR", "error": "تعذر الاتصال ببوابة الجامعة. يرجى المحاولة لاحقاً."}


def login_student_step2_otp(session: requests.Session, session_id: str, otp_tokens: Dict[str, str], otp_code: str) -> Dict[str, Any]:
    """
    الخطوة 2: إرسال رمز التحقق OTP الذي أرسله الطالب وتأكيد تفعيل الجلسة
    """
    if DEMO_MODE:
        return {"status": "ERROR", "error": "التحقق من SIS غير متاح في الوضع التجريبي."}
    headers_post = {
        "User-Agent": USER_AGENT,
        "Referer": f"{YU_PORTAL_URL}/ords/r/sis/sis/home?session={session_id}",
        "Origin": YU_PORTAL_URL,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
    }

    try:
        otp_clean = re.sub(r"\D", "", otp_code).strip()
        otp_payload = {
            "p_flow_id": "1010",
            "p_flow_step_id": "9990",
            "p_instance": session_id,
            "p_page_submission_id": otp_tokens.get("sub_val", ""),
            "p_request": "CONFIRM_OTP_BTN",
            "p_reload_on_submit": "S",
            "p_json": json.dumps({
                "pageItems": {
                    "itemsToSubmit": [
                        {"n": "P9990_OTP_CODE", "v": otp_clean},
                        {"n": "P9990_STEP", "v": "2"},
                        {"n": "P9990_ACTION", "v": ""},
                        {"n": "P9990_OTP_METHOD", "v": "EMAIL"}
                    ],
                    "protected": otp_tokens.get("prot_val", ""),
                    "rowVersion": "",
                    "formRegionChecksums": []
                },
                "salt": otp_tokens.get("salt_val", "")
            })
        }

        post_otp_url = f"{YU_PORTAL_URL}/ords/wwv_flow.accept?p_context=sis/%D8%AA%D9%81%D8%B9%D9%8A%D9%84-%D8%B1%D9%85%D8%B2-%D8%A7%D9%84%D8%AA%D8%AD%D9%82%D9%82/{session_id}"
        resp_confirm = session.post(
            post_otp_url,
            data=otp_payload,
            headers=headers_post,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True
        )

        # فحص صريح لجميع رسائل الخطأ المعروفة (عربي وإنجليزي)
        resp_text = resp_confirm.text
        resp_text_lower = resp_text.lower()
        if ("رمز التحقق غير صحيح" in resp_text or
            "رمز التحقق المدخل غير صحيح" in resp_text or
            "invalid otp" in resp_text_lower or
            "invalid verification" in resp_text_lower or
            "expired" in resp_text_lower):
            return {"status": "INVALID_OTP", "error": "رمز التحقق غير صحيح أو انتهت صلاحيته. يرجى التأكد من كتابته بدقة."}

        # فحص ما إذا كانت صفحة OTP لا تزال معروضة (= الكود لم يُقبل)
        still_otp_page = (
            "تفعيل رمز التحقق" in resp_text or
            "P9990_OTP_CODE" in resp_text or
            "page-9990" in resp_text or
            "CONFIRM_OTP_BTN" in resp_text
        )
        if still_otp_page:
            logger.warning("صفحة OTP لا تزال معروضة بعد إرسال الرمز - الرمز غير صحيح أو منتهي")
            return {"status": "INVALID_OTP", "error": "رمز التحقق غير صحيح أو انتهت صلاحيته. يرجى المحاولة مجدداً."}

        # فحص إذا تم تغيير معرف الجلسة بعد تأكيد الـ OTP
        m_new_sess = re.search(r"session=(\d+)", resp_confirm.url) or re.search(r"session=(\d+)", resp_confirm.text)
        active_sess_id = m_new_sess.group(1) if m_new_sess else session_id

        # التحقق من أن الجلسة فعلاً نشطة عبر زيارة الصفحة الرئيسية
        headers_get = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        try:
            home_resp = session.get(
                f"{YU_PORTAL_URL}/ords/r/sis/sis/home?session={active_sess_id}",
                headers=headers_get,
                timeout=REQUEST_TIMEOUT
            )
            # إذا أعادتنا الصفحة لتسجيل الدخول أو OTP، فالجلسة لم تنجح
            if "P9999_USERNAME" in home_resp.text:
                logger.warning("بعد OTP تم إعادة التوجيه لصفحة تسجيل الدخول - الجلسة غير صالحة")
                return {"status": "INVALID_OTP", "error": "فشل التحقق من الرمز. يرجى إعادة المحاولة."}
            if "P9990_OTP_CODE" in home_resp.text or "تفعيل رمز التحقق" in home_resp.text:
                logger.warning("بعد OTP لا تزال صفحة OTP تظهر - الرمز لم يُقبل")
                return {"status": "INVALID_OTP", "error": "رمز التحقق غير صحيح. يرجى المحاولة مجدداً."}
        except Exception as e:
            logger.warning(f"تعذر التحقق من حالة الجلسة بعد OTP: {e}")

        # استخراج توكنز جدول الشعب
        tokens = _extract_classrooms_tokens(session, active_sess_id)
        if tokens:
            return {
                "status": "SUCCESS",
                "session_id": tokens.get("session_id", active_sess_id),
                "cookies": session.cookies.get_dict(),
                "report_req_id": tokens["report_req_id"],
                "protected_val": tokens["protected_val"],
                "salt_val": tokens["salt_val"]
            }
        else:
            # فشل في استخراج التوكنز - الجلسة قد لا تكون صالحة
            logger.warning("تعذر استخراج توكنز الشعب بعد OTP - قد يكون الرمز غير صحيح")
            return {"status": "INVALID_OTP", "error": "تعذر تأكيد الدخول. يرجى إعادة إرسال الرمز والمحاولة مجدداً."}

    except Exception as e:
        logger.warning("SIS verification failed (%s)", type(e).__name__)
        return {"status": "ERROR", "error": "تعذر تأكيد رمز التحقق حالياً. حاول مجدداً."}


def _extract_classrooms_tokens(session: requests.Session, session_id: str) -> Optional[Dict[str, str]]:
    """استخراج معرف التقرير والتوكنز لصفحة معلومات القاعات والشعب"""
    try:
        headers_get = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        
        class_url = f"{YU_PORTAL_URL}/ords/r/sis/sis/class-rooms-information?session={session_id}"
        r_class = session.get(class_url, headers=headers_get, timeout=REQUEST_TIMEOUT)
        
        # إذا كانت الصفحة غير مصرحة أو أعادتنا لتسجيل الدخول أو OTP
        if (
            "P9999_USERNAME" in r_class.text or 
            "P9990_OTP_CODE" in r_class.text or 
            "تفعيل رمز التحقق" in r_class.text or
            "تسجيل الدخول" in r_class.text or
            r_class.status_code != 200
        ):
            logger.warning("صفحة الشعب غير متاحة - الجلسة غير مصرحة أو منتهية")
            return None

        soup_class = BeautifulSoup(r_class.text, "html.parser")
        p_instance = soup_class.find("input", {"id": "pInstance"})
        p_prot_c = soup_class.find("input", {"id": "pPageItemsProtected"})
        p_salt_c = soup_class.find("input", {"id": "pSalt"})
        
        actual_session_id = p_instance["value"] if p_instance else session_id
        prot_val = p_prot_c["value"] if p_prot_c else ""
        salt_val = p_salt_c["value"] if p_salt_c else ""

        # يجب توفر التوكنز المحمية
        if not prot_val or not salt_val:
            logger.warning("لم يتم العثور على التوكنز المحمية (pPageItemsProtected / pSalt) في صفحة الشعب")
            return None

        # أنماط مطابقة معرف التقرير (ajaxIdentifier)
        m_rep = re.search(r'apex\.widget\.report\.init\(["\']faceted_search["\'],\s*["\']([^"\']+)["\']', r_class.text)
        if not m_rep:
            m_rep = re.search(r'["\']ajaxIdentifier["\']:\s*["\'](UkVHSU9OIFRZUEV-fjI1NDE4MDkwMTU3MjA5NTE1MA[A-Za-z0-9\-\\_]+)["\']', r_class.text)
        if not m_rep:
            m_rep = re.search(r'["\']ajaxIdentifier["\']:\s*["\']([^"\']+)["\']', r_class.text)
        if not m_rep:
            m_rep = re.search(r'data-apex-region-id=["\']([^"\']+)["\']', r_class.text)

        if not m_rep:
            logger.warning("لم يتم العثور على معرف التقرير ajaxIdentifier في صفحة الشعب")
            return None

        rep_id_raw = m_rep.group(1)
        rep_id = rep_id_raw.encode().decode('unicode-escape')
        report_req_id = f"PLUGIN={rep_id}" if not rep_id.startswith("PLUGIN=") else rep_id

        return {
            "session_id": actual_session_id,
            "report_req_id": report_req_id,
            "protected_val": prot_val,
            "salt_val": salt_val
        }
    except Exception as e:
        logger.error(f"خطأ أثناء _extract_classrooms_tokens: {e}")
        return None
