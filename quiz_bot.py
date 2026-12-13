import os, io, json, re, asyncio, time
import httpx
from pypdf import PdfReader
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, BotCommand
from telegram.error import RetryAfter, TelegramError, Forbidden, BadRequest
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, PollHandler, ContextTypes, filters, CallbackQueryHandler

HOME = os.path.expanduser("~")
try:
    for line in open(os.path.join(HOME, ".botenv")):
        k, _, v = line.strip().partition("=")
        if k and v:
            os.environ[k] = v.strip("\"'")
except FileNotFoundError:
    pass

BOT_TOKEN = os.environ["BOT_TOKEN"]
API_KEY = os.environ["GEMINI_API_KEY"]
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
API = "https://generativelanguage.googleapis.com/v1beta/models"
MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash-lite"]
MAX_CHARS = 60000
BATCH = 15           # questions per Gemini call
DEFAULT_COUNT = 10
CHANNEL_FILE = os.path.join(HOME, ".botchannel")
FENCE = chr(96) * 3
STATS_FILE = os.path.join(HOME, ".botstats.json")
def build_help():
    h = "Bot commands:\n"
    if "tfmode" in globals():
        h += ("\nModes:\n"
              "/tf off : multiple choice only\n"
              "/tf on : true/false only\n"
              "/tf mix 20 10 : one run with exactly 20 MCQ + 10 True/False (any numbers)\n")
    h += ("\nHow many:\n"
          "/count 25 : questions per run (any number)\n"
          "\nChannel:\n"
          "/channel @name : set the target channel\n"
          "/status : show current settings\n"
          "\nOther:\n"
          "/menu : tap-buttons for modes, count and review\n"
          "/reset : clear saved instructions\n"
          "/myid : show your Telegram ID\n")
    if "publish_or_review" in globals():
        h += ("\nReview before posting:\n"
              "/review on : you approve each batch first\n"
              "/review off : post straight to the channel\n"
              "/yes : publish the waiting batch\n"
              "/no : cancel it\n")
    h += ("\nSend a PDF, photos or a long text and the bot makes quiz questions from it. "
          "Extra instructions (topic, difficulty) go in the caption or as a short text.")
    return h


HELP = build_help()


def correct_kw(ans):
    import inspect, telegram
    if "correct_option_ids" in inspect.signature(telegram.Bot.send_poll).parameters:
        return {"correct_option_ids": [ans]}
    return {"correct_option_id": ans}


def load_channel():
    try:
        v = open(CHANNEL_FILE).read().strip()
        return int(v) if re.fullmatch(r"-?\d+", v) else v
    except Exception:
        return None


def owner_only(fn):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        u = update.effective_user
        if OWNER_ID == 0:
            if update.message and update.message.text and update.message.text.startswith("/myid"):
                return await fn(update, context)
            return
        if not u or u.id != OWNER_ID or update.effective_chat.type != "private":
            return
        return await fn(update, context)
    return wrapper


MODE_FILE = os.path.join(HOME, ".botmode")
TEXT_MIN = 200
IMAGES = []


def load_mode():
    try:
        return open(MODE_FILE).read().strip() or "mcq"
    except Exception:
        return "mcq"


def img_parts():
    return [{"inline_data": {"mime_type": m, "data": d}} for m, d in IMAGES]


def tf_prompt(text, instr, n, previous):
    prev = ""
    if previous:
        prev = "Already written, do NOT repeat or rephrase these:\n- " + "\n- ".join(previous[-80:]) + "\n\n"
    return (
        "You are a nursing exam question writer. Create exactly " + str(n) + " TRUE/FALSE statements "
        "from the material below, in ENGLISH. Each is ONE clear factual statement (a short sentence, "
        "no question mark) that is either true or false according to the material. "
        "Make about half true and half false. False ones must be plausible but wrong, never silly.\n"
        "EXTRA INSTRUCTIONS: " + (instr or "none") + "\n\n" + prev +
        'Return ONLY a JSON array like: [{"question": "statement", "answer": true, "explanation": "..."}]\n'
        "Rules: statement under 250 characters, answer is true or false (JSON boolean), "
        "explanation under 200 characters. Use only the material. Cover different parts of it.\n\nTEXT:\n" + text)


MIX_FILE = os.path.join(HOME, ".botmix")


def mix_counts():
    try:
        x, y = open(MIX_FILE).read().split()[:2]
        x, y = int(x), int(y)
        return (x, y) if x + y > 0 else None
    except Exception:
        return None


def mix_prompt(text, instr, n, previous):
    prev = ""
    if previous:
        prev = "Already written, do NOT repeat or rephrase these:\n- " + "\n- ".join(previous[-80:]) + "\n\n"
    return (
        "You are a nursing exam question writer. Create exactly " + str(n) + " questions from the "
        "material below, in ENGLISH, MIXING two kinds: about half multiple choice and about half "
        "TRUE/FALSE statements. Alternate between the two kinds.\n"
        "Multiple choice: one clear question with exactly 4 options and exactly one correct answer.\n"
        "True/False: ONE clear factual statement (a short sentence, no question mark) that is either "
        "true or false according to the material; about half of the true/false ones true and half false. "
        "False ones must be plausible but wrong, never silly.\n"
        "EXTRA INSTRUCTIONS: " + (instr or "none") + "\n\n" + prev +
        'Return ONLY a JSON array. Each item is either {"type": "mcq", "question": "...", "options": '
        '["A", "B", "C", "D"], "answer": 0, "explanation": "..."} (answer = 0-based index of the correct '
        'option) or {"type": "tf", "question": "statement", "answer": true, "explanation": "..."} '
        "(answer = JSON boolean).\n"
        "Rules: each question or statement under 250 characters, explanation under 200 characters. "
        "Use only the material. Cover different parts of it.\n\nTEXT:\n" + text)


def build_prompt(text, instr, n, previous):
    m = load_mode()
    if m == "tf":
        return tf_prompt(text, instr, n, previous)
    if m == "mix":
        return mix_prompt(text, instr, n, previous)
    prev = ""
    if previous:
        prev = "Already written, do NOT repeat or rephrase these:\n- " + "\n- ".join(previous[-80:]) + "\n\n"
    return (
        "You are a nursing exam question writer. Create exactly " + str(n) + " multiple-choice questions "
        "from the TEXT below, in ENGLISH unless the extra instructions ask for another language. "
        "4 options each unless told otherwise.\n"
        "EXTRA INSTRUCTIONS: " + (instr or "none") + "\n\n" + prev +
        'Return ONLY a JSON array like: [{"question": "...", "options": ["...", "..."], '
        '"answer": 0, "explanation": "..."}]\n'
        "Rules: question under 300 characters, 2 to 10 options each under 100 characters, "
        "explanation under 200 characters, answer is the 0-based index of the correct option. "
        "Use only the text. Cover different parts of the text.\n\nTEXT:\n" + text)


def call_model(model, prompt):
    r = httpx.post(
        API + "/" + model + ":generateContent",
        headers={"x-goog-api-key": API_KEY, "content-type": "application/json"},
        json={"contents": [{"parts": img_parts() + [{"text": prompt}]}],
              "generationConfig": {"responseMimeType": "application/json"}},
        timeout=180)
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def parse(raw):
    raw = raw.strip().replace(FENCE + "json", "").replace(FENCE, "").strip()
    data = json.loads(raw)
    if isinstance(data, dict):
        data = data.get("questions", [])
    if load_mode() == "tf":
        out = []
        for q in data:
            try:
                a = q["answer"]
                if isinstance(a, str):
                    a = a.strip().lower() in ("true", "t", "yes", "1")
                out.append({"question": q["question"], "options": ["True", "False"],
                            "answer": 0 if a else 1, "explanation": q.get("explanation", "")})
            except Exception:
                pass
        return out
    if load_mode() == "mix":
        out = []
        for q in data:
            try:
                t = str(q.get("type", "")).strip().lower()
                if t in ("tf", "truefalse", "true_false", "true/false") or "options" not in q:
                    a = q["answer"]
                    if isinstance(a, str):
                        a = a.strip().lower() in ("true", "t", "yes", "1")
                    out.append({"question": q["question"], "options": ["True", "False"],
                                "answer": 0 if a else 1, "explanation": q.get("explanation", "")})
                else:
                    opts = [str(o) for o in q["options"]][:10]
                    if len(opts) < 2:
                        continue
                    idx = q.get("answer", 0)
                    if isinstance(idx, str):
                        u = idx.strip().upper()
                        idx = "ABCD".find(u[0]) if u else -1
                        if idx < 0:
                            for k, o in enumerate(opts):
                                if o.strip().upper().startswith(u):
                                    idx = k
                                    break
                    if not isinstance(idx, int) or idx < 0 or idx >= len(opts):
                        idx = 0
                    out.append({"question": q["question"], "options": opts,
                                "answer": idx, "explanation": q.get("explanation", "")})
            except Exception:
                pass
        return out
    return data


def discover():
    r = httpx.get(API + "?pageSize=200", headers={"x-goog-api-key": API_KEY}, timeout=30)
    r.raise_for_status()
    bad = ("tts", "audio", "live", "image", "embed", "veo", "imagen",
           "robotics", "computer", "omni", "exp", "preview")
    out = []
    for m in r.json().get("models", []):
        n = m["name"].split("/")[-1]
        if ("generateContent" in m.get("supportedGenerationMethods", [])
                and "flash" in n and not any(b in n for b in bad)):
            out.append(n)
    return sorted(set(out), reverse=True)


def generate_batch(prompt):
    last, tried = "unknown", set()
    for attempt in (0, 1):
        if attempt == 0:
            models = MODELS
        else:
            try:
                models = [m for m in discover() if m not in tried][:4]
            except Exception:
                break
        for m in models:
            tried.add(m)
            try:
                return parse(call_model(m, prompt))
            except httpx.HTTPStatusError as e:
                last = m + ": HTTP " + str(e.response.status_code)
            except Exception as e:
                last = m + ": " + type(e).__name__
    raise RuntimeError("All models failed (" + last + ")")


def valid(q):
    try:
        opts = q["options"]
        return (str(q["question"]).strip() and 2 <= len(opts) <= 10
                and 0 <= int(q["answer"]) < len(opts))
    except Exception:
        return False


def generate(text, instr, total):
    pr = mix_counts() if load_mode() == "mix" else None
    if not pr:
        return generate_one(text, instr, total)
    n_mcq, n_tf = pr
    mcqs, tfs = [], []
    try:
        open(MODE_FILE, "w").write("mcq")
        if n_mcq:
            mcqs = generate_one(text, instr, n_mcq)
        open(MODE_FILE, "w").write("tf")
        if n_tf:
            tfs = generate_one(text, instr, n_tf)
    finally:
        open(MODE_FILE, "w").write("mix")
    out, i, j = [], 0, 0
    while i < len(mcqs) or j < len(tfs):
        if i < len(mcqs):
            out.append(mcqs[i])
            i += 1
        if j < len(tfs):
            out.append(tfs[j])
            j += 1
    return out


def generate_one(text, instr, total):
    """Ask in batches until `total` valid, non-duplicate questions or no progress."""
    got, seen, stalls = [], set(), 0
    while len(got) < total and stalls < 3:
        need = min(BATCH, total - len(got))
        prompt = build_prompt(text, instr, need, [str(q["question"])[:120] for q in got])
        try:
            batch = generate_batch(prompt)
        except RuntimeError:
            if got:
                break
            raise
        added = 0
        for q in batch:
            key = re.sub(r"\W+", " ", str(q.get("question", "")).lower()).strip() if isinstance(q, dict) else ""
            if key and key not in seen and valid(q) and len(got) < total:
                seen.add(key)
                got.append(q)
                added += 1
        stalls = 0 if added else stalls + 1
    return got


def extract(data):
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def load_stats():
    try:
        return json.load(open(STATS_FILE))
    except Exception:
        return {}


def save_stats(st):
    tmp = STATS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATS_FILE)


async def on_poll(update, context):
    p = update.poll
    if not p:
        return
    st = load_stats()
    if p.id in st:
        st[p.id]["votes"] = [o.voter_count for o in p.options]
        st[p.id]["total"] = p.total_voter_count
        save_stats(st)


@owner_only
async def stats(update, context):
    st = load_stats()
    if not st:
        await update.message.reply_text("No quiz stats yet. They are recorded for quizzes this bot posts after this update, and fill in as people vote.")
        return
    items = sorted(st.values(), key=lambda x: x["t"])[-15:]
    tot_v, tot_c = 0, 0
    blocks = []
    for i, it in enumerate(items, 1):
        v = it["votes"]
        t = it["total"]
        c = v[it["ans"]] if it["ans"] < len(v) else 0
        tot_v += t
        tot_c += c
        pct = (str(round(100 * c / t)) + "%") if t else "-"
        lines = [str(i) + ". " + it["q"][:90], "Voters: " + str(t) + " | Correct: " + str(c) + " (" + pct + ")"]
        for j, o in enumerate(it["opts"]):
            lines.append(("  [correct] " if j == it["ans"] else "  ") + o[:40] + ": " + str(v[j] if j < len(v) else 0))
        blocks.append("\n".join(lines))
    head = "Voting stats, last " + str(len(items)) + " quizzes\nTotal votes: " + str(tot_v)
    if tot_v:
        head += " | Correct overall: " + str(round(100 * tot_c / tot_v)) + "%"
    out, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 2 > 3500:
            out.append(cur)
            cur = b
        else:
            cur += "\n\n" + b
    out.append(cur)
    for part in out:
        await update.message.reply_text(part)


async def send_polls(context, chat_id, questions):
    sent, last_err = 0, ""
    for q in questions:
        try:
            opts = [str(o)[:100] for o in q["options"]][:10]
            ans = int(q["answer"])
            if len(opts) < 2 or not 0 <= ans < len(opts):
                continue
            for _ in range(3):
                try:
                    m = await context.bot.send_poll(
                        chat_id=chat_id, question=str(q["question"])[:300], options=opts,
                        type="quiz", **correct_kw(ans),
                        explanation=(str(q.get("explanation", ""))[:200] or None),
                        is_anonymous=True)
                    try:
                        st = load_stats()
                        st[m.poll.id] = {"q": str(q["question"])[:300], "opts": opts, "ans": ans,
                                         "votes": [0] * len(opts), "total": 0, "t": int(time.time())}
                        for k in sorted(st, key=lambda x: st[x]["t"])[:-300]:
                            del st[k]
                        save_stats(st)
                    except Exception:
                        pass
                    sent += 1
                    break
                except RetryAfter as e:
                    ra = e.retry_after
                    secs = ra.total_seconds() if hasattr(ra, "total_seconds") else ra
                    await asyncio.sleep(secs + 1)
            await asyncio.sleep(3.5)
        except TelegramError as e:
            last_err = str(e)
            if "chat not found" in last_err.lower() or "forbidden" in last_err.lower() or "not enough rights" in last_err.lower():
                break
        except Exception as e:
            last_err = str(e)
    return sent, last_err


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await update.message.reply_text("Your Telegram ID: " + str(update.effective_user.id))


@owner_only
async def start(update, context):
    await update.message.reply_text(build_help())


@owner_only
async def reset(update, context):
    context.user_data.pop("instr", None)
    await update.message.reply_text("Instructions cleared ✅")


@owner_only
async def channel(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /channel @channelname  or  /channel -1001234567890")
        return
    target = context.args[0].strip()
    if not (target.startswith("@") or re.fullmatch(r"-100\d+", target)):
        await update.message.reply_text("Use @channelname or the numeric id starting with -100.")
        return
    try:
        chat = await context.bot.get_chat(int(target) if target.startswith("-") else target)
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat.id, me.id)
        if chat.type != "channel":
            await update.message.reply_text("That is not a channel. Only channels are allowed.")
            return
        if not (member.status == "creator" or (member.status == "administrator" and getattr(member, "can_post_messages", None) is True)):
            await update.message.reply_text("Bot must be a channel admin with Post messages permission.")
            return
    except TelegramError as e:
        await update.message.reply_text("Can't reach that channel: " + str(e)[:200])
        return
    open(CHANNEL_FILE, "w").write(str(chat.id))
    await update.message.reply_text("✅ Linked to: " + (chat.title or str(chat.id)))


@owner_only
async def unlink(update, context):
    try:
        os.remove(CHANNEL_FILE)
    except FileNotFoundError:
        pass
    await update.message.reply_text("Channel unlinked.")


@owner_only
async def count(update, context):
    try:
        n = int(context.args[0])
        if n < 1:
            raise ValueError
    except Exception:
        await update.message.reply_text("Usage: /count 25")
        return
    context.user_data["count"] = n
    await update.message.reply_text("✅ Next PDF: " + str(n) + " questions.")


@owner_only
async def status(update, context):
    await update.message.reply_text(
        "Channel: " + str(load_channel()) + "\nCount: " + str(context.user_data.get("count", DEFAULT_COUNT)) +
        "\nInstructions: " + str(context.user_data.get("instr", "none")))


@owner_only
async def on_text(update, context):
    if len(update.message.text or "") >= TEXT_MIN:
        return
    context.user_data["instr"] = update.message.text
    await update.message.reply_text("✅ Instructions saved. Now send the PDF.")


@owner_only
async def on_pdf(update, context):
    doc = update.message.document
    if (doc.mime_type or "").startswith("image/") or (doc.file_name or "").lower().endswith(".txt"):
        return
    if not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("Please send a PDF file 🙏")
        return
    target = load_channel()
    if target is None:
        await update.message.reply_text("No channel linked. Use /channel @name first.")
        return
    total = context.user_data.get("count", DEFAULT_COUNT)
    instr = update.message.caption or context.user_data.get("instr") or ""
    await update.message.reply_text("⏳ Generating " + str(total) + " questions...")
    try:
        f = await doc.get_file()
        data = bytes(await f.download_as_bytearray())
        text = (await asyncio.to_thread(extract, data))[:MAX_CHARS]
        if not text.strip():
            await update.message.reply_text("No readable text in this PDF (scanned images?).")
            return
        questions = await asyncio.to_thread(generate, text, instr, total)
        if len(questions) < total:
            await update.message.reply_text("Got " + str(len(questions)) + " valid questions out of " + str(total) + ". Posting them...")
        ch = await context.bot.get_chat(target)
        if ch.type != "channel":
            await update.message.reply_text("Saved target is not a channel. Use /channel again.")
            return
        await publish_or_review(context, questions, target)
    except Exception as e:
        msg = str(e)
        if "429" in msg:
            msg = "Gemini free limit reached. Try again in a few minutes."
        await update.message.reply_text("Error: " + msg[:300])


def gen_with_images(src, instr, total, imgs):
    global IMAGES
    IMAGES = imgs
    try:
        return generate(src, instr, total)
    finally:
        IMAGES = []


async def flush_buf(context, chat_id, ud):
    await asyncio.sleep(6)
    ud["busy"] = True
    try:
        items, cap = ud.pop("buf", []), ud.pop("bufcap", None)
        target = load_channel()
        if target is None:
            await context.bot.send_message(chat_id, "No channel linked. Use /channel @name first.")
            return
        imgs = [(i[1], i[2]) for i in items if i[0] == "img"]
        src = "\n\n".join(i[1] for i in items if i[0] == "txt")[:MAX_CHARS]
        if imgs:
            src = (src + "\n\n" if src else "") + "The material also includes the attached image(s). Read all of them."
        if not src.strip():
            return
        total = ud.get("count", DEFAULT_COUNT)
        instr = cap or ud.get("instr") or ""
        await context.bot.send_message(chat_id, "Generating " + str(total) + " questions from " + str(len(items)) + " item(s)...")
        questions = await asyncio.to_thread(gen_with_images, src, instr, total, imgs)
        if len(questions) < total:
            await context.bot.send_message(chat_id, "Got " + str(len(questions)) + " valid questions out of " + str(total) + ". Posting them...")
        await publish_or_review(context, questions, target)
    except Exception as e:
        msg = str(e)
        if "429" in msg:
            msg = "Gemini free limit reached. Try again in a few minutes."
        await context.bot.send_message(chat_id, "Error: " + msg[:300])
    finally:
        ud["busy"] = False


@owner_only
async def on_media(update, context):
    import base64
    m, ud = update.message, context.user_data
    try:
        if m.photo:
            kind, mime, f, txt = "img", "image/jpeg", await m.photo[-1].get_file(), None
        elif m.document:
            d = m.document
            if d.file_size and d.file_size > 10000000:
                await m.reply_text("File too big (max 10 MB).")
                return
            kind = "img" if (d.mime_type or "").startswith("image/") else "txt"
            mime, f, txt = d.mime_type, await d.get_file(), None
        else:
            if len(m.text or "") < TEXT_MIN:
                return
            kind, mime, f, txt = "txt", None, None, m.text
        if f is not None:
            data = bytes(await f.download_as_bytearray())
            if kind == "img":
                txt = base64.b64encode(data).decode()
            else:
                txt = data.decode("utf-8", "ignore")
        buf = ud.setdefault("buf", [])
        if kind == "img" and sum(1 for i in buf if i[0] == "img") >= 10:
            return
        if not buf and not ud.get("busy"):
            await m.reply_text("Got it. Waiting a few seconds in case you send more...")
        buf.append((kind, mime, txt) if kind == "img" else (kind, txt))
        if m.caption:
            ud["bufcap"] = m.caption
        t = ud.get("buftask")
        if t and not ud.get("busy"):
            t.cancel()
        ud["buftask"] = asyncio.create_task(flush_buf(context, m.chat_id, ud))
    except Exception as e:
        await m.reply_text("Error: " + str(e)[:200])


@owner_only
async def tfmode(update, context):
    a = (context.args[0].lower() if context.args else "")
    if a in ("on", "off", "mix"):
        open(MODE_FILE, "w").write({"on": "tf", "off": "mcq", "mix": "mix"}[a])
        if a == "mix" and len(context.args) >= 3:
            try:
                x, y = int(context.args[1]), int(context.args[2])
                if x >= 0 and y >= 0 and x + y > 0:
                    open(MIX_FILE, "w").write(str(x) + " " + str(y))
            except Exception:
                pass
    msg = "Mode: " + {"tf": "True/False only", "mix": "MIXED (MCQ + True/False together)"}.get(load_mode(), "normal multiple choice")
    pr = mix_counts()
    if load_mode() == "mix" and pr:
        msg += " (" + str(pr[0]) + " MCQ + " + str(pr[1]) + " True/False)"
    await update.message.reply_text(msg + "\n/tf off = MCQ only, /tf on = True/False only, /tf mix = both together, /tf mix 20 10 = exactly 20 MCQ + 10 True/False (any numbers)")


REVIEW_FILE = os.path.join(HOME, ".botreview")


def load_review():
    try:
        return open(REVIEW_FILE).read().strip() or "on"
    except Exception:
        return "on"


async def send_preview(context, chat_id, questions):
    letters = "ABCDEFGHIJ"
    buf = ""
    for i, q in enumerate(questions, 1):
        opts = [str(o)[:100] for o in q["options"]][:10]
        ans = int(q["answer"])
        lines = [str(i) + ". " + str(q["question"])]
        for k, o in enumerate(opts):
            lines.append(letters[k] + ") " + o + ("  ✅" if k == ans else ""))
        ex = str(q.get("explanation", "")).strip()
        if ex:
            lines.append("Why: " + ex)
        block = "\n".join(lines) + "\n\n"
        if len(buf) + len(block) > 3800:
            await context.bot.send_message(chat_id, buf)
            buf = ""
        buf += block
    if buf:
        await context.bot.send_message(chat_id, buf)


async def publish_or_review(context, questions, target):
    if load_review() == "on":
        context.user_data["pending"] = (questions, target)
        await send_preview(context, OWNER_ID, questions)
        await context.bot.send_message(OWNER_ID,
            "Review: " + str(len(questions)) + " questions above (correct answers marked). "
            "NOTHING posted yet. Tap Publish or Cancel (or reply /yes or /no).",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Publish to channel", callback_data="pub_yes"),
                InlineKeyboardButton("Cancel", callback_data="pub_no")]]))
        return
    n, err = await send_polls(context, target, questions)
    msg = "Posted " + str(n) + " of " + str(len(questions)) + " questions to the channel."
    if n < len(questions):
        msg += " " + err[:150]
    await context.bot.send_message(OWNER_ID, msg)


@owner_only
async def yes_cmd(update, context):
    pend = context.user_data.pop("pending", None)
    if not pend:
        await update.message.reply_text("Nothing is waiting to publish.")
        return
    questions, target = pend
    if target is None:
        await update.message.reply_text("No channel linked. Use /channel @name first.")
        return
    n, err = await send_polls(context, target, questions)
    msg = "Posted " + str(n) + " of " + str(len(questions)) + " questions to the channel."
    if n < len(questions):
        msg += " " + err[:150]
    await update.message.reply_text(msg)


@owner_only
async def no_cmd(update, context):
    if context.user_data.pop("pending", None):
        await update.message.reply_text("Cancelled. Nothing was posted.")
    else:
        await update.message.reply_text("Nothing is waiting.")


@owner_only
async def review_cmd(update, context):
    a = (context.args[0].lower() if context.args else "")
    if a in ("on", "off"):
        open(REVIEW_FILE, "w").write(a)
    await update.message.reply_text("Review before posting: " + load_review().upper() +
        "\n/review on = you approve first (default), /review off = post straight to the channel")


def menu_text(ud):
    m = load_mode()
    mode = {"tf": "True/False only", "mix": "Mixed (MCQ + True/False)"}.get(m, "MCQ only")
    if m == "mix" and "mix_counts" in globals():
        pr = mix_counts()
        if pr:
            mode += " (" + str(pr[0]) + " MCQ + " + str(pr[1]) + " True/False)"
    rev = load_review().upper() if "load_review" in globals() else "OFF"
    return ("Bot menu:\nMode: " + mode +
            "\nCount: " + str(ud.get("count", DEFAULT_COUNT)) +
            "\nReview before posting: " + rev +
            "\n\nTap a button to change. Tap Mix to pick exact counts step by step.")


def mix_ask_kb(stage):
    nums = [5, 10, 15, 20, 25, 30, 35, 40, 45, 50]
    rows = []
    for i in (0, 5):
        rows.append([InlineKeyboardButton(str(n), callback_data=stage + ":" + str(n)) for n in nums[i:i+5]])
    rows.append([InlineKeyboardButton("<< Back", callback_data="back:menu")])
    return InlineKeyboardMarkup(rows)


def menu_kb():
    rows = [[InlineKeyboardButton("MCQ", callback_data="mode:mcq"),
             InlineKeyboardButton("True/False", callback_data="mode:tf"),
             InlineKeyboardButton("Mix", callback_data="mode:mix")],
            [InlineKeyboardButton("10", callback_data="count:10"),
             InlineKeyboardButton("20", callback_data="count:20"),
             InlineKeyboardButton("30", callback_data="count:30"),
             InlineKeyboardButton("40", callback_data="count:40"),
             InlineKeyboardButton("50", callback_data="count:50")],
            [InlineKeyboardButton("60", callback_data="count:60"),
             InlineKeyboardButton("70", callback_data="count:70"),
             InlineKeyboardButton("80", callback_data="count:80"),
             InlineKeyboardButton("90", callback_data="count:90"),
             InlineKeyboardButton("100", callback_data="count:100")],
            [InlineKeyboardButton("Review ON", callback_data="review:on"),
             InlineKeyboardButton("Review OFF", callback_data="review:off")]]
    return InlineKeyboardMarkup(rows)


@owner_only
async def menu_cmd(update, context):
    await update.message.reply_text(menu_text(context.user_data), reply_markup=menu_kb())


@owner_only
async def on_button(update, context):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    ud = context.user_data
    if data == "pub_yes":
        pend = ud.pop("pending", None)
        if not pend:
            await q.edit_message_text("Nothing is waiting to publish.")
            return
        questions, target = pend
        await q.edit_message_text("Publishing...")
        n, err = await send_polls(context, target, questions)
        msg = "Posted " + str(n) + " of " + str(len(questions)) + " questions to the channel."
        if n < len(questions):
            msg += " " + err[:150]
        await context.bot.send_message(q.message.chat_id, msg)
        return
    if data == "pub_no":
        if ud.pop("pending", None):
            await q.edit_message_text("Cancelled. Nothing was posted.")
        else:
            await q.edit_message_text("Nothing is waiting.")
        return
    if data == "mode:mix":
        await q.edit_message_text("Mix mode: how many MCQ questions?")
        await q.edit_message_reply_markup(reply_markup=mix_ask_kb("mixmcq"))
        return
    if data.startswith("mixmcq:"):
        try:
            ud["mix_mcq"] = int(data.split(":", 1)[1])
        except Exception:
            ud["mix_mcq"] = 10
        await q.edit_message_text("Mix mode: " + str(ud["mix_mcq"]) + " MCQ. And how many True/False?")
        await q.edit_message_reply_markup(reply_markup=mix_ask_kb("mixtf"))
        return
    if data.startswith("mixtf:"):
        try:
            y = int(data.split(":", 1)[1])
            x = int(ud.pop("mix_mcq", 10))
            if x >= 0 and y >= 0 and x + y > 0:
                open(MODE_FILE, "w").write("mix")
                open(MIX_FILE, "w").write(str(x) + " " + str(y))
        except Exception:
            pass
        await q.edit_message_text(menu_text(ud))
        await q.edit_message_reply_markup(reply_markup=menu_kb())
        return
    if data == "back:menu":
        ud.pop("mix_mcq", None)
        await q.edit_message_text(menu_text(ud))
        await q.edit_message_reply_markup(reply_markup=menu_kb())
        return
    if data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        if mode in ("mcq", "tf", "mix"):
            open(MODE_FILE, "w").write(mode)
    elif data.startswith("count:"):
        try:
            n = int(data.split(":", 1)[1])
            if n >= 1:
                ud["count"] = n
        except Exception:
            pass
    elif data.startswith("review:"):
        a = data.split(":", 1)[1]
        if a in ("on", "off"):
            open(REVIEW_FILE, "w").write(a)
    else:
        return
    await q.edit_message_text(menu_text(ud))
    await q.edit_message_reply_markup(reply_markup=menu_kb())


QUICK_KB = [["📋 Menu", "📊 Status"], ["🅰 MCQ", "✅ True/False", "🔀 Mix"], ["📤 Publish", "🚫 Cancel"]]
QUICK = {"📋 Menu": "menu", "📊 Status": "status", "🅰 MCQ": "mcq",
         "✅ True/False": "tf", "🔀 Mix": "mix", "📤 Publish": "yes", "🚫 Cancel": "no"}


def quick_kb():
    return ReplyKeyboardMarkup(QUICK_KB, resize_keyboard=True, is_persistent=True)


@owner_only
async def on_quick(update, context):
    a = QUICK.get((update.message.text or "").strip())
    if a == "menu":
        await menu_cmd(update, context)
    elif a == "status":
        await status(update, context)
    elif a == "mix":
        await update.message.reply_text("Mix mode: how many MCQ questions?",
                                        reply_markup=mix_ask_kb("mixmcq"))
    elif a in ("mcq", "tf"):
        open(MODE_FILE, "w").write(a)
        mode = {"tf": "True/False only"}.get(a, "MCQ only")
        await update.message.reply_text("Mode: " + mode, reply_markup=quick_kb())
    elif a == "yes":
        await yes_cmd(update, context)
    elif a == "no":
        await no_cmd(update, context)


async def _on_ready(app):
    try:
        cmds = [BotCommand("menu", "buttons panel"), BotCommand("yes", "publish waiting batch"),
                BotCommand("no", "cancel waiting batch"), BotCommand("tf", "question mode"),
                BotCommand("count", "questions per run"), BotCommand("status", "current settings"),
                BotCommand("channel", "set channel"), BotCommand("review", "review on/off"),
                BotCommand("reset", "clear instructions"), BotCommand("start", "help")]
        await app.bot.set_my_commands(cmds)
    except Exception:
        pass
    try:
        await app.bot.send_message(OWNER_ID, "Bot is ready ✅ Buttons are below 👇",
                                   reply_markup=quick_kb())
        m = await app.bot.send_message(OWNER_ID, menu_text({}), reply_markup=menu_kb())
        try:
            await app.bot.pin_chat_message(OWNER_ID, m.message_id, disable_notification=True)
        except Exception:
            pass
    except Exception:
        pass


async def _on_error(up, ctx):
    try:
        e = ctx.error
        if isinstance(e, (Forbidden, BadRequest)):
            print("SKIP SEND " + repr(e)[:120], flush=True)
            return
        print("ERR " + repr(e)[:200], flush=True)
    except Exception:
        pass

def main():
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(_on_ready).build()
    app.add_error_handler(_on_error)
    app.add_handler(CommandHandler("myid", myid))
    for name, fn in (("start", start), ("reset", reset), ("channel", channel),
                     ("unlink", unlink), ("count", count), ("status", status), ("stats", stats)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(PollHandler(on_poll))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.ChatType.PRIVATE, on_pdf))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.add_handler(CommandHandler("tf", tfmode))
    app.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE | filters.Document.FileExtension("txt") | (filters.TEXT & ~filters.COMMAND)) & filters.ChatType.PRIVATE, on_media), group=-1)
    app.add_handler(CommandHandler("yes", yes_cmd))
    app.add_handler(CommandHandler("no", no_cmd))
    app.add_handler(CommandHandler("review", review_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & filters.Regex("^(" + "|".join(re.escape(k) for k in QUICK) + ")$"), on_quick), group=-2)
    print("Bot is starting...", flush=True)
    arena(app)
    exam(app)
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


import os,json
from telegram import InlineKeyboardButton as B,InlineKeyboardMarkup as K
from telegram.ext import CallbackQueryHandler as C,CommandHandler as H,ApplicationHandlerStop as S
# ARENA1
J=os.path.expanduser("~/.ar.json");D={"q":[],"p":{}}
def L():
 try:D.update(json.load(open(J)))
 except:pass
def V():
 try:json.dump(D,open(J,"w"),ensure_ascii=False)
 except:pass
def P(u):
 return D["p"].setdefault(str(u.id),{"n":(u.first_name or "طالب")[:20],"c":0,"a":0,"d":[]})
def T(n):
 r=sorted([(v["c"],v["a"],v["n"],k) for k,v in D["p"].items() if k!=str(OWNER_ID)],key=lambda x:(-x[0],-x[1],x[2]))[:n]
 return "\n".join("%d.%s %d/%d"%(i+1,x[2],x[0],x[1]) for i,x in enumerate(r)) or ""
def Q(i):
 q=D["q"][i];o=q["options"]
 return ("%d) %s\n"%(i+1,q["question"])+"\n".join("%d.%s"%(j+1,o[j]) for j in range(len(o))))[:3900]
def KB(i):
 o=D["q"][i]["options"]
 return K([[B(str(j+1),callback_data="ar:a:%d:%d"%(i,j)) for j in range(x,min(x+2,len(o)))] for x in range(0,len(o),2)])
def NX(p):
 return next((k for k in range(len(D["q"])) if k not in p["d"]),-1)
def SM(p):
 return "🎉 خلصت %d/%d\n%s"%(p["c"],p["a"],T(5))
async def SQ(c,m,p):
 i=NX(p)
 return await c.bot.send_message(m.chat_id,Q(i),reply_markup=KB(i)) if i>=0 else await m.reply_text(SM(p))
async def h(up,c):
 try:
  m=up.effective_message;u=up.effective_user
  if up.effective_chat.type!="private":return
  if u.id==OWNER_ID:return await m.reply_text("🎯 %d سؤال — %d لاعب\n%s"%(len(D["q"]),len(D["p"]),T(10)))
  p=P(u);V()
  return await m.reply_text("🎯 %d سؤال — صح %d/%d\n%s"%(len(D["q"]),p["c"],p["a"],T(5)),reply_markup=K([[B("▶️ ابدأ",callback_data="ar:p")]])) if D["q"] else await m.reply_text("مفيش")
 except Exception:pass
 finally:raise S()
async def cb(up,c):
 q=up.callback_query;u=up.effective_user;d=q.data;m=q.message
 await q.answer()
 try:
  if d=="ar:p":return await SQ(c,m,P(u))
  _,_,i,j=d.split(":");i=int(i);p=P(u)
  if i in p["d"]:return
  ok=int(j)==int(D["q"][i]["answer"]);p["a"]+=1;p["c"]+=ok;p["d"].append(i);V()
  t=("✅ صح" if ok else "❌ غلط")+"\n💡 "+str(D["q"][i].get("explanation",""))+"\nنقطك %d/%d"%(p["c"],p["a"])
  try:await q.edit_message_text(t)
  except Exception:await m.reply_text(t)
  return await SQ(c,m,p)
 except Exception:pass
 finally:raise S()
def arena(app):
 try:
  L();app.add_handler(H("arena",h),group=-1);app.add_handler(C(cb,pattern="^ar:"),group=-1);print("ARENA",flush=True)
 except:print("ARENA off")
try:
 import inspect as I
 if len(I.signature(send_polls).parameters)==3:
  _SP=send_polls
  async def send_polls(context,chat_id,questions):
   try:
    D["q"]=[x for x in questions if x.get("options")]
    for v in D["p"].values():v["d"]=[]
    V()
   except Exception:pass
   return await _SP(context,chat_id,questions)
except Exception:pass

# EXAM1
XU="https://cdn.jsdelivr.net/gh/rnmostafa156-a11y/quiz-bot@main/exam.json"
XVER="https://cdn.jsdelivr.net/gh/rnmostafa156-a11y/quiz-bot@main/version.txt"
XBOT="https://cdn.jsdelivr.net/gh/rnmostafa156-a11y/quiz-bot@main/quiz_bot.py"
XVERSION="5"
import os,sys,json,asyncio,time,datetime,csv,httpx,py_compile,shutil,subprocess,urllib.parse as UP
if os.environ.get("QB_SELFTEST")=="1":sys.exit(0)
from telegram import InlineKeyboardButton as B,InlineKeyboardMarkup as K
from telegram.ext import CallbackQueryHandler as C,CommandHandler as H,MessageHandler as M,ApplicationHandlerStop as S,filters as F,PollAnswerHandler as PH
XJ=os.path.expanduser("~/.ex.json")
XD={"q":[],"p":{},"d":[],"sec":60,"title":"","rv":None,"rt":0}
XR={}
XP={}
XF=[0]
def XV():
 try:json.dump(XD,open(XJ,"w"),ensure_ascii=False)
 except:pass
def XT(s):
 s=max(0,int(s))
 return "%d:%02d"%(s//60,s%60)
def XS():
 return sorted(XD["p"].items(),key=lambda x:(-x[1]["c"],x[1].get("s",0),x[1]["n"]))
def XOK(q):
 try:
  o=[str(x)[:100] for x in q["options"]]
  a=int(q["answer"])
  t=str(q["question"]).strip()[:280]
  if not t or not 2<=len(o)<=10 or not 0<=a<len(o):return None
  return {"question":t,"options":o,"answer":a,"explanation":str(q.get("explanation") or "")[:200]}
 except:return None
async def XL():
 try:
  if XD["q"] and time.time()-float(XD["rt"] or 0)<300:return
  d=(await asyncio.to_thread(lambda:httpx.get(XU,timeout=8).json()))
  qs=[x for x in (XOK(y) for y in (d.get("questions") or [])) if x]
  XD["rt"]=time.time()
  if d.get("title"):XD["title"]=str(d["title"])[:60]
  if d.get("seconds"):
   try:XD["sec"]=max(5,min(600,int(d["seconds"])))
   except:pass
  v=d.get("version") or len(qs)
  if qs and (v!=XD["rv"] or not XD["q"]):
   XD["q"]=qs;XD["rv"]=v;XD["p"]={}
  XV()
 except:pass
def XBOARD(n):
 r=XS()[:n]
 return "\n".join("%d. %s — %d/%d (%s)"%(i+1,v["n"],v["c"],v["a"],XT(v.get("s",0))) for i,(k,v) in enumerate(r)) or "مفيش نتايج"
async def XCARD(m,c):
 await m.reply_text("🧠 استعد جيدًا لاختبار «%s»\n\n📝 %d أسئلة\n⏱ %d ثانية لكل سؤال\n👀 ستكون الإجابات ظاهرة لمالك الاختبار\n\n🎯 اضغط على الزر عندما تكون مستعدًا.\nلإيقاف الاختبار أرسل /stop"%(XD["title"] or "الامتحان",len(XD["q"]),XD["sec"]),reply_markup=K([[B("أنا مستعد!",callback_data="ex:go")]]))
async def XQN(uid,c,cid):
 r=XR.get(uid)
 if not r:return
 i=r["i"]
 if i not in range(len(XD["q"])):return await XFIN(uid,c,cid)
 q=XD["q"][i]
 r["t0"]=time.time()
 try:
  m=await c.bot.send_poll(chat_id=cid,question="[%d/%d] %s"%(i+1,len(XD["q"]),q["question"]),options=q["options"],type="quiz",correct_option_id=q["answer"],explanation=q.get("explanation") or None,is_anonymous=False,open_period=XD["sec"])
  XP[m.poll.id]=(uid,i)
 except:
  r["i"]=i+1
  return await XQN(uid,c,cid)
 asyncio.create_task(XQTM(uid,c,cid,i))
async def XQTM(uid,c,cid,i):
 await asyncio.sleep(XD["sec"]+1)
 r=XR.get(uid)
 if r and r["i"]==i:
  r["tt"]+=XD["sec"];r["i"]=i+1
  await XQN(uid,c,cid)
async def XFIN(uid,c,cid):
 r=XR.pop(uid,None)
 if not r:return
 k=str(uid)
 if k not in XD["p"]:
  XD["p"][k]={"n":r["n"],"c":r["sc"],"a":len(XD["q"]),"w":r["an"]-r["sc"],"mi":len(XD["q"])-r["an"],"s":int(r["tt"]),"t":time.time()};XV()
 ks=[x[0] for x in XS()]
 rk=ks.index(k)+1 if k in ks else 0
 w=r["an"]-r["sc"];mi=len(XD["q"])-r["an"]
 t="%.1f"%r["tt"] if r["tt"]<60 else XT(r["tt"])
 try:me=(await c.bot.get_me()).username
 except:me=""
 L="https://t.me/%s?start=exam"%me
 try:await c.bot.send_message(cid,"🏁 انتهى اختبار «%s»!\n\nقمت بالإجابة على %d سؤال:\n\n✅ الصحيحة — %d\n❌ الخاطئة — %d\n⏳ الفائتة — %d\n⏱ %s ث\n\nالمركز الـ %d من أصل %d.\n\nيمكنك إعادة خوض هذا الاختبار لكن لن تتمكن من تغيير مركزك على لائحة المتصدرين."%(XD["title"] or "الامتحان",r["an"],r["sc"],w,mi,t,rk,len(ks)),reply_markup=K([[B("حاول مجددًا",callback_data="ex:go")],[B("مشاركة الاختبار",url="https://t.me/share/url?url="+UP.quote(L,safe="")+"&text="+UP.quote(XD["title"] or "الامتحان",safe=""))]]))
 except Exception:pass
async def XPA(up,c):
 a=up.poll_answer
 try:
  k=XP.pop(a.poll_id,None) if a else None
  if k:
   uid,i=k;r=XR.get(uid)
   if r and r["i"]==i:
    r["tt"]+=time.time()-r["t0"]
    r["an"]+=1
    if a.option_ids and int(a.option_ids[0])==XD["q"][i]["answer"]:r["sc"]+=1
    r["i"]=i+1
    await XQN(uid,c,up.effective_user.id)
 except:pass
 finally:raise S()
async def XST(up,c):
 a=c.args or []
 if a and a[0]=="exam":
  if XD["q"]:asyncio.create_task(XL())
  else:await XL()
  if XD["q"]:
   try:await XCARD(up.effective_message,c)
   except:pass
   raise S()
async def XSTOP(up,c):
 try:
  if XR.pop(up.effective_user.id,None) is None:return await up.effective_message.reply_text("مفيش اختبار شغال")
  await up.effective_message.reply_text("اتلغى الاختبار، مفيش حاجة اتسجلت")
 except:pass
 finally:raise S()
async def XEX(up,c):
 try:
  m=up.effective_message
  if up.effective_user.id!=OWNER_ID:return await m.reply_text("افتح لينك الامتحان")
  a=c.args or []
  if a and a[0]=="new":
   XF[0]=1;return await m.reply_text("ابعت الـPDF أو الصق الأسئلة كنص")
  await XL()
  me=await c.bot.get_me()
  await m.reply_text("%d سؤال · %d ثانية\nhttps://t.me/%s?start=exam\n\n%s"%(len(XD["q"]),XD["sec"],me.username,XBOARD(20)))
 except:pass
 finally:raise S()
async def XGO(m,c,t):
 try:
  qs=[x for x in (XOK(y) for y in (await asyncio.to_thread(generate,t[:60000],getattr(m,"caption","") or "",10))) if x]
  XD["d"]=qs
  await m.reply_text(("راجع:\n"+"\n".join("%d) %s ✅ %s"%(i+1,x["question"],x["options"][x["answer"]]) for i,x in enumerate(XD["d"])))[:3900] if XD["d"] else "مفيش أسئلة",reply_markup=K([[B("✅ احفظ",callback_data="ex:s"),B("❌ إلغاء",callback_data="ex:x")]]))
 except:await m.reply_text("فشل")
async def XDOC(up,c):
 m=up.effective_message;u=up.effective_user
 if u.id!=OWNER_ID or not XF[0] or not m.document:return
 XF[0]=0
 try:
  f=await m.document.get_file()
  await XGO(m,c,await asyncio.to_thread(extract,bytes(await f.download_as_bytearray())))
 except:await m.reply_text("فشل")
 finally:raise S()
async def XTXT(up,c):
 m=up.effective_message;u=up.effective_user
 if u.id!=OWNER_ID or not XF[0] or not m.text or m.text.startswith("/"):return
 XF[0]=0
 try:await XGO(m,c,m.text)
 except:await m.reply_text("فشل")
 finally:raise S()
async def XCB(up,c):
 q=up.callback_query;u=up.effective_user;d=q.data
 await q.answer()
 try:
  if d=="ex:s" or d=="ex:x":
   if u.id!=OWNER_ID:return
   if d=="ex:s" and XD["d"]:
    XD["q"]=XD["d"];XD["d"]=[];XD["p"]={};XV()
    return await q.message.reply_text("اتحفظ %d سؤال"%len(XD["q"]))
   XD["d"]=[]
   return await q.message.reply_text("اتلغى")
  if d=="ex:go":
   if not XD["q"]:return await q.message.reply_text("مفيش أسئلة")
   XR[u.id]={"i":0,"sc":0,"an":0,"n":u.first_name or "x","t0":0,"tt":0}
   return await XQN(u.id,c,q.message.chat_id)
 except:pass
 finally:raise S()
def XSAFE(t):
 s="".join(ch for ch in str(t) if ch.isalnum() or ch in " -_").strip().replace(" ","_")[:40]
 return s or "exam"
def XDT(t):
 try:return datetime.datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d %H:%M")
 except:return ""
async def XRES(up,c):
 try:
  m=up.effective_message
  if up.effective_user.id!=OWNER_ID:return await m.reply_text("افتح لينك الامتحان")
  ks=[k for k,_ in XS()]
  p=os.path.expanduser("~/.ex_results.csv")
  with open(p,"w",encoding="utf-8-sig",newline="") as f:
   w=csv.writer(f)
   w.writerow(["الاسم","المعرف","الصحيحة","الخاطئة","الفائتة","الوقت","المركز","التاريخ"])
   for i,k in enumerate(ks):
    v=XD["p"][k];a=int(v.get("a",0) or 0);co=int(v.get("c",0) or 0)
    wr=v.get("w");mi=v.get("mi")
    if wr is None or mi is None:wr=max(0,a-co);mi=0
    w.writerow([v.get("n",""),k,co,int(wr),int(mi),XT(v.get("s",0)),i+1,XDT(v.get("t"))])
  fn="results-%s-%s.csv"%(XSAFE(XD["title"] or "exam"),datetime.date.today().isoformat())
  with open(p,"rb") as f:
   await c.bot.send_document(chat_id=m.chat_id,document=f,filename=fn,caption="%d طالب · %s"%(len(ks),XD["title"] or "الامتحان"))
 except Exception as e:
  try:await up.effective_message.reply_text("فشل: "+str(e)[:150])
  except:pass
 finally:raise S()
def XUP():
 if os.environ.get("QB_UPDATED"):print("UPDATE SKIP (tried)",flush=True);return
 try:
  r0=httpx.get(XVER,timeout=6);v=r0.text.strip() if r0.status_code==200 else ""
 except:print("UPDATE SKIP (no net)",flush=True);return
 if not v:print("UPDATE SKIP (no version)",flush=True);return
 try:
  if int(v)<=int(XVERSION):print("UPDATE SKIP (latest "+v+")",flush=True);return
 except:
  if v==XVERSION:print("UPDATE SKIP (latest "+v+")",flush=True);return
 try:
  r1=httpx.get(XBOT,timeout=20);src=r1.text if r1.status_code==200 else ""
 except:print("UPDATE SKIP (download)",flush=True);return
 if "EXAM1" not in src or len(src)<5000 or ('XVERSION="%s"'%v) not in src:print("UPDATE SKIP (bad file)",flush=True);return
 tmp=__file__+".new"
 try:open(tmp,"w",encoding="utf-8").write(src)
 except:print("UPDATE SKIP (write)",flush=True);return
 try:py_compile.compile(tmp,doraise=True)
 except:print("UPDATE SKIP (compile)",flush=True);os.remove(tmp);return
 try:
  e=dict(os.environ);e["QB_SELFTEST"]="1";e["QB_UPDATED"]="1"
  rc=subprocess.run([sys.executable,tmp],env=e,timeout=30,capture_output=True).returncode
 except:rc=1
 if rc!=0:print("UPDATE SKIP (test)",flush=True);os.remove(tmp);return
 try:
  shutil.copy2(__file__,__file__+".bak")
  os.replace(tmp,__file__)
 except:print("UPDATE SKIP (swap)",flush=True);return
 print("UPDATE OK "+XVERSION+" -> "+v,flush=True)
 os.environ["QB_UPDATED"]="1"
 try:os.execv(sys.executable,[sys.executable,os.path.abspath(__file__)]+sys.argv[1:])
 except:print("UPDATE OK - restart with bot",flush=True)
def exam(app):
 try:
  try:XD.update(json.load(open(XJ)))
  except:pass
  for x in (H("start",XST),H("exam",XEX),H("stop",XSTOP),H("results",XRES),C(XCB,pattern="^ex:"),PH(XPA)):app.add_handler(x,group=-1)
  for x in (M(F.Document.ALL,XDOC),M(F.TEXT,XTXT)):app.add_handler(x,group=-3)
  print("EXAM",flush=True)
  XUP()
 except:print("EXAM off")
if __name__ == "__main__":
    main()
