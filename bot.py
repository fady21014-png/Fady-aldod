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
BOT_TOKEN = os.getenv("BOT_TOKEN")
admin_env = os.getenv("ADMIN_ID", "")
try:
    ADMIN_IDS = [int(x.strip()) for x in admin_env.split(",") if x.strip()]
except ValueError:
    ADMIN_IDS = []

if not BOT_TOKEN:
    raise ValueError("❌ خطأ: لم يتم العثور على BOT_TOKEN في متغيرات البيئة.")
if not ADMIN_IDS:
    raise ValueError("❌ خطأ: لم يتم العثور على ADMIN_ID في متغيرات البيئة.")

print(f"✅ تم تحميل الإعدادات. الآيدي: {ADMIN_IDS}")

# الإعدادات الجديدة
WAIT_HALF_MINUTE = 30
TOKENS_TARGET = 8  # محتاجين 8 توكنات
PRE_LAUNCH_WAIT = 5 # الانتظار 5 ثواني قبل الضرب

# ==================== بصمات الـ 8 أجهزة المختلفة ====================
DEVICE_PROFILES = [
    {"device_id": "f697c5a6fddf1ba7", "ua": "okhttp/4.12.0", "x-dev": "Xiaomi 25098RA98G", "ver": "2026.8.1.1", "build": "1198", "os": "16"},
    {"device_id": "7542adb4386b7f88", "ua": "okhttp/4.11.0", "x-dev": "Samsung SM-A165F", "ver": "2025.11.1", "build": "1063", "os": "16"},
    {"device_id": "2ce52ca749270036", "ua": "okhttp/4.10.0", "x-dev": "Xiaomi Redmi Note 7S", "ver": "2026.4.1", "build": "1139", "os": "10"},
    {"device_id": "a37fcec963ac36ba", "ua": "okhttp/4.9.3", "x-dev": "INFINIX Infinix X6870", "ver": "2025.10.3", "build": "1050", "os": "16"},
    {"device_id": "1a2b3c4d5e6f7g8h", "ua": "okhttp/4.8.1", "x-dev": "Huawei P30 Lite", "ver": "2026.2.5", "build": "1105", "os": "12"},
    {"device_id": "9i8h7g6f5e4d3c2b", "ua": "okhttp/4.7.2", "x-dev": "Oppo A15", "ver": "2026.1.0", "build": "1090", "os": "11"},
    {"device_id": "5e4d3c2b1a0f9e8d", "ua": "okhttp/4.12.0", "x-dev": "Realme C25", "ver": "2026.0.9", "build": "1080", "os": "10"},
    {"device_id": "a1b2c3d4e5f6a7b8", "ua": "okhttp/4.11.0", "x-dev": "Tecno Spark 8", "ver": "2025.9.5", "build": "1070", "os": "10"}
]

# ==================== الصلاحيات ====================
ALLOWED_USERS = list(ADMIN_IDS)
ALLOWED_FILE = "allowed_users.json"

SYNC_DELAY = 0.35
STAGGER_MIN = 1.5
STAGGER_MAX = 3.5

LOGIN_URL     = "https://mobile.vodafone.com.eg/auth/realms/vf-realm/protocol/openid-connect/token"
MOBILE_CG_URL = "https://mobile.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"
WEB_CG_URL    = "https://web.vodafone.com.eg/services/dxl/cg/customerGroupAPI/customerGroup"

ASK_OWNER, ASK_PASSWORD, ASK_MEMBERS, ASK_QUOTA = range(4)
USER_DATA = {}

# ==================== أدوات ====================
def load_allowed():
    global ALLOWED_USERS
    try:
        with open(ALLOWED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            ALLOWED_USERS = sorted(list(set(ALLOWED_USERS + data)))
    except FileNotFoundError: save_allowed()
    except Exception as e: print("load allowed err:", e)

def save_allowed():
    try:
        with open(ALLOWED_FILE, "w", encoding="utf-8") as f:
            json.dump(ALLOWED_USERS, f, ensure_ascii=False, indent=2)
    except Exception as e: print("save allowed err:", e)

def is_admin(uid: int) -> bool: return uid in ADMIN_IDS
def can_use(uid: int) -> bool: return is_admin(uid) or uid in ALLOWED_USERS

def build_tuned_session(pool_size=10):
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

# ==================== LOGIN & TOKENS ====================
def login_with_profile(msisdn, password, profile):
    headers = {
        'User-Agent': profile["ua"], 'Accept': "application/json, text/plain, */*",
        'silentLogin': "true", 'clientId': "AnaVodafoneAndroid", 'Accept-Language': "ar",
        'x-agent-device': profile["x-dev"], 'x-agent-version': profile["ver"],
        'x-agent-build': profile["build"], 'device-id': profile["device_id"]
    }
    payload = {'grant_type': 'password', 'username': msisdn, 'password': password, 'client_secret': 'dca0pbLUWXVhXR266Gw1iT5rqwvvJQoN', 'client_id': 'AnaVF'}
    sess = build_tuned_session(2)
    try:
        r = sess.post(LOGIN_URL, data=payload, headers=headers, timeout=25)
        r.raise_for_status()
        return r.json().get('access_token')
    finally:
        sess.close()

def get_8_tokens(owner, password, log=print, stop_event=None):
    tokens = []
    for i in range(TOKENS_TARGET):
        if stop_event and stop_event.is_set(): break
        profile = DEVICE_PROFILES[i % len(DEVICE_PROFILES)]
        log(f"🔑 جلب توكن #{i+1} ({profile['x-dev']})...")
        try:
            tok = login_with_profile(owner, password, profile)
            tokens.append({"token": tok, "profile": profile})
            log(f"🔑 توكن #{i+1} ✅")
        except Exception:
            log(f"🔑 توكن #{i+1} ❌ فشل!")
        time.sleep(random.uniform(STAGGER_MIN, STAGGER_MAX))
    return tokens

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

def build_headers(source_type, token_info, owner):
    token = token_info["token"]
    profile = token_info["profile"]
    if source_type == 'mobile':
        h = {
            'User-Agent': profile["ua"], 'Connection': "Keep-Alive", 'Accept': "application/json",
            'api-version': "v2", 'device-id': profile["device_id"], 'x-agent-operatingsystem': profile["os"],
            'clientId': "AnaVodafoneAndroid", 'x-agent-device': profile["x-dev"],
            'x-agent-version': profile["ver"], 'x-agent-build': profile["build"],
            'Accept-Language': "ar", 'Content-Type': "application/json; charset=UTF-8",
            'Authorization': f'Bearer {token}', 'msisdn': owner
        }
        return h, MOBILE_CG_URL, None, f"📱 {profile['x-dev']}"
    else:
        h = {
            'Accept': 'application/json', 'Accept-Language': 'AR', 'Content-Type': 'application/json',
            'Origin': 'https://web.vodafone.com.eg', 'Referer': 'https://web.vodafone.com.eg/spa/familySharing',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'clientId': 'WebsiteConsumer',
            'api-version': 'v2', 'Authorization': f'Bearer {token}', 'msisdn': owner
        }
        cookies = {'GUEST_LANGUAGE_ID': 'ar_SA', 'firstLogin': 'true', 'msisdn': owner}
        return h, WEB_CG_URL, cookies, "🌐 ويب"

# ==================== THE 8-SHOT BURST ROUND ====================
def launch_8_requests(owner, members, quota_data, tokens, stop_event, log):
    if len(tokens) < 8:
        log("⚠️ مفيش 8 توكنات جاهزة!")
        return

    log("🛠️ جاري تجهيز الـ 8 طلبات (4 ويب + 4 أبلكيشن)...")
    
    prepared_items = []
    # بنجهز 8 طلبات (كل طلب بياخد توكن مختلف وجهاز مختلف)
    # بنوزعهم بالتبادل: مرة موبايل، مرة ويب، وهكذا
    for i in range(8):
        src = 'mobile' if i % 2 == 0 else 'web'
        tok_info = tokens[i]
        member = members[i % len(members)] # بيوزع على الفردين بالتبادل
        headers, url, cookies, platform = build_headers(src, tok_info, owner)
        payload = build_redistribute_payload(owner, member, quota_data['mi'], quota_data['voice'], quota_data['sms'])
        
        session = build_tuned_session(2)
        req = requests.Request("PATCH", url, data=json.dumps(payload, separators=(",", ":")), headers=headers, cookies=cookies)
        prepared = session.prepare_request(req)
        prepared_items.append((i, src, tok_info, member, platform, session, prepared))

    # العد التنازلي 5 ثواني
    log("⏳ انتظار 5 ثواني قبل إطلاق النار (تجهيز)...")
    for sec in range(5, 0, -1):
        if stop_event.is_set(): return
        log(f"⏱️ {sec}...")
        time.sleep(1)

    log("🚀 إطلاق الـ 8 طلبات الآن في نفس اللحظة!")
    
    # الضربة المتزامنة
    barrier = threading.Barrier(8)
    launch_mono = time.monotonic() + 0.1
    results, results_lock = [], threading.Lock()

    def worker(i, src, tok_info, member, platform, session, prepared):
        try: barrier.wait(timeout=5)
        except threading.BrokenBarrierError: pass
        if not sync_wait(launch_mono, stop_event) or stop_event.is_set(): 
            session.close()
            return
        try:
            r = session.send(prepared, timeout=25)
            res = {'idx': i, 'ok': r.status_code in (200, 201), 'member': member, 'platform': platform}
        except Exception:
            res = {'idx': i, 'ok': False, 'member': member, 'platform': platform}
        finally: 
            session.close()
        with results_lock: results.append(res)

    threads = [threading.Thread(target=worker, args=p, daemon=True) for p in prepared_items]
    for t in threads: t.start()
    for t in threads: t.join(timeout=32)

    successes = [r for r in results if r['ok']]
    for r in results:
        mark = "✅" if r['ok'] else "❌"
        log(f"{mark} {r['platform']} -> {r['member']}")
        
    log(f"📊 نتيجة الضربة: نجح {len(successes)} من 8 طلبات.")

# ==================== ENGINE ====================
def run_engine(owner, password, members, quota_data, view: LiveView, stop_event):
    def log(m): view.log(m)

    log(f"🔑 جلب {TOKENS_TARGET} توكنات (أجهزة مختلفة)...")
    tokens = get_8_tokens(owner, password, log=log, stop_event=stop_event)

    if len(tokens) < TOKENS_TARGET:
        log(f"❌ فشل جلب 8 توكنات. معايا {len(tokens)} بس. توقف.")
        view.set_status("🛑 *توقف: لم يتم جلب 8 توكنات*")
        view.finalize('stopped')
        return

    log("✅ الـ 8 توكنات جاهزة 100%!")
    
    round_no = 0
    while not stop_event.is_set():
        round_no += 1
        log(f"▶️ بدء الجولة #{round_no}")
        
        launch_8_requests(owner, members, quota_data, tokens, stop_event, log)

        if stop_event.is_set(): break

        log(f"⏳ انتظار {WAIT_HALF_MINUTE} ثانية قبل الجولة التالية...")
        if not interruptible_sleep(WAIT_HALF_MINUTE, stop_event): break

    view.set_status("🛑 *تم الإيقاف*")
    view.finalize('stopped')

# ==================== BOT INTERFACE ====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_use(update.effective_user.id): 
        await update.message.reply_text(f"❌ مش مسموحلك.\nID: {update.effective_user.id}")
        return
    await update.message.reply_text("أهلاً 👋\n• /run — بدء تقسيم الكوتا (8 طلبات)")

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
