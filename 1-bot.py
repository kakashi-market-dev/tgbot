#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# بوت تيليجرام ذكي للتحكم في Termux — مكتبات بايثون القياسية فقط
#
# المتغيرات المطلوبة (env):
#   BOT_TOKEN   (أو TELEGRAM_BOT_TOKEN)  توكن البوت من BotFather
#   OWNER_ID                              رقم حسابك في تيليجرام (من @userinfobot)
# اختياري:
#   PROVIDER    pollinations (افتراضي: مجاني بدون مفتاح) أو gemini أو groq
#   LLM_API_KEY                           مفتاح مجاني؛ يلزم فقط مع gemini/groq
#   GEMINI_MODEL  (افتراضي gemini-3.5-flash-lite) — 500 طلب/يوم مجانًا بدون بطاقة
#   GROQ_MODEL    (افتراضي openai/gpt-oss-120b)   — 1000 طلب/يوم مجانًا بدون بطاقة
#   CMD_TIMEOUT   مهلة الأمر بالثواني (افتراضي 60)
# ملاحظة: مزود pollinations مجاني بدون حساب، لكنه يقبل طلبًا واحدًا كل ~45 ثانية
# لكل عنوان IP، فقد يتأخر الرد قليلًا.
#
# التشغيل:  export BOT_TOKEN=... OWNER_ID=... LLM_API_KEY=... && python3 bot.py

import json, os, re, subprocess, sys, time, uuid
import urllib.request, urllib.error

BOT_TOKEN   = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or ""
OWNER_ID    = os.environ.get("OWNER_ID", "").strip()
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
PROVIDER    = os.environ.get("PROVIDER", "").strip().lower() or ("gemini" if LLM_API_KEY else "pollinations")
DEFAULT_MODELS = {"gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-120b",
                  "pollinations": "gpt-oss-20b"}
MODEL       = os.environ.get("GEMINI_MODEL" if PROVIDER == "gemini" else "GROQ_MODEL" if PROVIDER == "groq" else "POLLI_MODEL",
                             DEFAULT_MODELS.get(PROVIDER, "gpt-oss-20b"))
CMD_TIMEOUT = int(os.environ.get("CMD_TIMEOUT", "60"))
MAX_OUT     = 3000          # أقصى طول لمخرجات الأمر قبل القص
TG_MSG_MAX  = 4000          # حد رسالة تيليجرام 4096
PENDING_TTL = 120           # صلاحية طلب التأكيد بالثواني

TG_API = "https://api.telegram.org/bot" + BOT_TOKEN

# أوامر خطيرة تحتاج تأكيدًا قبل التنفيذ
DANGER_PATTERNS = [
    r"\brm\b", r"\bdd\b", r"\bmkfs", r"\bshred\b",
    r"\bchmod\b[^\n]*\s-R", r"\bchown\b[^\n]*\s-R",
    r"\bpkg\s+(uninstall|remove|autoremove)\b",
    r"\bapt(-get)?\s+(remove|purge)\b", r"\bpip3?\s+uninstall\b",
    r"\bpkill\b", r"\bkillall\b", r"\bkill\s+-9", r"\breboot\b", r"\bshutdown\b",
    r"\bsu\b", r"\bsudo\b", r"\bpasswd\b",
    r">\s*/sdcard", r">\s*/storage", r">\s*/data/data",
    r"\bmv\b[^\n]*\s/dev/null",
    r"curl[^\n|]*\|\s*(ba)?sh", r"wget[^\n|]*\|\s*(ba)?sh",
    r"\bfind\b[^\n]*-delete", r"\bhistory\s+-c\b", r":\(\)\s*\{",
]

SYSTEM_PLAN = """أنت مساعد ذكي يتحكم في هاتف أندرويد عليه Termux (لينكس).
المستخدم يكتب لك بالعربية. مهمتك أن تفهم طلبه وترد بصيغة JSON فقط، بدون أي نص خارج JSON:
- لو الطلب يحتاج أمر شل: {"type":"command","command":"الأمر هنا","plan":"شرح قصير بالعربية لما سيفعله الأمر"}
- لو الطلب كلام عادي أو سؤال لا يحتاج أمرًا: {"type":"chat","reply":"ردك بالعربية"}
قواعد الأوامر:
- أمر واحد فقط في كل مرة، ويمكن ربط أوامر بـ && عند الحاجة.
- البيئة Termux على أندرويد: لا يوجد root، مدير الحزم هو pkg، والملفات الشخصية في /data/data/com.termux/files/home و /sdcard.
- لا تقترح أوامر مدمرة إلا إذا طلبها المستخدم صراحة.
- اكتب plan و reply بالعربية الفصحى البسيطة دائمًا."""

SYSTEM_EXPLAIN = """أنت مساعد يشرح نتائج أوامر الشل لمبتدئ، بالعربية.
أعطيك الأمر وكود الخروج والمخرجات. اشرح باختصار (3 أسطر كحد أقصى): ماذا حدث، وهل نجح الأمر أم لا، وأي خطأ بمعناه البسيط. لا تستخدم JSON، نص عادي فقط."""

pending = {}  # confirm_id -> {"command": str, "ts": float}


# ---------- HTTP ----------
def http_json(url, payload, headers=None, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# ---------- تيليجرام ----------
def tg(method, **payload):
    try:
        return http_json(TG_API + "/" + method, payload, timeout=35)
    except Exception as e:
        print("telegram error %s: %s" % (method, e), file=sys.stderr)
        return None


def send_text(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if len(text) <= TG_MSG_MAX:
        return tg("sendMessage", **payload)
    # قصّ الرسائل الطويلة إلى أجزاء
    out = None
    for i in range(0, len(text), TG_MSG_MAX):
        p = dict(payload); p["text"] = text[i:i + TG_MSG_MAX]
        if i: p.pop("reply_markup", None)
        out = tg("sendMessage", **p)
    return out


# ---------- الذكاء الاصطناعي ----------
POLLI_MIN_INTERVAL = 46   # مزود pollinations: طلب واحد كل ~45 ثانية لكل IP
_last_polli_call = [0.0]


def call_llm(system, user, want_json=True):
    if PROVIDER == "pollinations":
        return call_pollinations(system, user, want_json)
    if PROVIDER == "groq":
        r = http_json(
            "https://api.groq.com/openai/v1/chat/completions",
            {"model": MODEL,
             "messages": [{"role": "system", "content": system},
                          {"role": "user", "content": user}],
             "temperature": 0.2,
             **({"response_format": {"type": "json_object"}} if want_json else {})},
            headers={"Authorization": "Bearer " + LLM_API_KEY})
        return r["choices"][0]["message"]["content"]
    # gemini
    r = http_json(
        "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % MODEL,
        {"system_instruction": {"parts": [{"text": system}]},
         "contents": [{"role": "user", "parts": [{"text": user}]}],
         "generationConfig": dict({"temperature": 0.2},
                                  **({"responseMimeType": "application/json"} if want_json else {}))},
        headers={"x-goog-api-key": LLM_API_KEY})
    return "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"])


def call_pollinations(system, user, want_json=True):
    """واجهة مجانية بدون مفتاح. تنتظر دورها بين الطلبات وتعيد المحاولة عند 402/429."""
    payload = {"model": MODEL,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}],
               "temperature": 0.2,
               **({"response_format": {"type": "json_object"}} if want_json else {})}
    for attempt in range(3):
        wait = POLLI_MIN_INTERVAL - (time.time() - _last_polli_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_polli_call[0] = time.time()
        try:
            r = http_json("https://text.pollinations.ai/openai", payload, timeout=60)
            return r["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            if e.code in (402, 429) and attempt < 2:
                try:
                    retry = int(e.headers.get("Retry-After", "50"))
                except Exception:
                    retry = 50
                time.sleep(min(max(retry, 5), 60) + 1)
                continue
            raise
    raise RuntimeError("pollinations busy")


def parse_plan(raw):
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return None


# ---------- التنفيذ ----------
def is_dangerous(cmd):
    return any(re.search(p, cmd) for p in DANGER_PATTERNS)


def run_command(cmd):
    """يرجع (exit_code, output) مع مهلة وقصّ للمخرجات."""
    try:
        proc = subprocess.run(["bash", "-c", cmd], capture_output=True,
                              text=True, timeout=CMD_TIMEOUT, errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        code = proc.returncode
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        out += "\n[انتهت المهلة بعد %d ثانية، تم إيقاف الأمر]" % CMD_TIMEOUT
        code = 124
    except Exception as e:
        return 1, "تعذر تشغيل الأمر: %s" % e
    truncated = len(out) > MAX_OUT
    if truncated:
        out = out[:MAX_OUT] + "\n...[تم قص المخرجات، الطول الكامل %d حرف]" % len(out)
    return code, (out.strip() or "(لا توجد مخرجات)")


def run_and_explain(chat_id, cmd, plan=""):
    code, out = run_command(cmd)
    header = "الأمر: %s\nكود الخروج: %s" % (cmd, code)
    try:
        explain = call_llm(SYSTEM_EXPLAIN,
                           "%s\nالمخرجات:\n%s" % (header, out),
                           want_json=False).strip()
    except Exception as e:
        explain = "(تعذر توليد الشرح: %s)" % e
    send_text(chat_id, "%s\n\nالنتيجة (كود الخروج %s):\n%s\n\nالشرح: %s"
              % (("⚙️ " + plan + "\n\n") if plan else "", code, out, explain))


# ---------- منطق الرسائل ----------
def handle_text(chat_id, text):
    try:
        raw = call_llm(SYSTEM_PLAN, text)
    except Exception as e:
        send_text(chat_id, "❌ خطأ في الاتصال بالذكاء الاصطناعي: %s" % e)
        return
    plan = parse_plan(raw)
    if not plan or plan.get("type") not in ("command", "chat"):
        send_text(chat_id, "لم أفهم رد الذكاء الاصطناعي. حاول إعادة صياغة طلبك.")
        return
    if plan["type"] == "chat":
        send_text(chat_id, str(plan.get("reply", "...")))
        return
    cmd = str(plan.get("command", "")).strip()
    if not cmd:
        send_text(chat_id, "الذكاء الاصطناعي لم يقترح أمرًا. حاول بصياغة أخرى.")
        return
    note = str(plan.get("plan", "")).strip()
    if is_dangerous(cmd):
        cid = uuid.uuid4().hex[:8]
        pending[cid] = {"command": cmd, "plan": note, "ts": time.time()}
        kb = {"inline_keyboard": [[
            {"text": "✅ نعم، نفّذ", "callback_data": "yes:" + cid},
            {"text": "❌ لا، ألغِ", "callback_data": "no:" + cid}]]}
        send_text(chat_id,
                  "⚠️ أمر خطير يحتاج تأكيدك:\n%s\n\n%s\n\nهل تنفّذه؟"
                  % (cmd, note), reply_markup=kb)
    else:
        run_and_explain(chat_id, cmd, note)


def handle_callback(cb):
    chat_id = cb.get("message", {}).get("chat", {}).get("id")
    data = cb.get("data", "")
    tg("answerCallbackQuery", callback_query_id=cb.get("id"))
    if not chat_id:
        return
    try:
        action, cid = data.split(":", 1)
    except ValueError:
        return
    item = pending.pop(cid, None)
    if not item:
        send_text(chat_id, "انتهت صلاحية طلب التأكيد هذا. أعد إرسال طلبك.")
        return
    if action == "yes":
        send_text(chat_id, "✅ جارٍ التنفيذ...")
        run_and_explain(chat_id, item["command"], item.get("plan", ""))
    else:
        send_text(chat_id, "❎ تم الإلغاء.")


def handle_update(upd):
    if "callback_query" in upd:
        cb = upd["callback_query"]
        if str(cb.get("from", {}).get("id")) == OWNER_ID:
            handle_callback(cb)
        return
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    if str(msg.get("from", {}).get("id")) != OWNER_ID:
        return  # تجاهل أي شخص غير المالك
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if text == "/start":
        send_text(msg["chat"]["id"],
                  "أهلاً بك! اكتب طلبك بالعربية وسأقترح الأمر وأنفّذه وأشرح النتيجة.\n"
                  "الأوامر الخطيرة سأطلب تأكيدك قبل تنفيذها.")
        return
    # تنظيف طلبات التأكيد المنتهية
    now = time.time()
    for cid in [c for c, v in pending.items() if now - v["ts"] > PENDING_TTL]:
        pending.pop(cid, None)
    handle_text(msg["chat"]["id"], text)


def main():
    if not BOT_TOKEN or not OWNER_ID:
        sys.exit("عيّن المتغيرات أولاً: BOT_TOKEN و OWNER_ID")
    if PROVIDER != "pollinations" and not LLM_API_KEY:
        sys.exit("مزود %s يحتاج LLM_API_KEY" % PROVIDER)
    print("البوت يعمل... المزود: %s / النموذج: %s" % (PROVIDER, MODEL))
    offset = 0
    while True:
        try:
            r = tg("getUpdates", offset=offset, timeout=25)
            if r and r.get("ok"):
                for upd in r.get("result", []):
                    offset = upd["update_id"] + 1
                    try:
                        handle_update(upd)
                    except Exception as e:
                        print("update error: %s" % e, file=sys.stderr)
            else:
                time.sleep(3)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print("poll error: %s" % e, file=sys.stderr)
            time.sleep(5)


if __name__ == "__main__":
    main()
