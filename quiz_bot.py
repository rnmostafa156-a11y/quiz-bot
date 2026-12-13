import os, io, json, re, asyncio
import httpx
from pypdf import PdfReader
from telegram import Update
from telegram.error import RetryAfter, TelegramError
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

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
HELP = ("Owner commands:\n"
        "/channel @name  (or -100... id): set the target channel\n"
        "/count 25: number of questions (any number; limited only by the PDF and Gemini quota)\n"
        "/status: show settings\n"
        "/reset: clear saved instructions\n"
        "Then send a PDF. Quizzes are posted anonymously to the channel.\n"
        "Extra instructions (topic, difficulty) can be sent as text before the PDF or as its caption.")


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


def build_prompt(text, instr, n, previous):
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
        json={"contents": [{"parts": [{"text": prompt}]}],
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
                    await context.bot.send_poll(
                        chat_id=chat_id, question=str(q["question"])[:300], options=opts,
                        type="quiz", correct_option_id=ans,
                        explanation=(str(q.get("explanation", ""))[:200] or None),
                        is_anonymous=True)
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
    await update.message.reply_text(HELP)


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
        if member.status not in ("administrator", "creator") or getattr(member, "can_post_messages", True) is False:
            await update.message.reply_text("Bot is not an admin with permission to post in that channel.")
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
    context.user_data["instr"] = update.message.text
    await update.message.reply_text("✅ Instructions saved. Now send the PDF.")


@owner_only
async def on_pdf(update, context):
    doc = update.message.document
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
        n, err = await send_polls(context, target, questions)
        msg = "✅ Posted " + str(n) + " quiz questions to the channel."
        if n < len(questions):
            msg = "⚠️ Posted " + str(n) + " of " + str(len(questions)) + ". " + err[:150]
        await update.message.reply_text(msg)
    except Exception as e:
        msg = str(e)
        if "429" in msg:
            msg = "Gemini free limit reached. Try again in a few minutes."
        await update.message.reply_text("Error: " + msg[:300])


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("myid", myid))
    for name, fn in (("start", start), ("reset", reset), ("channel", channel),
                     ("unlink", unlink), ("count", count), ("status", status)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.ChatType.PRIVATE, on_pdf))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    print("Bot is starting...", flush=True)
    arena(app)
    exam(app)
    app.run_polling(drop_pending_updates=True)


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
XVERSION="2"
import os,sys,json,asyncio,time,httpx,py_compile,shutil,subprocess
if os.environ.get("QB_SELFTEST")=="1":sys.exit(0)
from telegram import InlineKeyboardButton as B,InlineKeyboardMarkup as K
from telegram.ext import CallbackQueryHandler as C,CommandHandler as H,MessageHandler as M,ApplicationHandlerStop as S,filters as F
XJ=os.path.expanduser("~/.ex.json")
XD={"q":[],"p":{},"d":[],"tl":60,"rv":None,"rt":0}
XR={}
XF=[0]
def XV():
 try:json.dump(XD,open(XJ,"w"),ensure_ascii=False)
 except:pass
def XS():
 return sorted(XD["p"].items(),key=lambda x:(-x[1]["c"],-x[1]["a"],x[1]["n"]))
def XH(i,d):
 left=max(0,int(d-time.time()))
 return "سؤال %d من %d · باقي %d:%02d\n━━━━━━━━━━\n%s"%(i+1,len(XD["q"]),left//60,left%60,str(XD["q"][i]["question"])[:300])
def XB(i):
 o=XD["q"][i]["options"]
 return K([[B(str(o[j])[:90],callback_data="ex:a:%d:%d"%(i,j)) for j in range(x,min(x+2,len(o)))] for x in range(0,len(o),2)])
async def XL():
 try:
  if XD["q"] and time.time()-float(XD["rt"] or 0)<300:return
  d=(await asyncio.to_thread(lambda:httpx.get(XU,timeout=8).json()))
  qs=[]
  for x in (d.get("questions") or []):
   try:
    o=[str(y) for y in x["options"]]
    if len(o)>1 and 0<=int(x["answer"])<len(o):
     qs.append({"question":str(x["question"]),"options":o,"answer":int(x["answer"]),"explanation":str(x.get("explanation") or "")})
   except:pass
  v=d.get("version") or len(qs)
  XD["rt"]=time.time()
  if qs and (v!=XD["rv"] or not XD["q"]):
   XD["q"]=qs;XD["rv"]=v;XD["p"]={}
  XV()
 except:pass
async def XN(uid,c,cid):
 r=XR.get(uid)
 if not r:return
 i=r["i"]
 if i not in range(len(XD["q"])):return await XFN(uid,c,cid)
 r["d"]=time.time()+XD["tl"]
 await c.bot.send_message(cid,XH(i,r["d"]),reply_markup=XB(i))
 asyncio.create_task(XT(uid,c,cid,i))
async def XT(uid,c,cid,i):
 r=XR.get(uid)
 if not r:return
 await asyncio.sleep(max(0,r["d"]-time.time()))
 r=XR.get(uid)
 if r and r["i"]==i:
  r["i"]=i+1
  await XN(uid,c,cid)
async def XFN(uid,c,cid):
 r=XR.pop(uid,None)
 if not r:return
 p=XD["p"].setdefault(str(uid),{"n":r["n"],"c":0,"a":0})
 p["c"]+=r["sc"];p["a"]+=len(XD["q"]);XV()
 ks=[x[0] for x in XS()];k=str(uid)
 await c.bot.send_message(cid,"نتيجتك: %d من %d\nترتيبك: #%d من %d"%(r["sc"],len(XD["q"]),ks.index(k)+1 if k in ks else 0,len(ks)))
async def XST(up,c):
 a=c.args or []
 if a and a[0]=="exam":
  if XD["q"]:
   asyncio.create_task(XL())
  else:
   await XL()
  if XD["q"]:
   u=up.effective_user
   XR[u.id]={"i":0,"sc":0,"n":u.first_name or "x"}
   try:await XN(u.id,c,up.effective_chat.id)
   except:pass
   raise S()
async def XEX(up,c):
 try:
  m=up.effective_message
  if up.effective_user.id!=OWNER_ID:return await m.reply_text("افتح لينك الامتحان")
  a=c.args or []
  if a and a[0]=="new":
   XF[0]=1;return await m.reply_text("ابعت الـPDF أو الصق الأسئلة كنص")
  await XL()
  me=await c.bot.get_me()
  await m.reply_text("%d سؤال\nhttps://t.me/%s?start=exam\n%s"%(len(XD["q"]),me.username,"\n".join("%s %d/%d"%(v["n"],v["c"],v["a"]) for k,v in XS()[:20])))
 except:pass
 finally:raise S()
async def XGO(m,c,t):
 try:
  qs=await asyncio.to_thread(generate,t[:60000],getattr(m,"caption","") or "",10)
  XD["d"]=[x for x in qs if x.get("options")]
  await m.reply_text(("راجع:\n"+"\n".join("%d) %s ✅ %s"%(i+1,x["question"],x["options"][int(x["answer"])]) for i,x in enumerate(XD["d"])))[:3900] if XD["d"] else "مفيش أسئلة",reply_markup=K([[B("✅ احفظ",callback_data="ex:s"),B("❌ إلغاء",callback_data="ex:x")]]))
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
  r=XR.get(u.id)
  if not r:return
  _,_,i,j=d.split(":");i=int(i);j=int(j)
  if r["i"]!=i:return
  qq=XD["q"][i]
  ok=j==int(qq["answer"])
  r["sc"]+=ok
  t=("✅ صح · " if ok else "❌ غلط · الصح: ")+str(qq["options"][int(qq["answer"])])[:90]
  e=str(qq.get("explanation") or "").strip()
  if e:t+="\nالشرح: "+e[:300]
  try:await q.edit_message_text(t)
  except:await q.message.reply_text(t)
  r["i"]=i+1
  await XN(u.id,c,q.message.chat_id)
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
 if "EXAM1" not in src or len(src)<5000:print("UPDATE SKIP (bad file)",flush=True);return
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
  for x in (H("start",XST),H("exam",XEX),C(XCB,pattern="^ex:"),M(F.Document.ALL,XDOC),M(F.TEXT,XTXT)):app.add_handler(x,group=-1)
  print("EXAM",flush=True)
  XUP()
 except:print("EXAM off")
if __name__ == "__main__":
    main()
