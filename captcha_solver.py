"""
حل كابتشا الصورة (أرقام + خطوط تشويش) لبوابة الجامعة.

الاعتماديات:
    pip install ddddocr pillow requests

الاستخدام السريع:
    from captcha_solver import solve_image
    code = solve_image(open("captcha.png", "rb").read())
"""

import io
import time

import ddddocr
from PIL import Image

_ocr = ddddocr.DdddOcr(show_ad=False)


def solve_image(img_bytes: bytes) -> str:
    """يرجع نص الكابتشا (أرقام). يقبل bytes أو مسار ملف."""
    if isinstance(img_bytes, str):
        with open(img_bytes, "rb") as f:
            img_bytes = f.read()

    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    # تكبير الصورة يحسّن قراءة الأرقام الصغيرة
    w, h = img.size
    if h < 80:
        img = img.resize((w * 2, h * 2), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return _ocr.classification(buf.getvalue()).strip()


def solve_with_retry(
    session,
    captcha_url: str,
    submit_func,
    max_tries: int = 8,
    delay: float = 0.6,
    headers=None,
):
    """
    يحل الكابتشا ويعيد المحاولة تلقائياً حتى تنجح.

    session      : requests.Session (يحتفظ بالكوكيز / الجلسة)
    captcha_url  : رابط صورة الكابتشا (يتغير كل طلب)
    submit_func  : دالة تستقبل كود الكابتشا وتنفّذ الطلب، وترجع (نجح؟, response)
    """
    last = None
    for i in range(1, max_tries + 1):
        r = session.get(captcha_url, headers=headers or {}, timeout=15)
        r.raise_for_status()
        code = solve_image(r.content)
        ok, resp = submit_func(code)
        print(f"[كابتشا] محاولة {i}: {code} -> {'نجح' if ok else 'فشل'}")
        if ok:
            return resp
        last = resp
        time.sleep(delay)
    raise RuntimeError("ما قدرت أحل الكابتشا بعد كل المحاولات") from None
