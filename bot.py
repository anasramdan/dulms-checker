import os
import re
import json
import time
import html
import hmac
import hashlib
import base64
import threading
import tempfile
import mimetypes
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urljoin
from playwright.sync_api import sync_playwright


# ================= الإعدادات =================
def _load_local_env(path=".env.local"):
    """للتشغيل على جهازك بس: بيقرا القيم من ملف .env.local (مش بيترفع على GitHub)"""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


_load_local_env()


def need(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"المتغير {name} ناقص. ضيفه في GitHub Secrets (أو في ملف .env.local على جهازك).")
    return v


DULMS_USER = need("DULMS_USER")
DULMS_PASS = need("DULMS_PASS")
TELEGRAM_TOKEN = need("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = need("TELEGRAM_CHAT_ID")

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
CAIRO = ZoneInfo("Africa/Cairo")
HEADLESS = os.environ.get("HEADLESS", "true").lower() != "false"
FORCE_SEND = os.environ.get("FORCE_SEND", "false").lower() == "true"
TG_MAX_UPLOAD = 45 * 1024 * 1024   # أقصى حجم ملف البوت يبعته على تليجرام (الحد 50 ميجا، بنسيب هامش)

BASE = "https://dulms.deltauniv.edu.eg"
STATE_FILE = "state.json"
FAIL_ALERT_AFTER = 3        # يبعتلك تنبيه خطأ بعد 3 فشلات متتالية بس
STATE_VERSION = 5           # نسخة التشفير: اتغيرت لما مفتاح الملف بقى بالاسم والحجم بدل رقمه (نفس الملف كان بييجي برقم جديد كل أسبوع)
OPEN_NOTICE = 2 * 3600      # واجب لسه مفتحش: تنبيه واحد قبل الفتح بساعتين، من غير كلام عن التسليم
PDF_EVERY_DAYS = 7          # تقرير الـ PDF مرة واحدة في الأسبوع
MAX_ITEM_MSGS = 40          # أقصى عدد رسايل "عنصر جديد" في الفحص الواحد
EXACT_DUE_WINDOW = 96 * 3600   # بنجيب الموعد المظبوط من صفحة الواجب لو فاضل عليه أقل من 4 أيام
MAX_EXACT_LOOKUPS = 8         # أقصى عدد صفحات واجب بنفتحها في الفحص الواحد
MAX_REMINDER_MSGS = 30      # أقصى عدد رسايل تذكير مواعيد في الفحص الواحد (رسالة واحدة لكل عنصر في الفحص)
# سلم التذكيرات: قبل الموعد بيوم، وبعدين 12 ساعة، وبعدين كل ما الوقت يقل للنص.
# بيشتغل للواجب على وقت القفل، وللكويز على وقت الفتح، وكمان على وقت القفل
# لو الكويز فتح وانت لسه مادخلتوش. آخر درجة قبل الموعد بـ 10 دقايق، وبعدها مفيش رسايل.
REMINDER_LADDER = [
    24 * 3600,      # يوم
    12 * 3600,      # 12 ساعة
    6 * 3600,       # 6 ساعات
    3 * 3600,       # 3 ساعات
    90 * 60,        # ساعة ونص
    45 * 60,        # 45 دقيقة
    20 * 60,        # 20 دقيقة
    10 * 60,        # 10 دقايق (آخر درجة)
]
# الكويز اللي فتح وانت لسه مادخلتوش: تلات تذكيرات بس قبل القفل (مش السلم كله)،
# علشان ميبقاش في زن كتير على كويز انت شايفه ومش داخله
QUIZ_CLOSING_LADDER = [45 * 60, 20 * 60, 10 * 60]


def scrub(text):
    """يشيل الأسرار من أي رسالة قبل ما تتبعت أو تتطبع"""
    for secret in (TELEGRAM_TOKEN, DULMS_PASS, TELEGRAM_CHAT_ID):
        if secret:
            text = text.replace(secret, "***")
    return text


def now_cairo():
    return datetime.now(CAIRO)


# ================= تليجرام =================
def _chunks(message, limit=3800):
    """تليجرام بيقبل 4096 حرف في الرسالة، فبنقصّر على حدود السطور"""
    out, cur = [], ""
    for line in message.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            if cur:
                out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out or [message[:limit]]


def send_text(message):
    ok = True
    for chunk in _chunks(message):
        r = requests.post(
            f"{TG_API}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk},
            timeout=60,
        )
        print(f"[TG] text -> {r.status_code}")
        if not r.ok:
            print(f"[TG] {scrub(r.text[:200])}")
        ok = r.ok and ok
        time.sleep(0.4)   # احترام حدود تليجرام بين الرسايل
    return ok


def send_document(path, caption, filename=None, mime=None):
    """بيبعت أي ملف على تليجرام (مش PDF بس)، علشان الملف اللي نزل من الموقع يتبعت مع رسالته"""
    name = filename or os.path.basename(path)
    mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        r = requests.post(
            f"{TG_API}/sendDocument",
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]},
            files={"document": (name, f, mime)},
            timeout=180,
        )
    print(f"[TG] {name} -> {r.status_code}")
    if not r.ok:
        print(f"[TG] {scrub(r.text[:200])}")
    return r.ok


def send_pdf(path, caption):
    return send_document(path, caption, mime="application/pdf")


# ================= حفظ ومقارنة الحالة (مشفّرة) =================
def _h(s):
    """بصمة مشفّرة: ملف state.json مش بيحتوي درجات حقيقية، حتى لو الـ repo Public"""
    return hmac.new(TELEGRAM_TOKEN.encode(), s.encode("utf-8"), hashlib.sha256).hexdigest()[:20]


STATE_LOCK = threading.RLock()   # بين الحلقة الرئيسية وثريد أوامر تليجرام


def load_state():
    with STATE_LOCK:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None                      # مفيش ملف خالص: أول تشغيل فعلي
        except Exception as e:
            print(f"[!] state.json موجود بس مش مقروء: {e}")
            return {"_corrupt": True}        # ملف بايظ (تعارض git مثلاً): مش أول تشغيل


def save_state(state):
    # كتابة ذرّية: بنكتب في ملف مؤقت وبعدين نبدله، علشان لو الفحص اتقطع في نص الكتابة
    # (مثلاً انتهى وقته) الملف الأصلي يفضل سليم ومنضربش الأساس.
    # القفل بيمنع الثريدين من الكتابة في نفس الوقت، والـ offset مابيرجعش لورا أبداً
    # (لو الحلقة الرئيسية حفظت حالة قديمة بعد ما الثريد قدّم الـ offset).
    with STATE_LOCK:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                cur = json.load(f)
        except Exception:
            cur = {}
        a, b = cur.get("_tg_offset"), state.get("_tg_offset")
        if isinstance(a, int) and isinstance(b, int):
            state["_tg_offset"] = max(a, b)
        elif a is not None and b is None:
            state["_tg_offset"] = a
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, STATE_FILE)


def flatten(courses, key_fn, val_fn):
    """بيرجع قاموس مفتاح->قيمة للمقارنة، وقاموس مفتاح->الصف الخام علشان نبني منه الرسايل"""
    out, rows_by_key, seen = {}, {}, {}
    for c in courses:
        for r in c["rows"]:
            k = f"{c['courseName']} | {key_fn(r)}"
            v = val_fn(r)
            seen[k] = seen.get(k, 0) + 1
            if seen[k] > 1:
                if out.get(k) == v:
                    continue   # نفس العنصر متكرر في الصفحة بنفس المحتوى: بيتبعت مرة واحدة بس
                k += f" #{seen[k]}"
            out[k] = v
            rows_by_key[k] = (c["courseName"], r)
    return out, rows_by_key


def diff(old_hashed, new_plain):
    added, changed = [], []
    for k, v in new_plain.items():
        hk = _h(k)
        if hk not in old_hashed:
            added.append(k)
        elif old_hashed[hk] != _h(v):
            changed.append(k)
    return added, changed


# ================= الوقت المتبقي =================
# ملحوظة مهمة: DULMS بيعرض الموعد في خانة نص واحدة، بشكل من تلاتة:
#   "Will be opened at: <StartDate>"     (لسه مفتحش)
#   "Will be closed after: <RemainingTime>"  (مفتوح)
#   "Closed at: <EndDate>"                (قفل)
# الكود بيحاول يفهم النص ده: لو لقى تاريخ أو وقت متبقي يفهمه بيحسب الوقت،
# ولو مش فاهمه بيبعت الرسالة من غير سطر الوقت خالص (مش بيخترع مواعيد).
DATE_RE = re.compile(
    r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
    r"(?:[ T]+\d{1,2}:\d{2}(?::\d{2})?(\s*(?:AM|PM|am|pm))?)?"
)

DATE_FORMATS = [
    "%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p",
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
    "%d/%m/%Y %H:%M", "%d/%m/%Y %I:%M %p", "%d/%m/%Y %I:%M%p",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %I:%M:%S%p",
    "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p",
    "%d-%m-%Y %H:%M", "%d-%m-%Y %I:%M %p", "%d-%m-%Y %H:%M:%S",
    "%d %b %Y %I:%M %p", "%d %B %Y %I:%M %p", "%d %b %Y", "%d %B %Y",
    "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y",
]


REL_RE = re.compile(
    r"after\s*:?\s*(?:(\d+)\s*days?)?[\s,]*(?:(\d+)\s*hours?)?[\s,]*(?:(\d+)\s*(?:minutes?|mins?))?",
    re.I,
)
LONG_DATE_RE = re.compile(
    r"([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})(?:\s+at)?\s+(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)?)"
)
# لو الموقع رجّع الوقت المتبقي كـ TimeSpan (زي "0.23:45:12" أو "23:45:12")
TIMESPAN_RE = re.compile(r"after\s*:?\s*(?:(\d+)\.)?(\d{1,2}):(\d{2})(?::(\d{2}))?")
# تاريخ ISO ومعاه منطقة زمنية صريحة (زي 2026-12-10T23:59:00+03:00 أو ...Z)
ISO_TZ_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})"
)


def parse_relative(text):
    """نص زي 'Will be closed after: 0 days, 23 hours' بيرجع عدد الثواني، أو None"""
    if not text:
        return None
    m = REL_RE.search(text)
    if m and any(m.groups()):
        d, h, mi = (int(x) if x else 0 for x in m.groups())
        return d * 86400 + h * 3600 + mi * 60
    m = TIMESPAN_RE.search(text)
    if m:
        d = int(m.group(1)) if m.group(1) else 0
        s = int(m.group(4)) if m.group(4) else 0
        return d * 86400 + int(m.group(2)) * 3600 + int(m.group(3)) * 60 + s
    return None


def rel_precision(text):
    """الموقع بيقرّب لتحت: لو كتب ساعات بس الدقة ساعة، ولو كتب دقايق الدقة دقيقة"""
    if re.search(r"min", text or "", re.I) or TIMESPAN_RE.search(text or ""):
        return 60
    return 3600


def parse_due(text, now=None):
    """بيطلّع تاريخ من نص الموعد: تاريخ كامل، او وقت نسبي (بنحسبه من دلوقتي).
    بيرجع None لو ملقاش حاجة يفهمها."""
    if not text:
        return None
    # لو الموقع بعت التاريخ مع منطقة زمنية صريحة (+03:00 مثلاً أو Z)، بنحترمها.
    # الكود القديم كان بيرمي الجزء ده ويفترض إن الوقت توقيت القاهرة، فلو الصفحة
    # بعتت توقيت تاني كان الموعد بيطلع بفرق ساعة.
    m = ISO_TZ_RE.search(text)
    if m:
        try:
            dt = datetime.fromisoformat(m.group(0).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.astimezone(CAIRO)
        except ValueError:
            pass
    m = LONG_DATE_RE.search(text)
    if m:
        s = re.sub(r"\s+", " ", f"{m.group(1)[:3]} {m.group(2)} {m.group(3)} {m.group(4)}").strip()
        for fmt in ("%b %d %Y %I:%M %p", "%b %d %Y %I:%M%p", "%b %d %Y %H:%M"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=CAIRO)
            except ValueError:
                pass
    rel = parse_relative(text)
    if rel is not None:
        return (now or now_cairo()) + timedelta(seconds=rel)
    m = DATE_RE.search(text)
    if not m:
        return None
    s = re.sub(r"\s+", " ", m.group(0)).strip()
    for fmt in DATE_FORMATS:
        try:
            # الموقع بيشتغل بتوقيت القاهرة (المتصفح متظبط على Africa/Cairo)
            return datetime.strptime(s, fmt).replace(tzinfo=CAIRO)
        except ValueError:
            continue
    return None


def anchored_window(text, reminders_state, hk, now):
    """بيرجع (أبكر موعد ممكن، أبعد موعد ممكن)، أو None لو النص مش مفهوم.
    للوقت النسبي: بنثبّت الموعد في الـ state وبنضيّق التقدير كل فحص، علشان
    الدرجات الأخيرة (20 و 10 دقايق) تفضل مظبوطة مع إن الموقع بيكتب ساعات بس."""
    rel = parse_relative(text)
    if rel is None:
        dt = parse_due(text, now)
        return (dt, dt) if dt else None
    prec = rel_precision(text)
    t = now.timestamp()
    # البوابة بتقرّب لفوق: "0 days, 1 hours" معناها فاضل ساعة أو أقل (مش ساعة بالظبط).
    # فالنافذة [rel - prec, rel]، والموعد الحقيقي جوّاها. التذكيرات بتمشي على أول
    # النافذة (مبكر شوية) مش على آخرها (متأخر)، علشان ماتفوتش الموعد أبداً.
    lo, hi = t + max(rel - prec, 0), t + rel
    ak = hk + "#a"
    old = reminders_state.get(ak)
    if old and len(old) == 2:
        olo, ohi = float(old[0]), float(old[1])
        nlo, nhi = max(lo, olo), min(hi, ohi)
        if nlo <= nhi:
            lo, hi = nlo, nhi
        # لو التقديرين مش متوافقين (الموعد اتغيّر) نبدأ من جديد
    reminders_state[ak] = [lo, hi]
    return datetime.fromtimestamp(lo, CAIRO), datetime.fromtimestamp(hi, CAIRO)


def _unit(n, one, two, many):
    if n == 1:
        return one
    if n == 2:
        return two
    if 3 <= n <= 10:
        return f"{n} {many}"
    return f"{n} {one}"


def fmt_remaining(dt, now):
    """صياغة الوقت المتبقي بالمصري: 'باقي يومين و 3 ساعات' أو 'فات من ساعة'"""
    secs = int((dt - now).total_seconds())
    past = secs < 0
    secs = abs(secs)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(_unit(days, "يوم", "يومين", "أيام"))
    if hours and len(parts) < 2:
        parts.append(_unit(hours, "ساعة", "ساعتين", "ساعات"))
    if hours and not days and minutes:
        parts.append(_unit(minutes, "دقيقة", "دقيقتين", "دقايق"))
    if not parts:
        parts.append(_unit(minutes, "دقيقة", "دقيقتين", "دقايق") if minutes else "أقل من دقيقة")
    text = " و ".join(parts[:2])
    return f"فات من {text}" if past else f"باقي {text}"


MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def fmt_clock(dt):
    """الساعة بالمصري: 11:00 م"""
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'ص' if dt.hour < 12 else 'م'}"


def row_due(row):
    """النص اللي بنحسب منه الموعد: التاريخ المظبوط اللي جبناه من صفحة الواجب،
    وإلا نص البوابة (اللي في الواجبات بيكون بالساعات بس)."""
    ex = row[5] if len(row) > 5 else ""
    return ex or (row[2] or "")


def due_label(row):
    """سطر "الموعد" المعروض. بيرجع '' لو البوابة كتبت وقت نسبي بس،
    لأن سطر العدّاد تحتيه بيقول نفس الكلام بالمصري أوضح."""
    ex = row[5] if len(row) > 5 else ""
    if ex:
        try:
            dt = datetime.fromisoformat(ex)
            return f"{dt.day} {MONTHS_AR[dt.month - 1]}، {fmt_clock(dt)}"
        except ValueError:
            pass
    raw = row[2] or ""
    if parse_relative(raw) is not None:
        return ""
    return raw


def exact_due_from_page(ctx, href):
    """بيفتح صفحة الواجب نفسه ويقرا DUE DATE بالتاريخ والوقت المظبوط.
    بيرجع ISO أو '' لو مالقهاش."""
    pg = None
    try:
        pg = ctx.new_page()
        pg.goto(urljoin(BASE, href), timeout=45000, wait_until="domcontentloaded")
        txt = pg.inner_text("body", timeout=20000)
    except Exception as e:
        print(f"[!] صفحة الموعد {href}: {e}")
        return ""
    finally:
        if pg is not None:
            try:
                pg.close()
            except Exception:
                pass
    m = re.search(r"DUE\s*DATE\s*:?\s*(.{0,60})", txt or "", re.I | re.S)
    if not m:
        return ""
    dt = parse_due(m.group(1))
    return dt.isoformat() if dt else ""


# ================= تصميم الـ PDF =================
CSS = """
@import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700&display=swap');
* { box-sizing: border-box; }
body { font-family: 'Cairo','Noto Sans Arabic','Noto Naskh Arabic',Arial,sans-serif;
       direction: rtl; color: #1f2937; margin: 0; font-size: 12px; }
.header { background: linear-gradient(135deg,#1e3a8a,#3b82f6); color: #fff;
          padding: 18px 22px; border-radius: 12px; margin-bottom: 14px; }
.header h1 { margin: 0 0 4px; font-size: 22px; }
.header p { margin: 0; opacity: .9; font-size: 11px; }
.summary { display: flex; gap: 10px; margin-bottom: 14px; }
.summary div { flex: 1; background: #eff6ff; border: 1px solid #bfdbfe;
               border-radius: 10px; padding: 8px 12px; text-align: center; }
.summary b { display: block; font-size: 18px; color: #1e3a8a; }
.course { margin-bottom: 16px; page-break-inside: avoid; }
.course h2 { background: #1e3a8a; color: #fff; margin: 0; padding: 8px 14px;
             font-size: 14px; border-radius: 8px 8px 0 0; }
table { width: 100%; border-collapse: collapse; }
th { background: #dbeafe; color: #1e3a8a; padding: 7px 8px; font-size: 11px; text-align: right; }
td { padding: 6px 8px; border-bottom: 1px solid #e5e7eb; }
tr:nth-child(even) td { background: #f9fafb; }
.good { color: #047857; font-weight: 700; }
.mid  { color: #b45309; font-weight: 700; }
.bad  { color: #b91c1c; font-weight: 700; }
.empty { text-align: center; color: #6b7280; padding: 30px; }
"""


def status_class(text):
    t = (text or "").lower()
    if any(w in t for w in ["not submitted", "missing", "late", "overdue", "لم"]):
        return "bad"
    if any(w in t for w in ["submitted", "graded", "attempted", "finished", "تم"]):
        return "good"
    return ""


def percent_class(text):
    try:
        v = float("".join(c for c in text if c.isdigit() or c == "."))
    except ValueError:
        return ""
    return "good" if v >= 75 else "mid" if v >= 50 else "bad"


def build_html(title, courses, headers, class_fns, total_label):
    now = now_cairo().strftime("%Y-%m-%d  %I:%M %p")
    total_rows = sum(len(c["rows"]) for c in courses)
    body = ""
    for c in courses:
        body += f"<div class='course'><h2>{html.escape(c['courseName'])}</h2><table><tr>"
        body += "".join(f"<th>{h}</th>" for h in headers) + "</tr>"
        for row in c["rows"]:
            body += "<tr>"
            for i, cell in enumerate(row):
                fn = class_fns[i] if i < len(class_fns) else None
                cls = fn(cell) if fn else ""
                body += f"<td class='{cls}'>{html.escape(cell or '--')}</td>"
            body += "</tr>"
        body += "</table></div>"
    if not courses:
        body = "<div class='empty'>لا توجد بيانات متاحة حالياً</div>"
    return f"""<html lang='ar' dir='rtl'><head><meta charset='utf-8'><style>{CSS}</style></head><body>
    <div class='header'><h1>{title}</h1><p>Delta University LMS — آخر تحديث: {now}</p></div>
    <div class='summary'>
      <div><b>{len(courses)}</b>عدد المواد</div>
      <div><b>{total_rows}</b>{total_label}</div>
    </div>{body}</body></html>"""


def render_pdfs(sections):
    """بيعمل ملفات الـ PDF للأقسام المطلوبة بس (التقرير الأسبوعي، مش كل فحص)"""
    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)   # الـ PDF بيشتغل في headless بس
        context = browser.new_context(locale="ar-EG", timezone_id="Africa/Cairo")
        try:
            for s in sections:
                pg = context.new_page()
                pg.set_content(s["html"], wait_until="networkidle")
                pg.pdf(
                    path=s["pdf"], format="A4", print_background=True,
                    margin={"top": "14mm", "bottom": "16mm", "left": "10mm", "right": "10mm"},
                    display_header_footer=True,
                    header_template="<span></span>",
                    footer_template="<div style='font-size:9px;width:100%;text-align:center;color:#6b7280'>"
                                    "<span class='pageNumber'></span> / <span class='totalPages'></span></div>",
                )
                pg.close()
                print(f"[+] تم إنشاء {s['pdf']}")
                out.append((s["pdf"], s["caption"]))
        finally:
            browser.close()
    return out


# ================= حالة العنصر =================
# الموقع بيعرض الحالة في نص واحد: "Will be opened at: <StartDate>" (لسه مفتحش)،
# "Will be closed after: <RemainingTime>" (مفتوح)، "Closed at: <EndDate>" (قفل)،
# وفي خانة الحالة: "Not Submitted" / "In progress" / "Submitted".
def opens_later(row):
    """الموعد ده موعد فتح (Will be opened at) مش موعد قفل"""
    return bool(re.search(r"will\s+be\s+opened|opens?\s+(at|in|after)", row[2] or "", re.I))


def is_closed(row):
    """الكويز/الواجب قفل خلاص (الموقع كاتب Closed at في أول الخانة)"""
    return bool(re.match(r"\s*closed", row[2] or "", re.I))


def item_status(row):
    """حالة التسليم من خانة الحالة: not_submitted / in_progress / submitted"""
    t = (row[1] or "").lower()
    if "in progress" in t:
        return "in_progress"
    if any(w in t for w in ["not submitted", "not attempted", "no attempt", "missing", "لم"]):
        return "not_submitted"
    if any(w in t for w in ["submitted", "attempted", "finished", "completed", "done", "تم"]):
        return "submitted"
    g = (row[3] or "").strip().lower()
    if g and g not in ("--", "-") and "not graded" not in g:
        return "submitted"    # ليه درجة حقيقية يبقى اتعمل خلاص
    return "not_submitted"   # مفيش دليل إنه اتعمل: نفترض إنه لسه ونفكّرك


def reminder_msg(kind, course, row, dt, now):
    """رسالة تذكير بموعد قريب: بتختلف حسب حالة العنصر (لسه مفتحش / مفتوح / فيه محاولة)"""
    icon = "📝" if kind == "كويز" else "📚"
    if opens_later(row):
        # لسه مفتحش: كلام عن الفتح بس، من غير أي كلام عن التسليم
        lines = [f"🔔 {kind} في مادة {course} هيفتح قريب", f"{icon} {row[0]}"]
        lab = due_label(row)
        if lab:
            lines.append(f"الموعد: {lab}")
        lines.append(f"⏳ هيفتح بعد {fmt_remaining(dt, now).replace('باقي ', '', 1)}")
        return "\n".join(lines)
    lines = [f"⏰ {kind} في مادة {course} هيقفل قريب", f"{icon} {row[0]}"]
    lab = due_label(row)
    if lab:
        lines.append(f"الموعد: {lab}")
    ex = row[5] if len(row) > 5 else ""
    rel = parse_relative(row[2] or "")
    if not ex and rel is not None and rel_precision(row[2]) > 60:
        # مفيش تاريخ مظبوط: بنقول النافذة زي ما هي بدل وقت وهمي بالدقيقة
        lines.append(f"⏳ بيقفل خلال {fmt_remaining(now + timedelta(seconds=rel), now).replace('باقي ', '')} أو أقل")
    else:
        lines.append(f"⏳ {fmt_remaining(dt, now)} على القفل")
    if item_status(row) == "in_progress":
        lines.append("📌 عندك محاولة شغالة، سلّمها قبل ما يقفل")
    elif kind == "كويز":
        lines.append("📌 لسه مادخلتوش، ادخل قبل ما يقفل")
    else:
        lines.append("⚠️ لسه ماعملتوش، متنساش")
    return "\n".join(lines)


def due_reminder(section, key, kind, course, row, reminders_state, now):
    """بيقرر لو العنصر ده محتاج تذكير دلوقتي، وبيسجّل اللي اتبعت علشان ميتكررش.
    بيرجع قائمة رسايل (ممكن تكون فاضية)."""
    if is_closed(row):
        return []    # قفل خلاص: مفيش تذكير ولا تحذير
    status = item_status(row)
    if status == "submitted":
        return []    # اتسلّم: مفيش أي تذكير
    not_open = opens_later(row)
    # الكويز اللي بدأ وانت دخلته: مفيش أي رسالة عنه بعد كده
    if kind == "كويز" and not not_open and status == "in_progress":
        return []
    # مرحلة "هيفتح" ليها سجل منفصل، علشان السلم يبدأ من أول لما يفتح
    hk = _h(f"{section} | {key}" + (" | open" if not_open else ""))
    win = anchored_window(row_due(row), reminders_state, hk, now)
    if not win:
        return []    # التاريخ مش مفهوم: منقدرش نحسب موعد، فمنبعتش تذكير
    dt_lo, dt_hi = win
    sent = list(reminders_state.get(hk, []))
    # بنحسب بأبكر موعد ممكن، علشان التذكير مايتأخرش لو الموقع قرّب لتحت
    remaining = (dt_lo - now).total_seconds()
    if remaining < 0:
        # الموعد فات: سجّل إنه خلص علشان منفكّركش فيه تاني
        if "x" not in sent:
            reminders_state[hk] = sent + ["x"]
        return []
    # بنعرض الوقت من نص المدة اللي بين الأبكر والأبعد، علشان الرقم يبقى أقرب للحقيقة
    dt = dt_lo + (dt_hi - dt_lo) / 2

    if not_open and kind == "واجب":
        # واجب لسه مفتحش: تنبيه واحد بس قبل الفتح، ومفيش تحذير تسليم
        if remaining <= OPEN_NOTICE and "o" not in sent:
            reminders_state[hk] = sent + ["o"]
            return [reminder_msg(kind, course, row, dt, now)]
        reminders_state[hk] = sent
        return []

    # سلم التذكيرات: يوم، 12 ساعة، وبعدين كل ما الوقت يقل للنص
    ladder = QUIZ_CLOSING_LADDER if (kind == "كويز" and not not_open) else REMINDER_LADDER
    idx = None
    for i, window in enumerate(ladder):
        if remaining <= window:
            idx = i
    if idx is None:
        return []    # لسه بعيد عن أول درجة
    if f"t{idx}" in sent:
        return []    # الدرجة دي اتبعتت خلاص
    # بنسجّل كل الدرجات اللي عدّت لحد هنا، علشان لو البوت اتأخر يبعت درجة واحدة بس
    reminders_state[hk] = sorted(set(sent) | {f"t{j}" for j in range(idx + 1)})
    return [reminder_msg(kind, course, row, dt, now)]


# ================= رسايل العناصر الجديدة =================
def due_line(row):
    """سطر الوقت في رسالة عنصر جديد، بكلام مطابق لحالته (فتح / قفل / قفل خلاص)"""
    dt = parse_due(row_due(row))
    if not dt:
        return ""
    if opens_later(row):
        return f"⏳ هيفتح بعد {fmt_remaining(dt, now_cairo()).replace('باقي ', '', 1)}"
    if is_closed(row):
        return ""          # قفل خلاص: مفيش عدّاد
    return f"⏳ {fmt_remaining(dt, now_cairo())} على القفل"


def quiz_msg(course, row):
    """رسالة كويز جديد: الاسم والحالة والموعد، والوقت المتبقي لو التاريخ اتفهم"""
    lines = [f"🆕 كويز جديد في مادة {course}", f"📝 {row[0]}"]
    if row[1]:
        lines.append(f"الحالة: {row[1]}")
    lab = due_label(row)
    if lab:
        lines.append(f"الموعد: {lab}")
    line = due_line(row)
    if line:
        lines.append(line)
    if row[3] and row[3] != "--":
        lines.append(f"الدرجة: {row[3]}")
    if item_status(row) == "in_progress":
        lines.append("📌 عندك محاولة شغالة، كمّلها وسلّمها")
    return "\n".join(lines)


def assignment_msg(course, row):
    """رسالة واجب جديد: الاسم والحالة والموعد، وفاضل قد إيه يقفل (أو يفتح لو التاريخ لسه جاي)"""
    lines = [f"🆕 واجب جديد في مادة {course}", f"📚 {row[0]}"]
    if row[1]:
        lines.append(f"الحالة: {row[1]}")
    lab = due_label(row)
    if lab:
        lines.append(f"الموعد: {lab}")
    line = due_line(row)
    if line:
        lines.append(line)
    g = (row[3] or "").strip()
    if g and g != "--" and "not graded" not in g.lower():
        lines.append(f"التقييم: {g}")
    return "\n".join(lines)


def grade_msg(course, row):
    """رسالة تقييم/درجة جديدة"""
    lines = [f"🆕 تقييم جديد في مادة {course}", f"📊 {row[0]} - {row[1]}",
             f"درجتك: {row[2] or '--'} من {row[3] or '--'} ({row[4] or '--'})"]
    return "\n".join(lines)


def files_msg(course, row):
    """رسالة ملف جديد في صفحة الملفات والمواد"""
    lines = [f"🆕 ملف جديد في مادة {course}", f"📄 {row[0]}"]
    if row[1]:
        lines.append(f"الأسبوع: {row[1]}")
    if row[2]:
        lines.append(f"النوع: {row[2]}")
    if row[3]:
        lines.append(f"الحجم: {row[3]}")
    return "\n".join(lines)


def result_msg(course, row):
    """رسالة نتيجة/تقدير جديد في صفحة النتيجة العامة"""
    lines = ["🆕 نتيجة جديدة في DULMS", f"📘 {row[0]} - {row[1]}"]
    if row[2]:
        lines.append(f"🎓 التقدير: {row[2]}")
    if course:
        lines.append(f"📅 {course}")
    return "\n".join(lines)


# ================= السحب من الموقع =================
def open_page(page, path, selector):
    page.goto(f"{BASE}{path}", timeout=60000)
    try:
        page.wait_for_selector(selector, timeout=15000)
    except Exception:
        pass
    time.sleep(3)


GRADES_JS = """() => {
    let courses = [];
    document.querySelectorAll('.grp-item').forEach(item => {
        let nameEl = item.querySelector('.grp-name');
        if (!nameEl) return;
        let rows = [];
        item.querySelectorAll('tbody tr').forEach(row => {
            let c = row.querySelectorAll('td');
            if (c.length >= 9) rows.push([
                c[2].innerText.trim(), c[3].innerText.trim(), c[5].innerText.trim(),
                c[4].innerText.trim(), c[6].innerText.trim()
            ]);
        });
        if (rows.length) courses.push({courseName: nameEl.textContent.trim(), rows});
    });
    return courses;
}"""


def items_js(item_sel, item_name_sel, default_name, default_grade, date_sel):
    return f"""() => {{
    let courses = [];
    document.querySelectorAll('.course-item').forEach(item => {{
        let nameEl = item.querySelector('.course-name');
        if (!nameEl) return;
        let rows = [];
        item.querySelectorAll('{item_sel}').forEach(q => {{
            rows.push([
                q.querySelector('{item_name_sel}')?.innerText.trim() || '{default_name}',
                q.querySelector('.submit-status')?.innerText.trim() || '',
                q.querySelector('{date_sel}')?.innerText.trim() || '',
                q.querySelector('.graded-status')?.innerText.trim() || '{default_grade}',
                q.querySelector('a')?.getAttribute('href') || ''
            ]);
        }});
        courses.push({{courseName: nameEl.textContent.trim(), rows}});
    }});
    return courses;
}}"""


# الصفحات الجديدة (الملفات والمواد، النتيجة العامة) بتتملى بالـ AJAX،
# فبدل ما نقرا الشكل النهائي بننده نفس الـ endpoint اللي الصفحة نفسها بتناديه،
# من داخل المتصفح المسجّل دخول (نفس الكوكيز)، وبنجيب الداتا الخام.
FETCH_JS = """async (args) => {
    try {
        const r = await fetch(args.url, {
            method: args.method,
            credentials: 'same-origin',
            headers: {'X-Requested-With': 'XMLHttpRequest',
                      'Content-Type': 'application/json; charset=utf-8'}
        });
        if (!r.ok) return {error: 'HTTP ' + r.status};
        const t = await r.text();
        if (!t) return {error: 'empty'};
        try { return {data: JSON.parse(t)}; }
        catch (e) { return {error: 'not json'}; }
    } catch (e) { return {error: String(e)}; }
}"""


def fetch_json(page, url, method="GET"):
    """بينده endpoint من جوه الصفحة المسجّلة. بيرجع list أو None لو فشل"""
    try:
        res = page.evaluate(FETCH_JS, {"url": url, "method": method})
    except Exception as e:
        print(f"[!] {url}: {e}")
        return None
    if not isinstance(res, dict) or "data" not in res:
        print(f"[!] {url} فشل: {res}")
        return None
    data = res["data"]
    if not isinstance(data, list):
        print(f"[!] {url} رجع شكل غير متوقع: {str(data)[:120]}")
        return None
    return data


def file_sig(name, size, fid=""):
    """مفتاح الملف: الاسم + الحجم، من غير مسافات زيادة، والاسم من غير حساسية لحالة الحروف.
    البوابة بتدي رقم FileId جديد لنفس الملف في كل أسبوع، فالاسم والحجم هما اللي
    بيثبتوا إنه هو هو. لو الحجم مش موجود مش بنخمّن: بنرجع لرقم الملف (زي الأول)."""
    n = " ".join(str(name or "").split()).casefold()
    sz = " ".join(str(size or "").split()).casefold()
    if not sz:
        return f"{n} | id:{str(fid or '').strip()}"
    return f"{n} | {sz}"


def files_key(r):
    """مفتاح قسم الملفات: الاسم + الحجم (مش رقم الملف ومش الأسبوع)"""
    return file_sig(r[0], r[3], r[5])


def files_val(r):
    """قيمة المقارنة للملف: الحجم بس. الحجم أصلاً جوه المفتاح، فالقيمة مش بتتغير
    مع الأسبوع، وده اللي بيمنع إن نفس الملف يتحسب جديد أو "اتغير" كل أسبوع"""
    return str(r[3] or "").strip()


def files_from_json(data):
    """/ELearning/GetStudentElearningCourses: كل صف = ملف جوه مادة/أسبوع/نوع"""
    by_course, order, seen_ids, seen_rows = {}, [], set(), set()
    for d in data:
        if not isinstance(d, dict) or d.get("FileId") is None:
            continue
        fname = str(d.get("FileName") or "").strip()
        if not fname:
            continue
        fid = str(d.get("FileId"))
        cname = " - ".join(str(x) for x in (d.get("Code"), d.get("Name")) if x) or "مادة غير معروفة"
        week = d.get("WeekNumber")
        row = [
            fname,
            str(week) if week is not None else "",
            str(d.get("NameEn") or "").strip(),
            str(d.get("FileSize") or "").strip(),
            str(d.get("FileExtension") or "").strip(),
            fid,
            str(d.get("Type") if d.get("Type") is not None else ""),
            str(d.get("FullPath") or "").strip(),
        ]
        # نفس الملف ممكن ييجي أكتر من مرة في نفس الرد (نفس الرقم، أو نفس الاسم
        # والحجم برقم مختلف): بنسيبه مرة واحدة بس
        sig = (cname, file_sig(fname, row[3], fid))
        if fid in seen_ids or sig in seen_rows:
            continue
        seen_ids.add(fid)
        seen_rows.add(sig)
        if cname not in by_course:
            by_course[cname] = []
            order.append(cname)
        by_course[cname].append(row)
    return [{"courseName": c, "rows": by_course[c]} for c in order]


def results_from_json(data):
    """/FinalResult/StudentResult: نتيجة المواد في الفصل الحالي"""
    if not data:
        return []
    first = data[0] if isinstance(data[0], dict) else {}
    if str(first.get("Code")) == "-1":
        # النتيجة محجوبة (مثلاً مستحقات أو استبيان): مش نتايج، فمنسجلهاش
        print(f"[!] النتيجة محجوبة: {str(first.get('Name'))[:100]}")
        return []
    by_sem, order = {}, []
    for d in data:
        if not isinstance(d, dict):
            continue
        code = str(d.get("Code") or "").strip()
        name = str(d.get("Name") or "").strip()
        if not code and not name:
            continue
        sem = str(d.get("Semester") or "").strip() or "النتيجة"
        if sem not in by_sem:
            by_sem[sem] = []
            order.append(sem)
        by_sem[sem].append([code, name, str(d.get("Grade") or "").strip()])
    return [{"courseName": s, "rows": by_sem[s]} for s in order]


def scrape_all():
    sections = {}
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=HEADLESS)
    context = browser.new_context(locale="ar-EG", timezone_id="Africa/Cairo")
    page = context.new_page()

    def download(file_id):
        """بينزّل ملف من الموقع بنفس كوكيز المتصفح المسجّل. بيرجع bytes أو None"""
        try:
            r = context.request.get(f"{BASE}/ELearning/DowloadFile?FileId={file_id}", timeout=180000)
            if not r.ok:
                print(f"[!] تنزيل الملف {file_id} فشل: HTTP {r.status_code}")
                return None
            return r.body()
        except Exception as e:
            print(f"[!] تنزيل الملف {file_id}: {e}")
            return None

    done = {"closed": False}

    def close():
        """يقفل المتصفح مرة واحدة بس (بيتنادى من مكانين)"""
        if done["closed"]:
            return
        done["closed"] = True
        try:
            browser.close()
        finally:
            pw.stop()

    try:
            print("[*] تسجيل الدخول...")
            page.goto(BASE, timeout=60000)
            page.wait_for_load_state("networkidle")
            page.fill("input[placeholder*='User Name']", DULMS_USER)
            page.fill("input[placeholder*='Password']", DULMS_PASS)
            page.get_by_text("Login", exact=True).click()
            page.wait_for_load_state("networkidle")
            print("[+] تم تسجيل الدخول")

            # الدرجات
            open_page(page, "/GradeBook/StudentGradeBook", ".grp-item")
            grades = page.evaluate(GRADES_JS)
            sections["grades"] = dict(
                courses=grades, title="📊 الدرجات", caption="📊 تقرير الدرجات الأسبوعي", pdf="grades_report.pdf", report=True,
                html=build_html("📊 تقرير الدرجات", grades,
                                ["النوع", "الاسم", "درجتك", "الدرجة الكاملة", "النسبة"],
                                [None, None, None, None, percent_class], "عدد التقييمات"),
                key_fn=lambda r: f"{r[0]} - {r[1]}",
                val_fn=lambda r: f"{r[2] or '--'} / {r[3]} ({r[4]})",
                msg_fn=grade_msg,
            )

            # الكويزات
            open_page(page, "/Quizzes/StudentQuizzes", ".quiz-item")
            quizzes = page.evaluate(items_js(".quiz-item", ".quiz-name", "Quiz", "--", ".quiz-status"))
            sections["quizzes"] = dict(
                courses=quizzes, title="📝 الكويزات", caption="📝 تقرير الكويزات الأسبوعي", pdf="quizzes_report.pdf", report=True,
                html=build_html("📝 تقرير الكويزات", quizzes,
                                ["الكويز", "الحالة", "الموعد", "الدرجة"],
                                [None, status_class, None, None], "عدد الكويزات"),
                key_fn=lambda r: r[0],
                val_fn=lambda r: f"{r[1] or '--'} | الدرجة: {r[3]}",   # من غير الموعد عمداً
                msg_fn=quiz_msg,
            )

            # الواجبات
            open_page(page, "/Assignment/AssignmentStudentList", ".assignment-item")
            assigns = page.evaluate(items_js(".assignment-item", ".assign-name", "Assignment", "Not Graded", ".assign-status"))
            # قايمة الواجبات بتكتب الوقت المتبقي بالساعات بس ("0 days, 1 hours")، فالموعد
            # كان يطلع متأخر لحد ساعة. صفحة الواجب نفسه فيها DUE DATE بالتاريخ والوقت،
            # فبنجيبها للمواعيد القريبة بس (مش لكل واجب، علشان ميتأخرش).
            lookups = 0
            for c in assigns or []:
                for row in c.get("rows") or []:
                    while len(row) < 6:
                        row.append("")
                    href = row[4]
                    rel = parse_relative(row[2] or "")
                    if not href or rel is None or rel > EXACT_DUE_WINDOW:
                        continue
                    if lookups >= MAX_EXACT_LOOKUPS:
                        break
                    if item_status(row) == "submitted":
                        continue
                    lookups += 1
                    try:
                        row[5] = exact_due_from_page(context, href)
                    except Exception as e:
                        print(f"[!] الموعد المظبوط {row[0]}: {e}")
                    if row[5]:
                        print(f"[due] {row[0]} -> {row[5]}")
            sections["assignments"] = dict(
                courses=assigns, title="📚 الواجبات", caption="📚 تقرير الواجبات الأسبوعي", pdf="assignments_report.pdf", report=True,
                html=build_html("📚 تقرير الواجبات", assigns,
                                ["الواجب", "الحالة", "الموعد", "التقييم"],
                                [None, status_class, None, None], "عدد الواجبات"),
                key_fn=lambda r: r[0],
                val_fn=lambda r: f"{r[1] or '--'} | التقييم: {r[3]}",
                msg_fn=assignment_msg,
            )

            # الملفات والمواد: ملف جديد = رسالة
            files_data = fetch_json(page, "/ELearning/GetStudentElearningCourses", "GET")
            if files_data is not None:
                files = files_from_json(files_data)
                sections["files"] = dict(
                    courses=files, title="📁 الملفات والمواد",
                    key_fn=files_key,
                    val_fn=files_val,
                    msg_fn=files_msg,
                    file_fn=lambda r: {"file_id": r[5], "type": r[6], "url": r[7], "name": r[0]},
                )

            # النتيجة العامة: تقدير جديد = رسالة
            results_data = fetch_json(page, "/FinalResult/StudentResult", "POST")
            if results_data is not None:
                results = results_from_json(results_data)
                sections["results"] = dict(
                    courses=results, title="🎓 النتيجة العامة",
                    key_fn=lambda r: f"{r[0]} - {r[1]}",
                    val_fn=lambda r: r[2] or "--",
                    msg_fn=result_msg,
                )
    except Exception:
        close()
        raise
    return sections, download, close


# ================= إرسال العنصر الجديد (ومعاه الملف لو موجود) =================
def safe_filename(name):
    """اسم ملف آمن للملف المؤقت"""
    name = os.path.basename(str(name or "file"))
    name = re.sub(r"[^\w.\-]+", "_", name).strip("._")
    return name[:120] or "file"


def send_item(msg, f, download_file):
    """بيبعت رسالة عنصر جديد. لو معاه ملف حقيقي على الموقع، بينزّله ويبعته مع الرسالة"""
    if not f:
        return send_text(msg)
    if f.get("type") == "0" and f.get("file_id"):
        data = download_file(f["file_id"])
        if not data:
            return send_text(msg + "\n⚠️ الملف موجود على الموقع بس مقدرتش أنزّله.")
        if len(data) > TG_MAX_UPLOAD:
            return send_text(msg + f"\n⚠️ الملف أكبر من {TG_MAX_UPLOAD // (1024 * 1024)} ميجا، مش هينفع يتبعت على تليجرام.")
        name = safe_filename(f.get("name"))
        tmp = os.path.join(tempfile.gettempdir(), name)
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            if send_document(tmp, msg, filename=name):
                return True
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return send_text(msg)
    text = msg
    if f.get("url"):
        text += f"\n🔗 {f['url']}"
    return send_text(text)


# ================= أوامر تليجرام =================
# الريبو عام، فلقطة آخر فحص (أسماء الواجبات والكويزات والحالات) بتتخزن مشفرة
# في state.json، وبتتفك في الذاكرة بس. المفتاح مشتق من توكن البوت، ومش بيتطبع ولا بيتكتب.
def _snap_key():
    return hashlib.sha256(b"dulms-snapshot|" + TELEGRAM_TOKEN.encode()).digest()


def _keystream(key, nonce, n):
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def encrypt_snapshot(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key = _snap_key()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(raw, _keystream(key, nonce, len(raw))))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    return base64.b64encode(nonce + ct + tag).decode("ascii")


def decrypt_snapshot(blob):
    try:
        data = base64.b64decode(blob)
        nonce, ct, tag = data[:16], data[16:-16], data[-16:]
        key = _snap_key()
        if not hmac.compare_digest(tag, hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]):
            return None
        raw = bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def build_snapshot(sections):
    """لقطة آخر فحص: العناصر (نوع/مادة/اسم/حالة/نص الموعد/الموعد) و HTML أقسام الـ PDF"""
    snap = {"items": [], "pdf": {}}
    for name, kind in (("assignments", "assignment"), ("quizzes", "quiz")):
        s = sections.get(name)
        if not s or not s["courses"]:
            continue
        for c in s["courses"]:
            for r in c["rows"]:
                dt = parse_due(row_due(r)) if row_due(r) else None
                snap["items"].append({
                    "t": kind, "c": c["courseName"], "n": r[0], "s": r[1] or "",
                    "r": r[2] or "", "d": dt.isoformat() if dt else "",
                })
    for name in ("quizzes", "assignments", "grades"):
        sec = sections.get(name) or {}
        if sec.get("html"):
            snap["pdf"][name] = sec["html"]
    return snap


def snapshot_items(snap):
    if isinstance(snap, dict):
        return snap.get("items", []) or []
    return snap or []


def due_or_open(it, now):
    """مستحق أو مفتوح دلوقتي ولسه ماتسلّمش"""
    row = ["", it["s"], it["r"], ""]
    if item_status(row) == "submitted":
        return False
    if is_closed(row):
        return False
    dt = None
    if it.get("d"):
        try:
            dt = datetime.fromisoformat(it["d"])
        except ValueError:
            dt = None
    if opens_later(row):
        return bool(dt) and dt <= now      # اتفتح خلاص (مش لسه هيفتح)
    if dt:
        return dt >= now
    return "after" in (it["r"] or "").lower()


def item_message(it, now):
    icon = "📝" if it["t"] == "quiz" else "📚"
    lines = [f"{icon} {it['c']}", it["n"]]
    if it["s"]:
        lines.append(f"الحالة: {it['s']}")
    if it["r"]:
        lines.append(f"الموعد: {it['r']}")
    if it.get("d"):
        try:
            lines.append(f"⏳ {fmt_remaining(datetime.fromisoformat(it['d']), now)}")
        except ValueError:
            pass
    return "\n".join(lines)


def answer_command(cmd, snap, now):
    """بيرجع رسايل الرد على الأمر: رسالة واحدة لكل عنصر"""
    if cmd in ("/start", "/help"):
        return ["الأوامر: /assignments للواجبات اللي لسه ماسلمتهاش، /quizzes للكويزات المستحقة أو المفتوحة، "
                "و /quizpdf و /assignpdf و /gradepdf لتقرير قسم لوحده."]
    kind = "assignment" if cmd == "/assignments" else "quiz"
    items = [i for i in snapshot_items(snap) if i.get("t") == kind and due_or_open(i, now)]
    if not items:
        return ["مفيش واجبات مستحقة أو مفتوحة لسه ماسلمتهاش." if kind == "assignment"
                else "مفيش كويزات مستحقة أو مفتوحة دلوقتي."]
    items.sort(key=lambda i: i.get("d") or "9999")
    return [item_message(i, now) for i in items]


def send_section_pdf(snap, name):
    """يرسم تقرير قسم واحد بس ويبعته، من غير ما يلمس تقرير الأسبوع ولا _last_pdf"""
    html = (snap.get("pdf") or {}).get(name) if isinstance(snap, dict) else None
    captions = {"quizzes": "📝 تقرير الكويزات", "assignments": "📚 تقرير الواجبات", "grades": "📊 تقرير الدرجات"}
    if not html:
        send_text("مش عندي بيانات القسم ده من آخر فحص، جرب تاني بعد دقيقة.")
        return
    for path, caption in render_pdfs([{"html": html, "pdf": f"{name}_ondemand.pdf",
                                       "caption": captions.get(name, "")}]):
        send_pdf(path, caption)


CMDS = ("/assignments", "/quizzes", "/quizpdf", "/assignpdf", "/gradepdf", "/start", "/help")
PDF_CMDS = {"/quizpdf": "quizzes", "/assignpdf": "assignments", "/gradepdf": "grades"}


def tg_get_updates(offset, wait):
    r = requests.get(
        f"{TG_API}/getUpdates",
        params={"offset": offset, "timeout": wait,
                "allowed_updates": json.dumps(["message"])},
        timeout=wait + 20,
    )
    if not r.ok:
        print(f"[TG] getUpdates -> {r.status_code}")
        return []
    try:
        return r.json().get("result", []) or []
    except ValueError:
        return []


def handle_updates(updates, snap):
    """يرد على دفعة تحديثات من تليجرام. بيرجع آخر offset، أو None لو مفيش تحديثات"""
    offset = None
    for u in updates:
        offset = u.get("update_id", 0) + 1
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id", "")) != str(TELEGRAM_CHAT_ID):
            continue   # مش صاحب الحساب: مش بنرد
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd not in CMDS:
            cmd = "/help"
        if cmd in PDF_CMDS:
            send_section_pdf(snap, PDF_CMDS[cmd])
            print(f"[cmd] {cmd} -> pdf")
        else:
            replies = answer_command(cmd, snap, now_cairo())
            for reply in replies:
                send_text(reply)
            print(f"[cmd] {cmd} -> {len(replies)}")
    return offset


def command_poller():
    """ثريد واحد بيمسك getUpdates طول عمر العملية. بيرد من آخر لقطة محفوظة،
    فالأمر بياخد ثانية حتى لو الفحص شغال في نفس الوقت."""
    snap, sig = {}, None
    while True:
        try:
            state = load_state() or {}
            offset = state.get("_tg_offset")
            blob = state.get("_snap", "")
            if blob != sig:                 # لقطة جديدة بعد كل فحص ناجح
                snap, sig = decrypt_snapshot(blob) or {}, blob
            updates = tg_get_updates(offset, 50)
            if updates:
                offset = handle_updates(updates, snap)
                with STATE_LOCK:
                    st = load_state() or {}
                    st["_tg_offset"] = offset
                    save_state(st)
        except Exception as e:
            print(f"[!] poller: {scrub(str(e))}")
            time.sleep(3)


def start_command_thread():
    """بيشغّل ثريد الأوامر (daemon، بيموت مع العملية)"""
    t = threading.Thread(target=command_poller, name="tg-commands", daemon=True)
    t.start()
    return t


# ================= المنطق الرئيسي =================
def weekly_pdf_due(state):
    """التقرير الأسبوعي مستحق لو مبعتوش من 7 أيام (أو خالص)"""
    last = state.get("_last_pdf")
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return True
    return (now_cairo() - last_dt).days >= PDF_EVERY_DAYS


def run():
    """بيسحب من الموقع، ينفّذ الفحص، ويقفل المتصفح. أوامر تليجرام في ثريد لوحده"""
    sections, download_file, close_browser = scrape_all()
    try:
        _run(sections, download_file, close_browser)
    finally:
        close_browser()


def _run(sections, download_file, close_browser):
    if not any(s["courses"] for s in sections.values()):
        raise RuntimeError("ما قدرتش أسحب أي بيانات (ممكن الموقع واقف أو تسجيل الدخول فشل)")

    state = load_state() or {}
    corrupt = bool(state.pop("_corrupt", False))
    welcome_key = f"_welcome_{TELEGRAM_CHAT_ID}"
    first_run = (not corrupt and welcome_key not in state
                 and not any(name in state for name in sections))
    # نسخة الحالة اتغيرت (ضفنا الملفات والنتيجة): الأساس القديم مش هيتقارن صح،
    # فبنحدّث الأساس بهدوء من غير رسايل "جديد" لكل حاجة قديمة
    migrated = not first_run and not corrupt and state.get("_v") != STATE_VERSION
    prev_fails = state.get("_fails", 0)
    new_state = dict(state)
    new_state["_fails"] = 0
    new_state["_v"] = STATE_VERSION

    item_msgs, item_files, changed_lines, reminder_msgs = [], [], [], []
    reminders_state = dict(state.get("_reminders", {}))
    now = now_cairo()
    for name, s in sections.items():
        row_count = sum(len(c["rows"]) for c in s["courses"])
        if not s["courses"] or row_count == 0:
            # مهم جداً: الموقع أحياناً بيرجّع عناوين المواد من غير الصفوف لما يكون بطيء.
            # لو حفظنا الحالة ساعتها هتمسح الأساس، وأول ما الصفوف ترجع تاني
            # كل العناصر القديمة هتتبعت من جديد كأنها جديدة (وده اللي كان بيحصل).
            # فبنتجاهل القسم الفاضي خالص ومنسيب حالته القديمة زي ما هي.
            print(f"[!] قسم {name} رجع من غير صفوف (الموقع بطيء غالباً)، هتجاهله ومش هغيّر حالته القديمة")
            continue
        plain, rows_by_key = flatten(s["courses"], s["key_fn"], s["val_fn"])
        # قسم جديد (زي الملفات والنتيجة) ملهوش أساس قديم: أول مرة نشوفه بنسجّل أساس بس
        # من غير أي رسايل، علشان مايجيش إشعار عن حاجة قديمة
        known = name in state
        added, changed = diff(state.get(name, {}), plain)
        new_state[name] = {_h(k): _h(v) for k, v in plain.items()}

        # تذكير المواعيد القريبة للكويزات والواجبات (بيشتغل حتى في أول تشغيل، لأنه مرتبط بالوقت مش بالجديد)
        if name in ("quizzes", "assignments"):
            kind = "كويز" if name == "quizzes" else "واجب"
            for k, (course, row) in rows_by_key.items():
                reminder_msgs.extend(due_reminder(name, k, kind, course, row, reminders_state, now))

        if first_run or migrated or not known:
            continue   # أول تشغيل أو ترقية أو قسم جديد: نسجّل الأساس بس من غير رسايل
        for k in added:
            course, row = rows_by_key[k]
            item_msgs.append(s["msg_fn"](course, row))
            item_files.append(s["file_fn"](row) if s.get("file_fn") else None)
            if name in ("quizzes", "assignments"):
                print(f"[date] {course} | {row[0]} | {row[2]}")
        for k in changed:
            changed_lines.append(f"🔄 {k}\n   بقى: {plain[k]}")

    new_state["_reminders"] = reminders_state
    new_state["_snap"] = encrypt_snapshot(build_snapshot(sections))
    recovered = prev_fails >= FAIL_ALERT_AFTER
    pdf_due = weekly_pdf_due(state)

    nothing_new = not item_msgs and not changed_lines and not reminder_msgs
    if nothing_new and not first_run and not migrated and not FORCE_SEND and not pdf_due:
        print("[=] مفيش جديد، مش هبعت حاجة.")
        if recovered:
            send_text("✅ البوت رجع يشتغل طبيعي بعد ما كان واقف.")
        save_state(new_state)
        return

    ok = True

    # 1) رسالة منفصلة لكل عنصر جديد (بالوقت المتبقي لو موجود)
    if not first_run and not migrated:
        if recovered:
            ok = send_text("✅ البوت رجع يشتغل بعد ما كان واقف.") and ok
        for msg, f in zip(item_msgs[:MAX_ITEM_MSGS], item_files[:MAX_ITEM_MSGS]):
            ok = send_item(msg, f, download_file) and ok
        if len(item_msgs) > MAX_ITEM_MSGS:
            ok = send_text(f"... وفيه {len(item_msgs) - MAX_ITEM_MSGS} حاجة جديدة كمان، شوف التقرير.") and ok
        if changed_lines:
            text = "🔔 فيه تحديثات في DULMS:\n\n" + "\n\n".join(changed_lines[:40])
            ok = send_text(text) and ok

    # 1ب) تذكيرات المواعيد: يوم، 12 ساعة، وبعدين كل ما الوقت يقل للنص (REMINDER_LADDER)
    for msg in reminder_msgs[:MAX_REMINDER_MSGS]:
        ok = send_text(msg) and ok
    if len(reminder_msgs) > MAX_REMINDER_MSGS:
        ok = send_text(f"... وفيه {len(reminder_msgs) - MAX_REMINDER_MSGS} موعد قريب كمان، شوف التقرير.") and ok

    if first_run:
        ok = send_text("👋 أهلاً يا أنس! البوت اشتغل على تليجرام لأول مرة، وسجّل بياناتك الحالية كأساس. "
                       "من النهاردة هبعتلك كل حاجة جديدة في رسالة لوحدها، والتقرير الكامل مرة في الأسبوع.") and ok
        new_state[welcome_key] = now_cairo().isoformat()   # مرة واحدة لكل chat id، وبتتخزن في state.json
    elif migrated:
        ok = send_text("🔄 البوت اتحدّث. سجّلت اللي عندك دلوقتي كأساس من غير رسايل قديمة، "
                       "ومن هنا ورايح هيوصلك الجديد بس.") and ok

    # 2) تقرير الـ PDF: مرة واحدة في الأسبوع بس (وفي أول تشغيل ولما FORCE_SEND=true)
    if pdf_due or first_run or FORCE_SEND:
        close_browser()   # بنقفل متصفح السحب قبل ما نفتح واحد تاني للـ PDF
        pdf_sections = [s for s in sections.values() if s["courses"] and s.get("report")]
        pdfs = render_pdfs(pdf_sections)
        pdf_ok = True
        for path, caption in pdfs:
            pdf_ok = send_pdf(path, caption) and pdf_ok
        if pdf_ok:
            new_state["_last_pdf"] = now_cairo().isoformat()
        else:
            ok = False   # هيعيد محاولة التقرير في الفحص الجاي

    if ok:
        save_state(new_state)   # بنحفظ الحالة بس لو الإرسال نجح
    else:
        raise RuntimeError("فشل إرسال تليجرام، هيحاول تاني في الفحص الجاي")


def handle_failure(msg):
    """يعد الفشلات المتتالية، ويبعت تنبيه مرة واحدة بس بعد 3 فشلات"""
    state = load_state() or {}
    prev = state.get("_fails", 0)
    fails = min(prev + 1, FAIL_ALERT_AFTER)
    state["_fails"] = fails
    save_state(state)
    if prev == FAIL_ALERT_AFTER - 1:
        send_text(f"⚠️ بوت DULMS بيفشل من {FAIL_ALERT_AFTER} فحوصات ورا بعض:\n{msg[:300]}")


if __name__ == "__main__":
    start_command_thread()
    try:
        run()
    except Exception as e:
        msg = scrub(str(e))
        print(f"[-] خطأ: {msg}")
        try:
            handle_failure(msg)
        except Exception as e2:
            print(f"[-] فشل تسجيل الخطأ: {scrub(str(e2))}")
        # في التشغيل اليدوي بنظهر الفشل بالأحمر، وفي الأوتوماتيك لأ (علشان GitHub ميبعتش إيميلات كل دقيقة)
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            raise SystemExit(1)



