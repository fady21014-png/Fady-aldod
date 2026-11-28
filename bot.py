import os
import asyncio
import json
import random
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, ConversationHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)

# ==================== الإعدادات ====================
# التعديل الوحيد هنا: بنقرأ من Railway بدل ما نكتبهم في الكود
BOT_TOKEN = os.getenv("BOT_TOKEN")
admin_env = os.getenv("ADMIN_ID", "")
try:
    ADMIN_IDS = [int(x.strip()) for x in admin_env.split(",") if x.strip()]
except ValueError:
    ADMIN_IDS = []

if not BOT_TOKEN:
    raise ValueError("❌ خطأ: لم يتم العثور على BOT_TOKEN في متغيرات البيئة (Railway).")
if not ADMIN_IDS:
    raise ValueError("❌ خطأ: لم يتم العثور على ADMIN_ID في متغيرات البيئة (Railway).")

print(f"✅ تم تحميل الإعدادات بنجاح. الآيدي: {ADMIN_IDS}")

# باقي الكود زي ما هو بالحرف
WAIT_HALF_MINUTE = 30
FALLBACK_QUOTA = {'mi': '1', 'voice': '1', 'sms': '1'}
REFRESH_EVERY = 3
TOKENS_TARGET = 4
LAUNCH_TOKENS_COUNT = 4
TOKENS_MIN_ACCEPTABLE = 1
LOGIN_MAX_ATTEMPTS = 2
LOGIN_RETRY_WAIT = 5
MAX_FAILED_TOKENS = 2

# ==================== الصلاحيات ====================
ALLOWED_USERS = list(ADMIN_IDS)
ALLOWED_FILE = "allowed_users.json"

SYNC_DELAY = 0.35
STAGGER_MIN = 1.5
STAGGER_MAX = 3.5

LOGIN_URL     = "https://mobile.vodafone.com.eg/auth/realms/vf-realm/protocol/openid-connect/token"
MOBILE_CG_URL = "https://mobile.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"
WEB_CG_URL    = "https://web.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"

DEVICE_ID = "7542adb4386b7f88"

LOGIN_HEADERS = {
    'User-Agent': "okhttp/4.12.0",
    'Accept': "application/json, text/plain, */*",
    'silentLogin': "true",
    'clientId': "AnaVodafoneAndroid",
    'Accept-Language': "ar",
    'x-agent-device': "Samsung SM-A165F",
    'x-agent-build': "1139",
    'device-id': DEVICE_ID
}

MOBILE_HEADERS_TEMPLATE = {
    'User-Agent': "okhttp/4.12.0",
    'Connection': "Keep-Alive",
    'Accept': "application/json",
    'Accept-Encoding': "gzip",
    'api-version': "v2",
    'device-id': DEVICE_ID,
    'clientId': "AnaVodafoneAndroid",
    'x-agent-device': "Samsung SM-A165F",
    'x-agent-build': "1139",
    'Accept-Language': "ar",
    'Content-Type': "application/json; charset=UTF-8"
}

WEB_HEADERS_TEMPLATE = {
    'Accept': 'application/json',
    'Accept-Language': 'AR',
    'Cache-Control': 'no-cache',
    'Connection': 'keep-alive',
    'Content-Type': 'application/json',
    'Origin': 'https://web.vodafone.com.eg',
    'Referer': 'https://web.vodafone.com.eg/spa/familySharing',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'clientId': 'WebsiteConsumer',
    'api-version': 'v2'
}

ASK_OWNER, ASK_PASSWORD, ASK_MEMBERS, ASK_QUOTA = range(4)
USER_DATA = {}


# ==================== أدوات الصلاحيات ====================
def load_allowed():
    global ALLOWED_USERS
    try:
        with open(ALLOWED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            merged = {int(x) for x in ALLOWED_USERS} | {int(x) for x in data}
            ALLOWED_USERS = sorted(merged)
    except FileNotFoundError:
        save_allowed()
    except Exception as e:
        print("load allowed err:", e)


def save_allowed():
    try:
        with open(ALLOWED_FILE, "w", encoding="utf-8") as f:
            json.dump(ALLOWED_USERS, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("save allowed err:", e)


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def can_use(uid: int) -> bool:
    return is_admin(uid) or uid in ALLOWED_USERS


# ==================== أدوات مساعدة ====================
def build_tuned_session(pool_size=8):
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def sync_wait(target_mono, stop_event=None):
    """انتظار دقيق على ساعة monotonic لمنع انحراف الوقت."""
    while True:
        if stop_event and stop_event.is_set():
            return False
        remaining = target_mono - time.monotonic()
        if remaining <= 0:
            return True
        if remaining > 0.0025:
            time.sleep(min(remaining - 0.0015, 0.05))
        else:
            while time.monotonic() < target_mono:
                if stop_event and stop_event.is_set():
                    return False
            return True


def interruptible_sleep(seconds, stop_event, step=0.1):
    """نوم قابل للمقاطعة عن طريق stop_event."""
    elapsed = 0.0
    while elapsed < seconds:
        if stop_event and stop_event.is_set():
            return False
        time.sleep(min(step, seconds - elapsed))
        elapsed += step
    return True


# ==================== LiveView ====================
class LiveView:
    def __init__(self, message, loop, max_lines=20):
        self.message = message
        self.loop = loop
        self.header = ""
        self.status = ""
        self.lines = deque(maxlen=max_lines)
        self.lock = threading.Lock()
        self._dirty = True
        self._final_state = None
        self._task = None
        self._last_text = None

    def set_header(self, text):
        with self.lock:
            self.header = text
        self._dirty = True

    def set_status(self, text):
        with self.lock:
            self.status = text
        self._dirty = True

    def log(self, text):
        with self.lock:
            self.lines.append(text)
        self._dirty = True

    def _render(self):
        with self.lock:
            parts = []
            if self.header:
                parts.append(self.header)
            if self.status:
                parts.append(self.status)
            if self.lines:
                parts.append("\n".join(self.lines))
            rendered = "\n\n".join(parts)
            if len(rendered) > 3950:
                rendered = rendered[-3950:]
            return rendered

    def start(self):
        self._task = asyncio.create_task(self._loop())

    def finalize(self, state):
        self._final_state = state
        self._dirty = True

    async def _loop(self):
        while True:
            await asyncio.sleep(1.0)
            if not self._dirty and self._final_state is None:
                continue
            self._dirty = False
            text = self._render()
            if text == self._last_text and self._final_state is None:
                continue
            self._last_text = text
            try:
                kb = None if self._final_state is not None else build_stop_keyboard()
                await self.message.edit_text(
                    text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb
                )
            except Exception as e:
                if "Message is not modified" not in str(e):
                    print("edit err:", e)
            if self._final_state is not None:
                return


# ==================== LOGIN ====================
def login(msisdn, password, session=None):
    payload = {
        'grant_type': 'password',
        'username': msisdn,
        'password': password,
        'client_secret': 'dca0pbLUWXVhXR266Gw1iT5rqwvvJQoN',
        'client_id': 'AnaVF'
    }
    own_session = session is None
    sess = session or build_tuned_session(pool_size=2)
    try:
        r = sess.post(LOGIN_URL, data=payload, headers=LOGIN_HEADERS, timeout=25)
        r.raise_for_status()
        tok = r.json().get('access_token')
        if not tok:
            raise ValueError("Missing access_token in response")
        return tok
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass


def get_tokens(owner, password, target=TOKENS_TARGET, log=print,
               stagger_min=STAGGER_MIN, stagger_max=STAGGER_MAX,
               max_attempts=LOGIN_MAX_ATTEMPTS, stop_event=None):
    tokens = [None] * target

    for attempt in range(1, max_attempts + 1):
        if stop_event and stop_event.is_set():
            break

        missing = [i for i in range(target) if tokens[i] is None]
        if not missing:
            break

        if attempt == 1:
            log(f"🔑 جلب {target} توكنات (فرق {stagger_min:.1f}-{stagger_max:.1f}s)...")
        else:
            log(f"🔁 إعادة محاولة لجلب {len(missing)} توكن ناقص...")

        lock = threading.Lock()
        failed_count = [0]
        abort_flag = threading.Event()

        def worker(i, idx_in_missing):
            if abort_flag.is_set() or (stop_event and stop_event.is_set()):
                return

            if idx_in_missing > 0:
                wait = random.uniform(stagger_min, stagger_max)
                if not interruptible_sleep(wait, stop_event, step=0.1) or abort_flag.is_set():
                    return

            if abort_flag.is_set() or (stop_event and stop_event.is_set()):
                return

            try:
                token = login(owner, password)
                with lock:
                    if not abort_flag.is_set():
                        tokens[i] = token
                        log(f"🔑 توكن #{i+1} ✅")
            except Exception:
                with lock:
                    log(f"🔑 توكن #{i+1} ❌")
                    failed_count[0] += 1
                    if failed_count[0] >= MAX_FAILED_TOKENS:
                        log(f"⛔ {MAX_FAILED_TOKENS} توكنات فشلت — وقف فورًا")
                        abort_flag.set()

        with ThreadPoolExecutor(max_workers=min(len(missing), 4)) as ex:
            futures = [ex.submit(worker, i, k) for k, i in enumerate(missing)]
            for f in as_completed(futures):
                if stop_event and stop_event.is_set():
                    abort_flag.set()
                    break
                try:
                    f.result()
                except Exception:
                    pass

        if abort_flag.is_set() or (stop_event and stop_event.is_set()):
            break

        current = [t for t in tokens if t]
        if len(current) == target:
            break
        if len(current) >= TOKENS_MIN_ACCEPTABLE:
            if attempt < max_attempts:
                log(f"✋ معايا {len(current)} توكن — كافيين، هكمّل")
            break

        if attempt < max_attempts:
            log(f"⏳ استنى {LOGIN_RETRY_WAIT} ثواني وأعيد...")
            if not interruptible_sleep(LOGIN_RETRY_WAIT, stop_event):
                break

    final = [t for t in tokens if t]
    if len(final) == target:
        log(f"🔑 تم جلب {target} توكن ✅")
    elif len(final) >= TOKENS_MIN_ACCEPTABLE:
        log(f"🔑 تم جلب {len(final)} توكن (كافي) ✅")
    else:
        log(f"🔑 تم جلب {len(final)} فقط ❌")
    return final


# ==================== PAYLOADS & HEADERS ====================
def build_redistribute_payload(owner, member, mi, voice, sms):
    return {
        "category": [{"listHierarchyId": "TemplateID", "value": "880"}],
        "createdBy": {"value": "MobileApp"},
        "parts": {
            "characteristicsValue": {
                "characteristicsValue": [
                    {"characteristicName": "MI", "value": str(mi)},
                    {"characteristicName": "Voice", "value": str(voice)},
                    {"characteristicName": "SMS", "value": str(sms)}
                ]
            },
            "member": [
                {"id": [{"schemeName": "MSISDN", "value": owner}], "type": "Owner"},
                {"id": [{"schemeName": "MSISDN", "value": member}], "type": "Member"}
            ]
        },
        "type": "QuotaRedistribution"
    }


def build_headers(source_type, token, owner):
    if source_type == 'mobile':
        h = MOBILE_HEADERS_TEMPLATE.copy()
        h['Authorization'] = f'Bearer {token}'
        h['msisdn'] = owner
        return h, MOBILE_CG_URL, None, "📱 أبلكيشن"
    else:
        h = WEB_HEADERS_TEMPLATE.copy()
        h['Authorization'] = f'Bearer {token}'
        h['msisdn'] = owner
        cookies = {'GUEST_LANGUAGE_ID': 'ar_SA', 'firstLogin': 'true', 'msisdn': owner}
        return h, WEB_CG_URL, cookies, "🌐 ويب"


# ==================== ROUND (التقسيم المتزامن المقوّى) ====================
def one_round(owner, members, quota_data, tokens, round_no, stop_event, log,
              label="تقسيم", single_token_only=False):
    if not tokens or not members:
        log("⚠️ مفيش توكنات أو أعضاء كفاية!")
        return 0, [], []

    tasks = []
    if single_token_only:
        tasks.append(('mobile', tokens[0], members[0], 1))
    else:
        active_tokens = tokens[:LAUNCH_TOKENS_COUNT]
        for idx, tok in enumerate(active_tokens):
            member = members[idx % len(members)]
            src = 'mobile' if idx % 2 == 0 else 'web'
            tasks.append((src, tok, member, idx + 1))

    prepared_items = []
    for src, tok, member, i in tasks:
        headers, url, cookies, platform = build_headers(src, tok, owner)
        payload = build_redistribute_payload(
            owner, member, quota_data['mi'], quota_data['voice'], quota_data['sms']
        )
        session = build_tuned_session(pool_size=2)
        req = requests.Request(
            "PATCH", url,
            data=json.dumps(payload, separators=(",", ":")),
            headers=headers,
            cookies=cookies
        )
        prepared = session.prepare_request(req)
        prepared_items.append((i, src, tok, member, platform, session, prepared))

    barrier = threading.Barrier(len(prepared_items))
    launch_mono = time.monotonic() + SYNC_DELAY

    results = []
    results_lock = threading.Lock()

    def worker(i, src, tok, member, platform, session, prepared):
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass

        if not sync_wait(launch_mono, stop_event):
            try:
                session.close()
            except Exception:
                pass
            return

        if stop_event.is_set():
            try:
                session.close()
            except Exception:
                pass
            return

        try:
            r = session.send(prepared, timeout=25)
            ok = r.status_code in (200, 201)
            res = {
                'idx': i, 'ok': ok, 'src': src, 'token': tok,
                'member': member, 'code': r.status_code, 'platform': platform
            }
        except Exception:
            res = {
                'idx': i, 'ok': False, 'src': src, 'token': tok,
                'member': member, 'code': None, 'platform': platform
            }
        finally:
            try:
                session.close()
            except Exception:
                pass

        with results_lock:
            results.append(res)

    threads = [
        threading.Thread(
            target=worker,
            args=(i, src, tok, member, platform, session, prepared),
            daemon=True
        )
        for i, src, tok, member, platform, session, prepared in prepared_items
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=32)

    results.sort(key=lambda r: r['idx'])
    for r in results:
        mark = "✅" if r['ok'] else "❌"
        log(f"{mark} [توكن #{r['idx']} | {label}] {r['member']} ({r['platform']}) - HTTP {r['code']}")

    successes = [r for r in results if r['ok']]
    unique_ok_members = list(dict.fromkeys(r['member'] for r in successes))
    ok_tokens_ordered = list(dict.fromkeys(r['token'] for r in successes))
    log(f"📊 نتيجة [{label}]: نجح {len(successes)} طلب من {len(tasks)} (أعضاء ناجحين: {len(unique_ok_members)}/{len(members)})")
    return len(unique_ok_members), unique_ok_members, ok_tokens_ordered


# ==================== ENGINE ====================
def run_engine(owner, password, members, quota_data, view: LiveView, stop_event):
    def log(m):
        view.log(m)

    log("🔑 جلب التوكنات...")
    tokens = get_tokens(owner, password, TOKENS_TARGET, log=log, stop_event=stop_event)

    if stop_event.is_set():
        view.set_status("🛑 *تم الإيقاف*")
        view.finalize('stopped')
        return

    if len(tokens) < TOKENS_MIN_ACCEPTABLE:
        log("❌ فشل تسجيل الدخول — 0 توكن — توقف")
        view.set_status("🛑 *توقف: فشل تسجيل الدخول*")
        view.finalize('stopped')
        return

    round_no = 0
    rounds_since_refresh = 0

    while not stop_event.is_set():
        round_no += 1
        rounds_since_refresh += 1

        if rounds_since_refresh > REFRESH_EVERY:
            log(f"🔁 تجديد التوكنات (كل {REFRESH_EVERY} محاولات)...")
            new_tokens = get_tokens(owner, password, TOKENS_TARGET, log=log, stop_event=stop_event)
            if stop_event.is_set():
                view.set_status("🛑 *تم الإيقاف*")
                view.finalize('stopped')
                return
            if len(new_tokens) >= TOKENS_MIN_ACCEPTABLE:
                tokens = new_tokens
                rounds_since_refresh = 0
                log(f"🔑 معايا {len(tokens)} توكن دلوقتي")
            else:
                log("⚠️ فشل تجديد التوكنات — هكمّل بالقديمة")

        log(f"▶️ محاولة تقسيم #{round_no}")
        ok_members_count, ok_members_list, ok_tokens_list = one_round(
            owner, members, quota_data, tokens, round_no, stop_event, log,
            label="تقسيم أساسي", single_token_only=False
        )

        if stop_event.is_set():
            view.set_status("🛑 *تم الإيقاف*")
            view.finalize('stopped')
            return

        if ok_members_count == len(members):
            log(f"🎯 تم التقسيم على {ok_members_count} أعضاء بنجاح!")
            view.set_status(f"✅ *تم التقسيم بنجاح!*\n🎯 {ok_members_count}/{len(members)}")
            view.finalize('done')
            return

        log(f"⏳ لم ينجح الكل معاً — انتظار {WAIT_HALF_MINUTE} ثانية (نصف دقيقة)...")
        if not interruptible_sleep(WAIT_HALF_MINUTE, stop_event):
            view.set_status("🛑 *تم الإيقاف*")
            view.finalize('stopped')
            return

        if ok_members_list:
            target_ok_member = ok_members_list[0]
            fallback_token_pool = ok_tokens_list if ok_tokens_list else tokens
            log(f"🔄 إرجاع الرقم الناجح ({target_ok_member}) إلى 1 و 1 و 1 بتوكن واحد...")
            one_round(
                owner, [target_ok_member], FALLBACK_QUOTA, fallback_token_pool,
                round_no, stop_event, log, label="1-1-1", single_token_only=True
            )
            if stop_event.is_set():
                view.set_status("🛑 *تم الإيقاف*")
                view.finalize('stopped')
                return
        else:
            log("⚠️ لا يوجد رقم ناجح لإرجاعه إلى 1 و 1 و 1.")

        log(f"⏳ انتظار {WAIT_HALF_MINUTE} ثانية (نصف دقيقة) ثم البدء من الأول...")
        if not interruptible_sleep(WAIT_HALF_MINUTE, stop_event):
            view.set_status("🛑 *تم الإيقاف*")
            view.finalize('stopped')
            return

    view.set_status("🛑 *تم الإيقاف*")
    view.finalize('stopped')


# ==================== BOT ====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not can_use(uid):
        await update.message.reply_text(
            f"❌ مش مسموحلك.\n🆔 ID بتاعك: `{uid}`\nابعت الـ ID للأدمن.",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    await update.message.reply_text(
        "أهلاً 👋\n"
        "• /run — بدء تقسيم الكوتا المتزامن\n"
        "• /myid — عرض الـ ID بتاعك\n"
        "• /adduser <id> — إضافة مستخدم (أدمن)\n"
        "• /deluser <id> — حذف مستخدم (أدمن)\n"
        "• /users — عرض المستخدمين (أدمن)"
    )


def is_allowed(update: Update) -> bool:
    return can_use(update.effective_user.id)


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(f"🆔 ID بتاعك:\n`{uid}`", parse_mode=ParseMode.MARKDOWN)


async def adduser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("❌ الأمر ده للأدمن بس.")
        return
    if not context.args:
        await update.message.reply_text("استخدم: `/adduser 123456789`", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        uid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ ID غير صالح.")
        return
    if uid in ALLOWED_USERS:
        await update.message.reply_text("⚠️ المستخدم موجود بالفعل.")
        return
    ALLOWED_USERS.append(uid)
    save_allowed()
    await update.message.reply_text(f"✅ تم إضافة `{uid}`", parse_mode=ParseMode.MARKDOWN)


async def deluser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("❌ الأمر ده للأدمن بس.")
        return
    if not context.args:
        await update.message.reply_text("استخدم: `/deluser 123456789`", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        uid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ ID غير صالح.")
        return
    if uid not in ALLOWED_USERS:
        await update.message.reply_text("⚠️ المستخدم مش موجود.")
        return
    ALLOWED_USERS.remove(uid)
    save_allowed()
    await update.message.reply_text(f"✅ تم حذف `{uid}`", parse_mode=ParseMode.MARKDOWN)


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("❌ الأمر ده للأدمن بس.")
        return
    if not ALLOWED_USERS:
        await update.message.reply_text("📭 مفيش مستخدمين مسموح لهم غير الأدمن.")
        return
    txt = "👥 *المستخدمين المسموح لهم:*\n" + "\n".join(f"• `{u}`" for u in ALLOWED_USERS)
    await update.message.reply_text(txt, parse_mode=ParseMode.MARKDOWN)


async def run_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        uid = update.effective_user.id
        await update.message.reply_text(
            f"❌ مش مسموحلك تستخدم البوت.\n\n🆔 ID بتاعك: `{uid}`\nابعت الـ ID ده للأدمن عشان يفعّلك.",
            parse_mode=ParseMode.MARKDOWN
        )
        return ConversationHandler.END
    await update.message.reply_text("ابعتلي رقم الأونر:")
    return ASK_OWNER


async def got_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    USER_DATA[update.effective_user.id] = {'owner': update.message.text.strip()}
    await update.message.reply_text("تمام، ابعتلي كلمة السر:")
    return ASK_PASSWORD


async def got_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    USER_DATA[update.effective_user.id]['password'] = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass
    await update.message.reply_text("ابعتلي أرقام الأعضاء (كل رقم في سطر):")
    return ASK_MEMBERS


async def got_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    members = [line.strip() for line in text.split('\n') if line.strip()]
    if len(members) < 1:
        await update.message.reply_text("❌ محتاج رقم واحد على الأقل.")
        return ASK_MEMBERS

    USER_DATA[update.effective_user.id]['members'] = members
    await update.message.reply_text(
        "ادخل الكوتا اللي عايز توزعها (MI Voice SMS) مفصولين بمسافة:\nمثال: 500 50 100"
    )
    return ASK_QUOTA


async def got_quota(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip().split()
    if len(text) != 3:
        await update.message.reply_text("❌ لازم تدخل 3 أرقام (MI Voice SMS).")
        return ASK_QUOTA

    quota_data = {'mi': text[0], 'voice': text[1], 'sms': text[2]}
    data = USER_DATA[uid]

    stop_event = threading.Event()
    context.user_data['stop_event'] = stop_event
    loop = asyncio.get_running_loop()

    msg = await update.message.reply_text(
        "🚀 جاري التجهيز للتقسيم المتزامن...",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_stop_keyboard()
    )

    view = LiveView(msg, loop, max_lines=20)
    view.set_header(
        f"👤 الأونر: `{data['owner']}`\n"
        f"👥 الأعضاء: `{len(data['members'])}`\n"
        f"📦 الكوتا: {quota_data['mi']}م | {quota_data['voice']}د | {quota_data['sms']}ر"
    )
    view.set_status("⏳ جاري التنفيذ...")
    view.start()

    t = threading.Thread(
        target=run_engine,
        args=(data['owner'], data['password'], data['members'], quota_data, view, stop_event),
        daemon=True
    )
    t.start()

    return ConversationHandler.END


def build_stop_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 إيقاف العملية", callback_data="stop_process")]
    ])


async def stop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("جاري الإيقاف...")
    ev = context.user_data.get('stop_event')
    if ev:
        ev.set()
    else:
        await q.edit_message_text("مفيش عملية شغالة حالياً.")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("اتلغى.")
    return ConversationHandler.END


def main():
    load_allowed()

    if not ADMIN_IDS:
        print("⚠️ تحذير: مفيش ADMIN_IDS متسجلين — محدش هيعرف يستخدم البوت!")

    app = Application.builder().token(BOT_TOKEN).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("run", run_cmd)],
        states={
            ASK_OWNER:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_owner)],
            ASK_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_password)],
            ASK_MEMBERS:  [MessageHandler(filters.TEXT & ~filters.COMMAND, got_members)],
            ASK_QUOTA:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_quota)],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("myid", myid_cmd))
    app.add_handler(CommandHandler("adduser", adduser_cmd))
    app.add_handler(CommandHandler("deluser", deluser_cmd))
    app.add_handler(CommandHandler("users", users_cmd))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(stop_callback, pattern="^stop_process$"))
    print("🤖 البوت شغال...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
