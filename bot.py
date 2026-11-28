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

# ==================== الإعدادات (من Railway) ====================
# بياخد التوكن من Environment Variables اللي في Railway
BOT_TOKEN = os.getenv("BOT_TOKEN")

# بياخد الآيدي من Environment Variables (ممكن يكون أكتر من واحد مفصولين بفاصلة)
admin_env = os.getenv("ADMIN_ID", "")
try:
    ADMIN_IDS = [int(x.strip()) for x in admin_env.split(",") if x.strip()]
except ValueError:
    ADMIN_IDS = []

# لو المتغيرات مش موجودة، البوت هيقف ويطبع رسالة خطأ عشان تعرف
if not BOT_TOKEN:
    raise ValueError("❌ خطأ: لم يتم العثور على BOT_TOKEN في متغيرات البيئة (Railway).")
if not ADMIN_IDS:
    raise ValueError("❌ خطأ: لم يتم العثور على ADMIN_ID في متغيرات البيئة (Railway).")

print(f"✅ تم تحميل الإعدادات بنجاح. الآيدي: {ADMIN_IDS}")

# باقي الإعدادات
WAIT_AFTER_SUCCESS = 30   
WAIT_BETWEEN_REVERTS = 15 
WAIT_BEFORE_RESTART = 15  
FALLBACK_QUOTA = {'mi': '1', 'voice': '1', 'sms': '1'}

REFRESH_EVERY = 3
TOKENS_TARGET = 4
LAUNCH_TOKENS_COUNT = 4
TOKENS_MIN_ACCEPTABLE = 1
LOGIN_MAX_ATTEMPTS = 2
LOGIN_RETRY_WAIT = 5
MAX_FAILED_TOKENS = 2

ALLOWED_USERS = list(ADMIN_IDS) # الأدمن مسموح له تلقائياً
ALLOWED_FILE = "allowed_users.json"

SYNC_DELAY = 0.35
STAGGER_MIN = 1.5
STAGGER_MAX = 3.5

LOGIN_URL     = "https://mobile.vodafone.com.eg/auth/realms/vf-realm/protocol/openid-connect/token"
MOBILE_CG_URL = "https://mobile.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"
WEB_CG_URL    = "https://web.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"

DEVICE_ID = "7542adb4386b7f88"

LOGIN_HEADERS = {
    'User-Agent': "okhttp/4.12.0", 'Accept': "application/json, text/plain, */*",
    'silentLogin': "true", 'clientId': "AnaVodafoneAndroid", 'Accept-Language': "ar",
    'x-agent-device': "Samsung SM-A165F", 'x-agent-build': "1139", 'device-id': DEVICE_ID
}

MOBILE_HEADERS_TEMPLATE = {
    'User-Agent': "okhttp/4.12.0", 'Connection': "Keep-Alive", 'Accept': "application/json",
    'Accept-Encoding': "gzip", 'api-version': "v2", 'device-id': DEVICE_ID,
    'clientId': "AnaVodafoneAndroid", 'x-agent-device': "Samsung SM-A165F",
    'x-agent-build': "1139", 'Accept-Language': "ar", 'Content-Type': "application/json; charset=UTF-8"
}

WEB_HEADERS_TEMPLATE = {
    'Accept': 'application/json', 'Accept-Language': 'AR', 'Cache-Control': 'no-cache',
    'Connection': 'keep-alive', 'Content-Type': 'application/json',
    'Origin': 'https://web.vodafone.com.eg', 'Referer': 'https://web.vodafone.com.eg/spa/familySharing',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'clientId': 'WebsiteConsumer', 'api-version': 'v2'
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

def is_admin(uid: int) -> bool: return uid in ADMIN_IDS
def can_use(uid: int) -> bool: return is_admin(uid) or uid in ALLOWED_USERS

# ==================== أدوات مساعدة ====================
def build_tuned_session(pool_size=8):
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s

def sync_wait(target_mono, stop_event=None):
    while True:
        if stop_event and stop_event.is_set(): return False
        remaining = target_mono - time.monotonic()
        if remaining <= 0: return True
        if remaining > 0.0025: time.sleep(min(remaining - 0.0015, 0.05))
        else:
            while time.monotonic() < target_mono:
                if stop_event and stop_event.is_set(): return False
            return True

def interruptible_sleep(seconds, stop_event, step=0.1):
    elapsed = 0.0
    while elapsed < seconds:
        if stop_event and stop_event.is_set(): return False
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
        with self.lock: self.header = text
        self._dirty = True
    def set_status(self, text):
        with self.lock: self.status = text
        self._dirty = True
    def log(self, text):
        with self.lock: self.lines.append(text)
        self._dirty = True
    def _render(self):
        with self.lock:
            parts = []
            if self.header: parts.append(self.header)
            if self.status: parts.append(self.status)
            if self.lines: parts.append("\n".join(self.lines))
            rendered = "\n\n".join(parts)
            return rendered[-3950:] if len(rendered) > 3950 else rendered
    def start(self): self._task = asyncio.create_task(self._loop())
    def finalize(self, state):
        self._final_state = state
        self._dirty = True
    async def _loop(self):
        while True:
            await asyncio.sleep(1.0)
            if not self._dirty and self._final_state is None: continue
            self._dirty = False
            text = self._render()
            if text == self._last_text and self._final_state is None: continue
            self._last_text = text
            try:
                kb = None if self._final_state is not None else build_stop_keyboard()
                await self.message.edit_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
            except Exception as e:
                if "Message is not modified" not in str(e): print("edit err:", e)
            if self._final_state is not None: return

# ==================== LOGIN ====================
def login(msisdn, password, session=None):
    payload = {'grant_type': 'password', 'username': msisdn, 'password': password, 'client_secret': 'dca0pbLUWXVhXR266Gw1iT5rqwvvJQoN', 'client_id': 'AnaVF'}
    own_session = session is None
    sess = session or build_tuned_session(pool_size=2)
    try:
        r = sess.post(LOGIN_URL, data=payload, headers=LOGIN_HEADERS, timeout=25)
        r.raise_for_status()
        tok = r.json().get('access_token')
        if not tok: raise ValueError("Missing access_token")
        return tok
    finally:
        if own_session: sess.close()

def get_tokens(owner, password, target=TOKENS_TARGET, log=print, stop_event=None):
    tokens = [None] * target
    for attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
        if stop_event and stop_event.is_set(): break
        missing = [i for i in range(target) if tokens[i] is None]
        if not missing: break
        lock = threading.Lock()
        failed_count = [0]
        abort_flag = threading.Event()

        def worker(i, idx_in_missing):
            if abort_flag.is_set() or (stop_event and stop_event.is_set()): return
            if idx_in_missing > 0:
                wait = random.uniform(STAGGER_MIN, STAGGER_MAX)
                if not interruptible_sleep(wait, stop_event, step=0.1) or abort_flag.is_set(): return
            if abort_flag.is_set() or (stop_event and stop_event.is_set()): return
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
                    if failed_count[0] >= MAX_FAILED_TOKENS: abort_flag.set()

        with ThreadPoolExecutor(max_workers=min(len(missing), 4)) as ex:
            futures = [ex.submit(worker, i, k) for k, i in enumerate(missing)]
            for f in as_completed(futures):
                if stop_event and stop_event.is_set():
                    abort_flag.set(); break
                try: f.result()
                except Exception: pass
        if abort_flag.is_set() or (stop_event and stop_event.is_set()): break
        current = [t for t in tokens if t]
        if len(current) == target or len(current) >= TOKENS_MIN_ACCEPTABLE: break
        if attempt < LOGIN_MAX_ATTEMPTS:
            if not interruptible_sleep(LOGIN_RETRY_WAIT, stop_event): break
    return [t for t in tokens if t]

# ==================== PAYLOADS & HEADERS ====================
def build_redistribute_payload(owner, member, mi, voice, sms):
    return {
        "category": [{"listHierarchyId": "TemplateID", "value": "880"}],
        "createdBy": {"value": "MobileApp"},
        "parts": {
            "characteristicsValue": {"characteristicsValue": [
                {"characteristicName": "MI", "value": str(mi)},
                {"characteristicName": "Voice", "value": str(voice)},
                {"characteristicName": "SMS", "value": str(sms)}
            ]},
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
        return h, WEB_CG_URL, {'GUEST_LANGUAGE_ID': 'ar_SA', 'firstLogin': 'true', 'msisdn': owner}, "🌐 ويب"

# ==================== ROUND ====================
def one_round(owner, members, quota_data, tokens, round_no, stop_event, log, label="تقسيم", single_token_only=False):
    if not tokens or not members: return 0, [], []
    tasks = []
    if single_token_only:
        tasks.append(('mobile', tokens[0], members[0], 1))
    else:
        for idx, tok in enumerate(tokens[:LAUNCH_TOKENS_COUNT]):
            tasks.append(('mobile' if idx % 2 == 0 else 'web', tok, members[idx % len(members)], idx + 1))

    prepared_items = []
    for src, tok, member, i in tasks:
        headers, url, cookies, platform = build_headers(src, tok, owner)
        payload = build_redistribute_payload(owner, member, quota_data['mi'], quota_data['voice'], quota_data['sms'])
        session = build_tuned_session(pool_size=2)
        req = requests.Request("PATCH", url, data=json.dumps(payload, separators=(",", ":")), headers=headers, cookies=cookies)
        prepared_items.append((i, src, tok, member, platform, session, session.prepare_request(req)))

    barrier = threading.Barrier(len(prepared_items))
    launch_mono = time.monotonic() + SYNC_DELAY
    results, results_lock = [], threading.Lock()

    def worker(i, src, tok, member, platform, session, prepared):
        try: barrier.wait(timeout=5)
        except threading.BrokenBarrierError: pass
        if not sync_wait(launch_mono, stop_event) or stop_event.is_set(): 
            try: session.close()
            except: pass
            return
        try:
            r = session.send(prepared, timeout=25)
            res = {'idx': i, 'ok': r.status_code in (200, 201), 'member': member, 'platform': platform, 'token': tok}
        except Exception:
            res = {'idx': i, 'ok': False, 'member': member, 'platform': platform, 'token': tok}
        finally: 
            try: session.close()
            except: pass
        with results_lock: results.append(res)

    threads = [threading.Thread(target=worker, args=p, daemon=True) for p in prepared_items]
    for t in threads: t.start()
    for t in threads: t.join(timeout=32)

    successes = [r for r in results if r['ok']]
    unique_ok_members = list(dict.fromkeys(r['member'] for r in successes))
    ok_tokens = list(dict.fromkeys(r['token'] for r in successes))
    log(f"📊 نتيجة [{label}]: نجح {len(successes)} طلب (أعضاء: {len(unique_ok_members)}/{len(members)})")
    return len(unique_ok_members), unique_ok_members, ok_tokens

# ==================== ENGINE ====================
def run_engine(owner, password, members, quota_data, view: LiveView, stop_event):
    def log(m): view.log(m)

    log("🔑 جلب التوكنات...")
    tokens = get_tokens(owner, password, log=log, stop_event=stop_event)

    if stop_event.is_set() or len(tokens) < TOKENS_MIN_ACCEPTABLE:
        view.set_status("🛑 *توقف: فشل تسجيل الدخول*")
        view.finalize('stopped')
        return

    round_no = 0
    rounds_since_refresh = 0

    while not stop_event.is_set():
        round_no += 1
        rounds_since_refresh += 1

        if rounds_since_refresh > REFRESH_EVERY:
            log(f"🔁 تجديد التوكنات...")
            new_tokens = get_tokens(owner, password, log=log, stop_event=stop_event)
            if stop_event.is_set(): break
            if len(new_tokens) >= TOKENS_MIN_ACCEPTABLE:
                tokens = new_tokens
                rounds_since_refresh = 0

        log(f"▶️ محاولة تقسيم #{round_no}")
        
        ok_count, ok_members, ok_tokens = one_round(
            owner, members, quota_data, tokens, round_no, stop_event, log,
            label="تقسيم أساسي", single_token_only=False
        )

        if stop_event.is_set(): break

        if ok_count == len(members):
            log(f"🎯 التقسيم نجح لكل الأرقام ({ok_count}/{len(members)})!")
            log(f"⏳ انتظار {WAIT_AFTER_SUCCESS} ثانية قبل البدء في إرجاع الأرقام لـ 1 1 1...")
            if not interruptible_sleep(WAIT_AFTER_SUCCESS, stop_event): break

            for i, member in enumerate(ok_members):
                if stop_event.is_set(): break
                log(f"🔧 إرجاع الرقم {member} لـ 1 1 1 (رقم {i+1}/{len(ok_members)})...")
                
                tok = random.choice(ok_tokens) if ok_tokens else tokens[0]
                one_round(
                    owner, [member], FALLBACK_QUOTA, [tok],
                    round_no, stop_event, log, label="1-1-1", single_token_only=True
                )
                
                if i < len(ok_members) - 1:
                    log(f"⏳ انتظار {WAIT_BETWEEN_REVERTS} ثانية قبل الرقم اللي بعده...")
                    if not interruptible_sleep(WAIT_BETWEEN_REVERTS, stop_event): break
            
            if stop_event.is_set(): break

            log(f"⏳ انتظار {WAIT_BEFORE_RESTART} ثانية قبل إعادة العملية من الأول...")
            if not interruptible_sleep(WAIT_BEFORE_RESTART, stop_event): break
            
        else:
            log(f"⚠️ التقسيم لم ينجح للكل ({ok_count}/{len(members)}). انتظار 15 ثانية...")
            if not interruptible_sleep(15, stop_event): break

    view.set_status("🛑 *تم الإيقاف*")
    view.finalize('stopped')

# ==================== BOT ====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_use(update.effective_user.id): 
        await update.message.reply_text(f"❌ مش مسموحلك.\nID: {update.effective_user.id}")
        return
    await update.message.reply_text("أهلاً 👋\n• /run — بدء تقسيم الكوتا المتزامن")

async def run_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_use(update.effective_user.id): return ConversationHandler.END
    await update.message.reply_text("ابعتلي رقم الأونر:")
    return ASK_OWNER

async def got_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    USER_DATA[update.effective_user.id] = {'owner': update.message.text.strip()}
    await update.message.reply_text("ابعتلي كلمة السر:")
    return ASK_PASSWORD

async def got_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    USER_DATA[update.effective_user.id]['password'] = update.message.text.strip()
    try: await update.message.delete()
    except: pass
    await update.message.reply_text("ابعتلي أرقام الأعضاء (كل رقم في سطر):")
    return ASK_MEMBERS

async def got_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    members = [line.strip() for line in update.message.text.strip().split('\n') if line.strip()]
    if len(members) < 1:
        await update.message.reply_text("❌ محتاج رقم واحد على الأقل.")
        return ASK_MEMBERS
    USER_DATA[update.effective_user.id]['members'] = members
    await update.message.reply_text("ادخل الكوتا (MI Voice SMS) مفصولين بمسافة:")
    return ASK_QUOTA

async def got_quota(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().split()
    if len(text) != 3:
        await update.message.reply_text("❌ لازم 3 أرقام (MI Voice SMS).")
        return ASK_QUOTA
    
    data = USER_DATA[update.effective_user.id]
    stop_event = threading.Event()
    context.user_data['stop_event'] = stop_event
    loop = asyncio.get_running_loop()

    msg = await update.message.reply_text("🚀 جاري التجهيز...", reply_markup=build_stop_keyboard())
    view = LiveView(msg, loop, 20)
    view.set_header(f"👤 الأونر: `{data['owner']}`\n👥 الأعضاء: `{len(data['members'])}`\n📦 الكوتا: {text[0]}م | {text[1]}د | {text[2]}ر")
    view.set_status("⏳ جاري التنفيذ...")
    view.start()

    t = threading.Thread(
        target=run_engine,
        args=(data['owner'], data['password'], data['members'], {'mi': text[0], 'voice': text[1], 'sms': text[2]}, view, stop_event),
        daemon=True
    )
    t.start()

    return ConversationHandler.END

def build_stop_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 إيقاف", callback_data="stop_process")]])

async def stop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("جاري الإيقاف...")
    ev = context.user_data.get('stop_event')
    if ev: ev.set()

async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return ConversationHandler.END

def main():
    load_allowed()
    app = Application.builder().token(BOT_TOKEN).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("run", run_cmd)],
        states={
            ASK_OWNER: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_owner)],
            ASK_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_password)],
            ASK_MEMBERS: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_members)],
            ASK_QUOTA: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_quota)],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(stop_callback, pattern="^stop_process$"))
    
    print("🤖 البوت شغال...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
