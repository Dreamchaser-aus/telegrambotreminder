# -*- coding: utf-8 -*-
"""TraxSend 多 bot 群发后台：网页、接口、登录权限、定时任务。"""
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import uuid
import zlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional, Set

import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, desc, func, select
from starlette.middleware.sessions import SessionMiddleware
from telegram import Bot as TelegramBot, InputFile
from telegram.error import InvalidToken, RetryAfter, TelegramError, TimedOut

import config
import security
from db import SessionLocal, init_db
from migrate import migrate
from models import Account, AccountBot, Bot, Chat, EmojiPack, Member, Message, MessageButtons, MessageSticker, Meta, Reply, Schedule, ScheduleVia, Send, SendPost, SendResult, StickerPack, Subscriber, now, utc
from poster import PosterError, poster
from runner import BotRunner, plain_text

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)      # INFO 级会把 token 写进日志
logger = logging.getLogger("main")

TZ = pytz.timezone(config.TIMEZONE)
DELAY = int(os.getenv("FORWARD_DELAY", "60"))             # 频道发帖后等多少秒才转发
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_IMAGE = 10 * 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))

# 品牌颜色：白字都看得清，也避开表示错误的红色
COLORS = (("#0B7268", "青绿"), ("#2459C9", "蓝色"), ("#7A3FB5", "紫色"), ("#8C5A00", "金褐"), ("#B0266F", "桃红"),
          ("#3B7A1E", "草绿"), ("#33477A", "藏青"), ("#0E6C8C", "湖蓝"))

runners: Dict[int, BotRunner] = {}
scheduler = AsyncIOScheduler(timezone=TZ, job_defaults={"misfire_grace_time": 300, "coalesce": True})
limit = security.LoginLimit()


def page(name: str) -> str:
    with open(os.path.join(HERE, "templates", name), encoding="utf-8") as f:
        return f.read()


# ================= 定时任务 =================
def fire(bot_id: int, schedule_id: int):
    if bot_id in runners:
        runners[bot_id].fire(schedule_id)


async def fire_job(bot_id: int, schedule_id: int):      # 必须是协程，才会在主循环里执行
    fire(bot_id, schedule_id)


async def sync_avatars():
    for r in list(runners.values()):
        if r.app:
            r.spawn(r.sync_avatar())


def reload_jobs():
    scheduler.remove_all_jobs()
    scheduler.add_job(sync_avatars, "interval", hours=6, id="avatars")
    with SessionLocal() as db:
        for s in db.scalars(select(Schedule)):
            scheduler.add_job(fire_job, "cron", args=[s.bot_id, s.id], id=str(s.id), hour=s.hour, minute=s.minute)


# ================= 启动 / 停止 =================
@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    migrate()
    for name in os.listdir(config.MEDIA_DIR):       # 上次没发完就重启，留下的一次性图片
        if name.startswith("once_"):
            drop_image(name)
    with SessionLocal() as db:
        rows = [(b.id, b.enabled) for b in db.scalars(select(Bot))]
    for bot_id, enabled in rows:
        runners[bot_id] = BotRunner(bot_id, DELAY)
        if enabled:
            runners[bot_id].launch()
    reload_jobs()
    scheduler.start()
    logger.info("✅ 后台已启动，共 %s 个 bot", len(runners))
    yield
    scheduler.shutdown(wait=False)
    await asyncio.gather(*(r.stop() for r in runners.values()), return_exceptions=True)
    await poster.close()


app = FastAPI(title="TraxSend", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=security.SECRET_KEY, session_cookie="admin_session", same_site="lax")
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
app.mount("/media", StaticFiles(directory=config.MEDIA_DIR), name="media")


# ================= 登录与权限 =================
@dataclass
class Me:
    name: str
    owner: bool
    account_id: Optional[int] = None
    bots: Optional[Set[int]] = None         # None = 全部

    def can(self, bot_id: int) -> bool:
        return self.bots is None or bot_id in self.bots


def owner_mark() -> str:
    """改了 ADMIN_PASS 后，主管理员的旧登录随即失效。"""

    return hashlib.sha256(f"{security.SECRET_KEY}:{config.ADMIN_USER}:{config.ADMIN_PASS}".encode()).hexdigest()[:24]


def current(request: Request) -> Optional[Me]:
    s = request.session
    if s.get("owner") and secrets.compare_digest(str(s["owner"]), owner_mark()):
        return Me(config.ADMIN_USER, True)
    if s.get("uid"):
        with SessionLocal() as db:
            a = db.get(Account, s["uid"])
            if a and a.enabled and a.version == s.get("v"):
                bots = set(db.scalars(select(AccountBot.bot_id).where(AccountBot.account_id == a.id)))
                return Me(a.username, False, a.id, bots)
    return None


def need_login(request: Request, x_admin_key: Optional[str] = Header(None)) -> Me:
    me = current(request)
    if me:
        return me
    if config.ADMIN_KEY and x_admin_key and secrets.compare_digest(x_admin_key.encode(), config.ADMIN_KEY.encode()):
        return Me("API", True)
    raise HTTPException(401, "请先登录")


def need_owner(me: Me = Depends(need_login)) -> Me:
    if not me.owner:
        raise HTTPException(403, "只有主管理员可以操作")
    return me


def need_bot(bot_id: int, me: Me = Depends(need_login)) -> BotRunner:
    if bot_id not in runners or not me.can(bot_id):
        raise HTTPException(404, "找不到这个 bot，或你没有权限")
    return runners[bot_id]


def source_ip(request: Request) -> str:
    # 代理会把真实来源加在最后一段；前面的内容可以伪造
    return request.headers.get("x-forwarded-for", "").split(",")[-1].strip() or (request.client.host if request.client else "")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if not current(request):
        return RedirectResponse("/login", 303)
    return HTMLResponse(page("admin.html").replace("%TZ%", json.dumps(config.TIMEZONE)), headers={"Cache-Control": "no-store"})


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return page("login.html").replace("%ERR%", "")


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    username = username.strip()
    key = (source_ip(request), username.lower())
    if limit.blocked(key):
        return HTMLResponse(page("login.html").replace("%ERR%", "错误次数太多，请 10 分钟后再试。"), 429)
    request.session.clear()
    if config.ADMIN_PASS and secrets.compare_digest(username.encode(), config.ADMIN_USER.encode()):
        if secrets.compare_digest(password.encode(), config.ADMIN_PASS.encode()):
            limit.ok(key)
            request.session["owner"] = owner_mark()
            return RedirectResponse("/", 303)
    else:
        with SessionLocal() as db:
            a = db.scalar(select(Account).where(Account.username == username.lower()))
        good = security.check_password(password, a.pw_hash if a else security.DUMMY_HASH)
        if a and good and a.enabled:
            limit.ok(key)
            request.session.update(uid=a.id, v=a.version)
            return RedirectResponse("/", 303)
    limit.fail(key)
    return HTMLResponse(page("login.html").replace("%ERR%", "用户名或密码不正确。"), 401)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)


@app.get("/health")
def health():
    return {"ok": True, "time": now().isoformat()}


# ================= 我、总览 =================
def iso(dt: Optional[datetime]) -> Optional[str]:
    return utc(dt).isoformat() if dt else None


@app.get("/api/me")
def api_me(me: Me = Depends(need_login)):
    with SessionLocal() as db:
        rows = [b for b in db.scalars(select(Bot).order_by(Bot.id)) if me.can(b.id)]
        count = dict(db.execute(select(Subscriber.bot_id, func.count()).group_by(Subscriber.bot_id)).all())
        plans, looks = {}, {m.key: m.value for m in db.scalars(select(Meta).where(Meta.key.like("color:%") | Meta.key.like("avatar:%")))}
        for s in db.scalars(select(Schedule)):
            plans.setdefault(s.bot_id, []).append({"hour": s.hour, "minute": s.minute})
        out = []
        for b in rows:
            last = db.scalar(select(Send).where(Send.bot_id == b.id, Send.total > 0).order_by(desc(Send.id)).limit(1))
            out.append({"id": b.id, "name": b.name, "username": b.username, "enabled": b.enabled, **runners[b.id].status(),
                        "users": count.get(b.id, 0), "plan": plans.get(b.id, []), "color": looks.get(f"color:{b.id}", COLORS[(b.id - 1) % len(COLORS)][0]),
                        "avatar": looks.get(f"avatar:{b.id}", ""),
                        "last": last and {"at": iso(last.created_at), "sent": last.sent, "total": last.total, "blocked": last.blocked, "failed": last.failed}})
    return {"name": me.name, "owner": me.owner, "bots": out, "colors": COLORS, "can_add": not security.SECRET_IS_TEMP}


def check_new_password(pw) -> str:
    if not isinstance(pw, str) or len(pw) < 10:
        raise HTTPException(400, "密码至少 10 个字符")
    return pw


@app.post("/api/me/password")
def api_my_password(payload: dict, request: Request, me: Me = Depends(need_login)):
    if not me.account_id:
        raise HTTPException(400, "主管理员的密码请在 Railway 的 ADMIN_PASS 修改")
    key = ("password", me.name)
    if limit.blocked(key):
        raise HTTPException(429, "错误次数太多，请 10 分钟后再试")
    with SessionLocal() as db:
        a = db.get(Account, me.account_id)
        if not security.check_password(str(payload.get("old") or ""), a.pw_hash):
            limit.fail(key)
            raise HTTPException(400, "目前的密码不正确")
        a.pw_hash = security.hash_password(check_new_password(payload.get("new")))
        a.version += 1
        db.commit()
        request.session["v"] = a.version
    return {"ok": True}


# ================= bot 管理（主管理员） =================
def clean_name(v) -> str:
    v = str(v or "").strip()[:80]
    if not v:
        raise HTTPException(400, "请填写名称")
    return v


async def verify_token(token) -> tuple:
    token = str(token or "").strip()
    if security.SECRET_IS_TEMP:
        raise HTTPException(400, "请先在 Railway 设置 SECRET_KEY，才能安全保存 token")
    if not re.fullmatch(r"\d{5,20}:[A-Za-z0-9_-]{20,}", token):
        raise HTTPException(400, "token 格式不对，请从 BotFather 完整复制")
    try:
        async with TelegramBot(token) as b:
            return token, b.id, b.username or ""
    except InvalidToken:
        raise HTTPException(400, "token 无效，请从 BotFather 重新复制")
    except TelegramError:
        raise HTTPException(400, "连不上 Telegram，请稍后再试")


@app.post("/api/bots")
async def api_add_bot(payload: dict, _: Me = Depends(need_owner)):
    name = clean_name(payload.get("name"))
    token, tg_id, username = await verify_token(payload.get("token"))
    with SessionLocal() as db:
        same = db.scalar(select(Bot).where(Bot.tg_id == tg_id))
        if same:
            raise HTTPException(400, f"这个 bot 已经在后台里了（{same.name}）")
        row = Bot(tg_id=tg_id, name=name, username=username, token_enc=security.encrypt(token),
                  start_text=f"✅ You're now subscribed to {name} updates. Send /stop anytime to unsubscribe.",
                  stop_text=f"✅ You've unsubscribed from {name}. Send /start anytime to rejoin.",
                  none_text="You're not subscribed yet. Send /start to subscribe.")
        db.add(row)
        db.commit()
        bot_id = row.id
    runners[bot_id] = BotRunner(bot_id, DELAY)
    runners[bot_id].launch()
    return {"ok": True, "id": bot_id}


@app.patch("/api/bots/{bot_id}")
async def api_edit_bot(bot_id: int, payload: dict, _: Me = Depends(need_owner)):
    if bot_id not in runners:
        raise HTTPException(404, "找不到这个 bot")
    fields = {}
    if "name" in payload:
        fields["name"] = clean_name(payload["name"])
    if payload.get("token"):
        token, tg_id, username = await verify_token(payload["token"])
        with SessionLocal() as db:
            if db.get(Bot, bot_id).tg_id != tg_id:      # 换成别的 bot，订阅者会全部收不到
                raise HTTPException(400, "这是另一个 bot 的 token。请用「新增 bot」")
        fields.update(token_enc=security.encrypt(token), username=username)
    if isinstance(payload.get("enabled"), bool):
        fields["enabled"] = payload["enabled"]
    with SessionLocal() as db:
        row = db.get(Bot, bot_id)
        if payload.get("color") in dict(COLORS):
            db.merge(Meta(key=f"color:{bot_id}", value=payload["color"]))
        for k, v in fields.items():
            setattr(row, k, v)
        db.commit()
        enabled = row.enabled
    if "token_enc" in fields or "enabled" in fields:
        await runners[bot_id].stop()
        if enabled:
            runners[bot_id].launch()
    return {"ok": True}


@app.post("/api/bots/{bot_id}/avatar")
async def api_sync_avatar(bot_id: int, _: Me = Depends(need_owner)):
    if bot_id not in runners:
        raise HTTPException(404, "找不到这个 bot")
    need_running(runners[bot_id])
    return {"avatar": await runners[bot_id].sync_avatar()}


@app.delete("/api/bots/{bot_id}")
async def api_delete_bot(bot_id: int, _: Me = Depends(need_owner)):
    with SessionLocal() as db:
        row = db.get(Bot, bot_id)
        if not row:
            raise HTTPException(404, "找不到这个 bot")
        if row.enabled:
            raise HTTPException(400, "请先停用，再删除")
        images = [x for x in db.scalars(select(Message.image).where(Message.bot_id == bot_id)) if x]
        images += [x for x in db.scalars(select(Reply.image).where(Reply.bot_id == bot_id)) if x]
        avatar = db.get(Meta, f"avatar:{bot_id}")
        if avatar:
            images.append(avatar.value)
        db.execute(delete(SendResult).where(SendResult.send_id.in_(select(Send.id).where(Send.bot_id == bot_id))))
        for model in (Send, SendPost, Schedule, ScheduleVia, MessageButtons, MessageSticker, Message, Reply, EmojiPack, StickerPack, Member, Chat, Subscriber, AccountBot):
            db.execute(delete(model).where(model.bot_id == bot_id))
        db.execute(delete(Meta).where(Meta.key.in_([f"color:{bot_id}", f"avatar:{bot_id}"]) | Meta.key.like(f"quiet:{bot_id}:%") | Meta.key.like(f"account:{bot_id}:%")))
        db.delete(row)
        db.commit()
    runner = runners.pop(bot_id, None)
    if runner:
        await runner.stop()
    for x in images:
        drop_image(x)
    reload_jobs()
    return {"ok": True}


# ================= 同事账号（主管理员） =================
def set_bots(db, account_id: int, bots):
    ids = {int(x) for x in bots or [] if str(x).isdigit()} & set(runners)
    db.execute(delete(AccountBot).where(AccountBot.account_id == account_id))
    db.add_all(AccountBot(account_id=account_id, bot_id=x) for x in ids)


@app.get("/api/accounts")
def api_accounts(_: Me = Depends(need_owner)):
    with SessionLocal() as db:
        links = db.execute(select(AccountBot.account_id, AccountBot.bot_id)).all()
        return [{"id": a.id, "username": a.username, "enabled": a.enabled, "bots": [b for x, b in links if x == a.id]}
                for a in db.scalars(select(Account).order_by(Account.username))]


@app.post("/api/accounts")
def api_add_account(payload: dict, _: Me = Depends(need_owner)):
    username = str(payload.get("username") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", username):
        raise HTTPException(400, "用户名用 3 到 32 个英文字母、数字或 . _ -")
    pw = check_new_password(payload.get("password"))
    with SessionLocal() as db:
        if username == config.ADMIN_USER.lower() or db.scalar(select(Account).where(Account.username == username)):
            raise HTTPException(400, "这个用户名已经有人用了")
        a = Account(username=username, pw_hash=security.hash_password(pw))
        db.add(a)
        db.flush()
        set_bots(db, a.id, payload.get("bots"))
        db.commit()
    return {"ok": True}


@app.patch("/api/accounts/{account_id}")
def api_edit_account(account_id: int, payload: dict, _: Me = Depends(need_owner)):
    with SessionLocal() as db:
        a = db.get(Account, account_id)
        if not a:
            raise HTTPException(404, "找不到这个账号")
        if payload.get("password"):
            a.pw_hash = security.hash_password(check_new_password(payload["password"]))
            a.version += 1
        if isinstance(payload.get("enabled"), bool):
            a.enabled = payload["enabled"]
        if isinstance(payload.get("bots"), list):
            set_bots(db, a.id, payload["bots"])
        db.commit()
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
def api_delete_account(account_id: int, _: Me = Depends(need_owner)):
    with SessionLocal() as db:
        db.execute(delete(AccountBot).where(AccountBot.account_id == account_id))
        db.execute(delete(Account).where(Account.id == account_id))
        db.commit()
    return {"ok": True}


# ================= 发帖账号（主管理员） =================
def no_store(data: dict) -> Response:
    return Response(json.dumps(data, ensure_ascii=False), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/poster")
async def api_poster(refresh: bool = False, _: Me = Depends(need_owner)):
    if refresh and poster.status()["account"]:
        try:
            await poster.refresh()
        except PosterError as e:
            return no_store({**poster.status(), "error": poster.error or str(e)})
    return no_store(poster.status())


async def login_step(run) -> dict:
    try:
        await run
    except PosterError as e:
        raise HTTPException(400, str(e))
    return poster.status()


@app.post("/api/poster/api")
async def api_poster_keys(payload: dict, _: Me = Depends(need_owner)):
    api_id, api_hash = str(payload.get("api_id") or "").strip(), str(payload.get("api_hash") or "").strip().lower()
    if not re.fullmatch(r"[1-9]\d{3,9}", api_id):
        raise HTTPException(400, "API_ID 是一串数字，请重新复制")
    if not re.fullmatch(r"[0-9a-f]{32}", api_hash):
        raise HTTPException(400, "API_HASH 是 32 个英文字母和数字，请完整复制")
    return await login_step(poster.set_api(api_id, api_hash))


@app.post("/api/poster/start")
async def api_poster_start(payload: dict, _: Me = Depends(need_owner)):
    phone = re.sub(r"[\s()-]", "", str(payload.get("phone") or ""))
    if not re.fullmatch(r"\+?\d{7,16}", phone):
        raise HTTPException(400, "手机号不正确，请带上国家区号，例如 +60")
    return await login_step(poster.start_login(phone))


@app.post("/api/poster/code")
async def api_poster_code(payload: dict, _: Me = Depends(need_owner)):
    code = re.sub(r"\D", "", str(payload.get("code") or ""))
    if not code:
        raise HTTPException(400, "请填写验证码")
    return await login_step(poster.enter_code(code))


@app.post("/api/poster/password")
async def api_poster_password(payload: dict, _: Me = Depends(need_owner)):
    if not payload.get("password"):
        raise HTTPException(400, "请填写两步验证密码")
    return await login_step(poster.enter_password(str(payload["password"])))


@app.post("/api/poster/cancel")
async def api_poster_cancel(_: Me = Depends(need_owner)):
    await poster.cancel()
    return poster.status()


@app.delete("/api/poster")
async def api_poster_logout(_: Me = Depends(need_owner)):
    await poster.logout()
    return poster.status()


# ================= 以下都属于某一个 bot =================
def drop_image(name: str):
    try:
        os.remove(os.path.join(config.MEDIA_DIR, os.path.basename(name)))
    except OSError:
        pass


def own(db, model, row_id: int, bot_id: int):
    row = db.get(model, row_id)
    if not row or row.bot_id != bot_id:
        raise HTTPException(404, "找不到，可能刚被别人删除了")
    return row


def destination(db, r: BotRunner, payload: dict) -> dict:
    """只接受这个 bot 自己的频道和群组。"""
    mine = {str(x): x for x in db.scalars(select(Chat.chat_id).where(Chat.bot_id == r.id))}
    targets = {mine[k] for k in {str(x) for x in payload.get("targets") or []} if k in mine}
    via = mine.get(str(payload.get("via") or ""))
    if payload.get("via") and (via is None or db.get(Chat, (r.id, via)).kind != "channel"):
        raise HTTPException(400, "找不到这个频道")
    targets = sorted(targets | {via} if via else targets)
    to_users = payload.get("to_users") is True
    if not to_users and not targets:
        raise HTTPException(400, "请至少选一个发送对象")
    mid = payload.get("message_id")
    if mid is not None:
        mid = own(db, Message, int(mid) if str(mid).isdigit() else 0, r.id).id
    return {"to_users": to_users, "targets": targets, "message_id": mid, "via": via}


# ---- 消息 ----
def lines(text) -> str:
    """浏览器提交表单时会把换行变成 \\r\\n，统一改回 \\n。"""
    return str(text or "").replace("\r\n", "\n")


def check_text(text, optional: bool = False) -> str:
    text = lines(text).strip()
    if not text and not optional:
        raise HTTPException(400, "请填写文案")
    return text


async def save_image(file: UploadFile, bot_id: int, prefix: str = "") -> str:
    ext = os.path.splitext(file.filename or "")[1].lower() or ".jpg"
    if ext not in IMAGE_EXTS:
        raise HTTPException(400, "只支持 JPG、PNG、WEBP 图片")
    data = await file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise HTTPException(400, "图片不能超过 10MB")
    name = f"{prefix}b{bot_id}_{uuid.uuid4().hex}{ext}"
    with open(os.path.join(config.MEDIA_DIR, name), "wb") as f:
        f.write(data)
    return name


def check_length(text: str, has_image: bool):
    size = len(plain_text(text).encode("utf-16-le")) // 2      # Telegram 按 UTF-16 计算字数
    if size > (1024 if has_image else 4096):
        raise HTTPException(400, "文字超出 Telegram 上限（带图片 1024 字，不带图片 4096 字）")


def set_buttons(db, m: Message, rows: list):
    if rows:
        db.merge(MessageButtons(message_id=m.id, bot_id=m.bot_id, buttons=json.dumps(rows, ensure_ascii=False)))
    else:
        db.execute(delete(MessageButtons).where(MessageButtons.message_id == m.id))


def pick_sticker(db, r: BotRunner, raw) -> Optional[dict]:
    """浏览器只传 {uid, place}；其他资料从这个 bot 的贴纸包，或消息原本的贴纸里拿。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "null")
        except ValueError:
            raw = {}
    if raw is None:
        return None
    uid = str(raw.get("uid") or "") if isinstance(raw, dict) else ""
    item = find_sticker(db, r.id, uid)
    if not item:
        raise HTTPException(400, "找不到这张贴纸，请重新选择")
    return {**item, "place": "after" if raw.get("place") == "after" else "before"}


def find_sticker(db, bot_id: int, uid: str) -> Optional[dict]:
    for p in db.scalars(select(StickerPack).where(StickerPack.bot_id == bot_id)):
        for x in json.loads(p.items):
            if x["uid"] == uid:
                return x
    return next((x for x in map(json.loads, db.scalars(select(MessageSticker.data).where(MessageSticker.bot_id == bot_id))) if x["uid"] == uid), None)


def set_sticker(db, m: Message, sticker: Optional[dict]):
    if sticker:
        db.merge(MessageSticker(message_id=m.id, bot_id=m.bot_id, data=json.dumps(sticker, ensure_ascii=False)))
    else:
        db.execute(delete(MessageSticker).where(MessageSticker.message_id == m.id))


@app.get("/api/b/{bot_id}/messages")
def api_messages(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        used = dict(db.execute(select(Schedule.message_id, func.count()).where(Schedule.bot_id == r.id).group_by(Schedule.message_id)).all())
        rows = {x.message_id: json.loads(x.buttons) for x in db.scalars(select(MessageButtons).where(MessageButtons.bot_id == r.id))}
        stickers = {x.message_id: json.loads(x.data) for x in db.scalars(select(MessageSticker).where(MessageSticker.bot_id == r.id))}
        face = lambda x: {k: x[k] for k in ("uid", "emoji", "place")} if x else None
        return [{"id": m.id, "sticker": face(stickers.get(m.id)), "text": lines(m.text), "image": m.image, "used": used.get(m.id, 0), "buttons": rows.get(m.id, [])}
                for m in db.scalars(select(Message).where(Message.bot_id == r.id).order_by(Message.id))]


@app.post("/api/b/{bot_id}/messages")
async def api_add_message(text: str = Form(""), buttons: str = Form("[]"), sticker: str = Form(""), file: Optional[UploadFile] = File(None), r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        st = pick_sticker(db, r, sticker)
    text, rows, name = check_text(text, bool(st)), clean_buttons(buttons), None
    check_length(text, bool(file))
    if file:
        name = await save_image(file, r.id)
    with SessionLocal() as db:
        m = Message(bot_id=r.id, text=text, image=name)
        db.add(m)
        db.flush()
        set_buttons(db, m, rows)
        set_sticker(db, m, st)
        db.commit()
    return {"ok": True}


@app.patch("/api/b/{bot_id}/messages/{mid}")
def api_edit_message(mid: int, payload: dict, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        m = own(db, Message, mid, r.id)
        if payload.get("was") is not None and lines(payload["was"]) != lines(m.text):
            raise HTTPException(409, "这条消息刚被别人改过，已刷新，请重新编辑")
        st = pick_sticker(db, r, payload["sticker"]) if "sticker" in payload else db.get(MessageSticker, m.id)
        m.text = check_text(payload.get("text"), bool(st))
        if "sticker" in payload:
            set_sticker(db, m, st)
        check_length(m.text, bool(m.image))
        if isinstance(payload.get("buttons"), list):
            set_buttons(db, m, clean_buttons(json.dumps(payload["buttons"])))
        db.commit()
    return {"ok": True}


@app.delete("/api/b/{bot_id}/messages/{mid}")
def api_delete_message(mid: int, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        m = own(db, Message, mid, r.id)
        used = db.scalar(select(func.count()).select_from(Schedule).where(Schedule.message_id == mid))
        if used:
            raise HTTPException(400, f"有 {used} 个排程指定了这条消息，请先改掉排程")
        image = m.image
        db.execute(delete(MessageButtons).where(MessageButtons.message_id == mid))
        db.execute(delete(MessageSticker).where(MessageSticker.message_id == mid))
        db.delete(m)
        db.commit()
    if image:
        drop_image(image)
    return {"ok": True}


# ---- 自动回复 ----
KINDS = ("start", "stop", "none")


def clean_link(value) -> str:
    """接受完整网址、example.com、t.me/xxx、@用户名。"""
    v = str(value or "").strip()
    if re.fullmatch(r"@[A-Za-z]\w{3,31}", v):
        return "https://t.me/" + v[1:]
    if not re.match(r"[a-z][a-z0-9+.-]*:", v, re.I):
        v = "https://" + v
    if len(v) > 2000 or not re.fullmatch(r"https?://[^\s/?#@]+\.[^\s/?#@.]{2,}([/?#]\S*)?|tg://\S+", v, re.I):
        raise HTTPException(400, "按钮的链接不正确")
    return v


def clean_buttons(raw: str) -> list:
    def one(b):
        out = {"text": str(b["text"]).strip()}
        out.update({"action": "subscribe"} if b.get("action") == "subscribe" else {"url": clean_link(b.get("url"))})
        if re.fullmatch(r"\d{5,25}", str(b.get("icon") or "")):
            out["icon"] = str(b["icon"])
        if b.get("style") in ("primary", "success", "danger"):
            out["style"] = b["style"]
        return out
    try:
        out = [[one(b) for b in row] for row in json.loads(raw) if row]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(400, "按钮格式不正确")
    if any(not 0 < len(b["text"]) <= 64 for row in out for b in row):
        raise HTTPException(400, "每个按钮都要填文字，最多 64 字")
    if sum(map(len, out)) > 10 or any(len(row) > 4 for row in out):
        raise HTTPException(400, "最多 10 个按钮，同一排最多 4 个")
    return out


@app.get("/api/b/{bot_id}/replies")
def api_replies(r: BotRunner = Depends(need_bot)):
    return {k: dict(zip(("text", "image", "buttons"), r.reply_content(k))) for k in KINDS}


@app.post("/api/b/{bot_id}/replies/{kind}")
async def api_save_reply(kind: str, text: str = Form(""), buttons: str = Form("[]"), keep_image: bool = Form(False),
                         file: Optional[UploadFile] = File(None), r: BotRunner = Depends(need_bot)):
    if kind not in KINDS:
        raise HTTPException(404, "找不到")
    text, rows = check_text(text), clean_buttons(buttons)
    old = r.reply_content(kind)[1]
    check_length(text, bool(file or (old and keep_image)))
    image = await save_image(file, r.id) if file else old if keep_image else None
    with SessionLocal() as db:
        db.merge(Reply(bot_id=r.id, kind=kind, text=text, image=image, buttons=json.dumps(rows, ensure_ascii=False)))
        setattr(db.get(Bot, r.id), kind + "_text", text)        # 退回旧版时文字仍然正确
        db.commit()
    if old and old != image:
        drop_image(old)
    return {"text": text, "image": image, "buttons": rows}


# ---- Premium emoji ----
emoji_slots = asyncio.Semaphore(5)


def packs(db, bot_id: int):
    return db.scalars(select(EmojiPack).where(EmojiPack.bot_id == bot_id).order_by(EmojiPack.title)).all()


@app.get("/api/b/{bot_id}/emoji")
def api_emoji(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        return [{"name": p.name, "title": p.title, "items": [i[:2] for i in json.loads(p.items)]} for p in packs(db, r.id)]


@app.post("/api/b/{bot_id}/emoji")
async def api_add_emoji(payload: dict, r: BotRunner = Depends(need_bot)):
    """接受 emoji 包链接（t.me/addemoji/xxx）、包名，或单个 emoji ID。"""
    need_running(r)
    ref = str(payload.get("ref") or "").strip()
    try:
        if re.fullmatch(r"\d{5,25}", ref):
            found = await r.bot.do_api_request("getCustomEmojiStickers", api_kwargs={"custom_emoji_ids": [ref]})
            ref = (found[0].get("set_name") or "") if found else ""
        name = re.sub(r"^(https?://)?(t\.me|telegram\.me)/(addemoji|addstickers)/", "", ref, flags=re.I).split("?")[0].strip("/")
        if not re.fullmatch(r"[A-Za-z]\w{0,63}", name):
            raise HTTPException(400, "请贴上 emoji 包的链接，例如 t.me/addemoji/xxx")
        found = await r.bot.do_api_request("getStickerSet", api_kwargs={"name": name})
    except TelegramError:
        raise HTTPException(400, "找不到这个 emoji 包，请检查链接")
    if found.get("sticker_type") != "custom_emoji":
        raise HTTPException(400, "这是贴纸包，不是 emoji 包")
    items = []
    for x in found["stickers"]:
        still = not x.get("is_animated") and not x.get("is_video")
        thumb = (x.get("thumbnail") or {}).get("file_id") or (x["file_id"] if still else "")
        if x.get("custom_emoji_id"):
            items.append([x["custom_emoji_id"], x.get("emoji") or "🙂", thumb])
    with SessionLocal() as db:
        db.merge(EmojiPack(bot_id=r.id, name=found["name"], title=found["title"][:128], items=json.dumps(items, ensure_ascii=False)))
        db.commit()
    return {"ok": True, "title": found["title"]}


@app.get("/api/b/{bot_id}/emoji/account")
async def api_account_emoji(_: BotRunner = Depends(need_bot)):
    """发帖账号加入过的 emoji 包，让用户挑选要放进后台的。"""
    if not poster.ready:
        return {"ready": False, "packs": []}
    try:
        return {"ready": True, "packs": await poster.packs(True)}
    except PosterError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/b/{bot_id}/emoji/{name}")
def api_delete_emoji(name: str, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        db.execute(delete(EmojiPack).where(EmojiPack.bot_id == r.id, EmojiPack.name == name))
        db.commit()
    return {"ok": True}


def check_emoji_id(emoji_id: str) -> str:
    if not re.fullmatch(r"\d{5,25}", emoji_id):      # 会用在文件名里
        raise HTTPException(404, "没有预览图")
    return emoji_id


async def find_emoji(r: BotRunner, emoji_id: str) -> dict:
    found = await r.bot.do_api_request("getCustomEmojiStickers", api_kwargs={"custom_emoji_ids": [emoji_id]})
    if not found:
        raise HTTPException(404, "没有预览图")
    return found[0]


def unpack_tgs(data: bytes) -> bytes:
    """TGS 是压缩过的 Lottie JSON。限制解开后的大小。"""
    out = zlib.decompressobj(31).decompress(data, 5 * 1024 * 1024)
    if not isinstance(json.loads(out), dict):
        raise ValueError
    return out


@app.get("/api/b/{bot_id}/emoji/{emoji_id}/motion")
async def api_emoji_motion(emoji_id: str, r: BotRunner = Depends(need_bot)):
    """会动的原图：WEBM 影片、Lottie JSON，或本来就不会动的图片。第一次用到时才下载。"""
    base = os.path.join(config.MEDIA_DIR, f"emoji_{check_emoji_id(emoji_id)}")
    path = next((p for p in (base + ".motion", base + ".tint") if os.path.exists(p)), "")
    if not path:
        need_running(r)
        try:
            async with emoji_slots:
                x = await find_emoji(r, emoji_id)
                data = bytes(await (await r.bot.get_file(x["file_id"])).download_as_bytearray())
            if x.get("is_animated"):
                data = unpack_tgs(data)
        except TelegramError:
            raise HTTPException(503, "暂时读不到预览图")
        except (ValueError, zlib.error):
            raise HTTPException(404, "没有预览图")
        path = base + (".tint" if x.get("needs_repainting") else ".motion")      # tint：颜色跟着文字走
        temp = f"{path}.{uuid.uuid4().hex}"
        with open(temp, "wb") as f:
            f.write(data)
        os.replace(temp, path)
    with open(path, "rb") as f:
        data = f.read()
    kind = "video/webm" if data[:4] == b"\x1aE\xdf\xa3" else "application/json" if data[:1] == b"{" else "image/png" if data[:4] == b"\x89PNG" else "image/webp"
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=2592000", "X-Content-Type-Options": "nosniff", "X-Tint": "1" if path.endswith(".tint") else "0"})


@app.get("/api/b/{bot_id}/emoji/{emoji_id}/image")
async def api_emoji_image(emoji_id: str, r: BotRunner = Depends(need_bot)):
    """emoji 的静态预览图。第一次用到时才下载，之后读本地的。"""
    with SessionLocal() as db:
        file_id = next((i[2] for p in packs(db, r.id) for i in json.loads(p.items) if i[0] == emoji_id), "")
    path = os.path.join(config.MEDIA_DIR, f"emoji_{check_emoji_id(emoji_id)}")
    if not os.path.exists(path):
        need_running(r)
        try:
            if not file_id:         # 没加入过这个 emoji 包，直接问 Telegram
                x = await find_emoji(r, emoji_id)
                still = not x.get("is_animated") and not x.get("is_video")
                file_id = (x.get("thumbnail") or {}).get("file_id") or (x["file_id"] if still else "")
                if not file_id:
                    raise HTTPException(404, "没有预览图")
            async with emoji_slots:
                data = bytes(await (await r.bot.get_file(file_id)).download_as_bytearray())
        except TelegramError:
            raise HTTPException(503, "暂时读不到预览图")
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    with open(path, "rb") as f:
        data = f.read()
    kind = "image/webp" if data[:4] == b"RIFF" else "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=2592000", "X-Content-Type-Options": "nosniff"})


# ---- 贴纸 ----
@app.get("/api/b/{bot_id}/stickers")
def api_stickers(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        return [{"name": p.name, "title": p.title, "items": [{k: x[k] for k in ("uid", "emoji", "premium")} for x in json.loads(p.items)]}
                for p in db.scalars(select(StickerPack).where(StickerPack.bot_id == r.id).order_by(StickerPack.title))]


@app.post("/api/b/{bot_id}/stickers")
async def api_add_stickers(payload: dict, r: BotRunner = Depends(need_bot)):
    """接受贴纸包链接（t.me/addstickers/xxx）或包名。"""
    need_running(r)
    name = re.sub(r"^(https?://)?(t\.me|telegram\.me)/(addemoji|addstickers)/", "", str(payload.get("ref") or "").strip(), flags=re.I).split("?")[0].strip("/")
    if not re.fullmatch(r"[A-Za-z]\w{0,63}", name):
        raise HTTPException(400, "请贴上贴纸包的链接，例如 t.me/addstickers/xxx")
    try:
        found = await r.bot.do_api_request("getStickerSet", api_kwargs={"name": name})
    except TelegramError:
        raise HTTPException(400, "找不到这个贴纸包，请检查链接")
    if found.get("sticker_type") != "regular":
        raise HTTPException(400, "这不是贴纸包，emoji 包请到「Premium emoji」加入")
    items = [{"uid": x["file_unique_id"], "set": found["name"], "file": x["file_id"], "emoji": x.get("emoji") or "🙂", "premium": bool(x.get("premium_animation")), "tgs": bool(x.get("is_animated")),
              "thumb": (x.get("thumbnail") or {}).get("file_id") or ("" if x.get("is_animated") or x.get("is_video") else x["file_id"])} for x in found["stickers"]]
    with SessionLocal() as db:
        db.merge(StickerPack(bot_id=r.id, name=found["name"], title=found["title"][:128], items=json.dumps(items, ensure_ascii=False)))
        db.commit()
    return {"ok": True, "title": found["title"]}


@app.get("/api/b/{bot_id}/stickers/account")
async def api_account_stickers(_: BotRunner = Depends(need_bot)):
    if not poster.ready:
        return {"ready": False, "packs": []}
    try:
        return {"ready": True, "packs": await poster.packs(False)}
    except PosterError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/b/{bot_id}/stickers/{name}")
def api_delete_stickers(name: str, r: BotRunner = Depends(need_bot)):
    """已经用在消息里的贴纸有自己的一份资料，不受影响。"""
    with SessionLocal() as db:
        db.execute(delete(StickerPack).where(StickerPack.bot_id == r.id, StickerPack.name == name))
        db.commit()
    return {"ok": True}


@app.get("/api/b/{bot_id}/stickers/{uid}/{what}")
async def api_sticker_file(uid: str, what: str, r: BotRunner = Depends(need_bot)):
    """image：静态预览图；motion：原图，可能会动。第一次用到时才下载。"""
    if what not in ("image", "motion") or not re.fullmatch(r"[\w-]{6,40}", uid, re.ASCII):       # 会用在文件名里
        raise HTTPException(404, "没有预览图")
    with SessionLocal() as db:
        x = find_sticker(db, r.id, uid)
    file_id = x and x["thumb" if what == "image" else "file"]
    if not file_id:
        raise HTTPException(404, "没有预览图")
    path = os.path.join(config.MEDIA_DIR, f"sticker_{uid}.{what}")
    if not os.path.exists(path):
        need_running(r)
        try:
            async with emoji_slots:
                data = bytes(await (await r.bot.get_file(file_id)).download_as_bytearray())
            if x["tgs"] and what == "motion":
                data = unpack_tgs(data)
        except TelegramError:
            raise HTTPException(503, "暂时读不到预览图")
        except (ValueError, zlib.error):
            raise HTTPException(404, "没有预览图")
        temp = f"{path}.{uuid.uuid4().hex}"
        with open(temp, "wb") as f:
            f.write(data)
        os.replace(temp, path)
    with open(path, "rb") as f:
        data = f.read()
    kind = next((k for head, k in ((b"\x1aE\xdf\xa3", "video/webm"), (b"{", "application/json"), (b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg")) if data.startswith(head)), "image/webp")
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=2592000", "X-Content-Type-Options": "nosniff"})


# ---- 排程 ----
@app.get("/api/b/{bot_id}/schedules")
def api_schedules(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        via = {x.schedule_id: str(x.chat_id) for x in db.scalars(select(ScheduleVia).where(ScheduleVia.bot_id == r.id))}
        return [{"id": s.id, "via": via[s.id] if s.id in via and int(via[s.id]) in json.loads(s.targets) else None, "hour": s.hour, "minute": s.minute, "message_id": s.message_id, "to_users": s.to_users,
                 "targets": [str(x) for x in json.loads(s.targets)]}
                for s in db.scalars(select(Schedule).where(Schedule.bot_id == r.id).order_by(Schedule.hour, Schedule.minute, Schedule.id))]


def schedule_fields(db, r: BotRunner, payload: dict) -> dict:
    h, m = payload.get("hour"), payload.get("minute")
    if type(h) is not int or type(m) is not int or not (0 <= h <= 23 and 0 <= m <= 59):
        raise HTTPException(400, "时间不正确")
    d = destination(db, r, payload)
    return {"hour": h, "minute": m, **d, "targets": json.dumps(d["targets"])}


def set_via(db, s: Schedule, via: Optional[int]):
    if via:
        db.merge(ScheduleVia(schedule_id=s.id, bot_id=s.bot_id, chat_id=via))
    else:
        db.execute(delete(ScheduleVia).where(ScheduleVia.schedule_id == s.id))


@app.post("/api/b/{bot_id}/schedules")
async def api_add_schedule(payload: dict, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        f = schedule_fields(db, r, payload)
        via = f.pop("via")
        s = Schedule(bot_id=r.id, **f)
        db.add(s)
        db.flush()
        set_via(db, s, via)
        db.commit()
    reload_jobs()
    return {"ok": True}


@app.patch("/api/b/{bot_id}/schedules/{sid}")
async def api_edit_schedule(sid: int, payload: dict, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        s = own(db, Schedule, sid, r.id)
        f = schedule_fields(db, r, payload)
        set_via(db, s, f.pop("via"))
        for k, v in f.items():
            setattr(s, k, v)
        db.commit()
    reload_jobs()
    return {"ok": True}


@app.delete("/api/b/{bot_id}/schedules/{sid}")
async def api_delete_schedule(sid: int, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        s = own(db, Schedule, sid, r.id)
        set_via(db, s, None)
        db.delete(s)
        db.commit()
    reload_jobs()
    return {"ok": True}


# ---- 频道与群组 ----
def need_running(r: BotRunner):
    if not r.app:
        raise HTTPException(400, "bot 没有在运行")


# ---- bot 在 Telegram 的公开资料（直接读写 Telegram，后台不另存） ----
PROFILE = {"name": (64, "名字"), "description": (512, "简介"), "about": (120, "短介绍")}


def refusal(e: TelegramError) -> str:
    if isinstance(e, RetryAfter):
        minutes = math.ceil(e.retry_after / 60)
        return f"Telegram 限制了更改次数，请 {math.ceil(minutes / 60)} 小时后再试" if minutes > 90 else f"Telegram 限制了更改次数，请 {minutes} 分钟后再试"
    if isinstance(e, TimedOut):
        return "连接 Telegram 超时，可能已经更改，请刷新页面确认"
    return f"Telegram 没有接受：{e.message}"


@app.get("/api/b/{bot_id}/profile")
async def api_profile(r: BotRunner = Depends(need_bot)):
    need_running(r)
    try:
        name, long, short = await asyncio.gather(r.bot.get_my_name(), r.bot.get_my_description(), r.bot.get_my_short_description())
    except TelegramError as e:
        logger.warning("读取 bot 资料失败: %s", type(e).__name__)
        raise HTTPException(502, "读不到 Telegram 上的资料，请重试")
    return {"name": name.name, "description": long.description, "about": short.short_description}


@app.patch("/api/b/{bot_id}/profile")
async def api_edit_profile(payload: dict, r: BotRunner = Depends(need_bot), me: Me = Depends(need_login)):
    """只改有传来的栏位。逐个更改，其中一个失败不影响其他。"""
    need_running(r)
    fields = {}
    for key, (limit, label) in PROFILE.items():
        if key not in payload:
            continue
        text = lines(str(payload[key] or "")).strip()
        if key != "description":
            text = " ".join(text.split())
        if len(text.encode("utf-16-le")) // 2 > limit:
            raise HTTPException(400, f"{label}不能超过 {limit} 个字")
        fields[key] = text
    if "name" in fields:
        need_owner(me)
        if not fields["name"]:
            raise HTTPException(400, "请填写名字")
    calls = {"name": r.bot.set_my_name, "description": r.bot.set_my_description, "about": r.bot.set_my_short_description}
    out = {"saved": {}, "errors": {}}
    for key, text in fields.items():
        try:
            await calls[key](text)
            out["saved"][key] = text
        except TelegramError as e:
            logger.warning("bot %s 更改 %s 失败: %s", r.id, key, e)
            out["errors"][key] = refusal(e)
    return out


@app.post("/api/b/{bot_id}/photo")
async def api_set_photo(file: UploadFile = File(...), r: BotRunner = Depends(need_bot), _: Me = Depends(need_owner)):
    """更换 bot 头像。Telegram 只收 JPG，浏览器已先裁成正方形并转好。"""
    need_running(r)
    data = await file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise HTTPException(400, "图片不能超过 10MB")
    if not data.startswith(b"\xff\xd8"):
        raise HTTPException(400, "头像必须是 JPG 图片")
    try:
        await r.bot.do_api_request("setMyProfilePhoto", api_kwargs={
            "photo": {"type": "static", "photo": "attach://picture"}, "picture": InputFile(data, filename="photo.jpg")})
    except TelegramError as e:
        logger.warning("bot %s 更换头像失败: %s", r.id, e)
        raise HTTPException(400, refusal(e))

    def current():
        with SessionLocal() as db:
            row = db.get(Meta, f"avatar:{r.id}")
            return row.value if row else ""
    old = current()
    for wait in (0, 1, 2):          # Telegram 有时要过一下才给出新头像
        await asyncio.sleep(wait)
        await r.sync_avatar()
        if current() != old:
            break
    return {"ok": True}


@app.get("/api/b/{bot_id}/chats")
def api_chats(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        quiet = set(db.scalars(select(Meta.key).where(Meta.key.like(f"quiet:{r.id}:%") | Meta.key.like(f"account:{r.id}:%"))))
        chats = [{"id": str(c.chat_id), "kind": c.kind, "title": c.title, "active": c.active, "to_users": c.to_users,
                  "targets": [str(x) for x in json.loads(c.targets)], "mode": c.mode,
                  "account": r.account_key(c.chat_id) in quiet, "quiet": r.quiet_key(c.chat_id) in quiet, "quiet_fail": c.chat_id in r.quiet_fail}
                 for c in db.scalars(select(Chat).where(Chat.bot_id == r.id).order_by(Chat.title))]
    return {"chats": chats, "poster": poster.ready, "delay": r.delay, "users": r.subscriber_count()}


@app.post("/api/b/{bot_id}/chats")
async def api_add_chat(payload: dict, r: BotRunner = Depends(need_bot)):
    need_running(r)
    ref = re.sub(r"^(https?://)?t\.me/", "@", str(payload.get("ref") or "").strip()).rstrip("/")
    if not re.fullmatch(r"@?[A-Za-z]\w{3,31}|-\d{5,20}", ref):
        raise HTTPException(400, "请填 @用户名 或以 - 开头的 ID")
    try:
        chat = await r.bot.get_chat(int(ref) if ref[0] == "-" else "@" + ref.lstrip("@"))
        if chat.type == "private":
            raise HTTPException(400, "这是个人账号，不是频道或群组")
        member = await r.bot.get_chat_member(chat.id, r.bot.id)
    except TelegramError:
        raise HTTPException(400, "找不到，请先把这个 bot 加进去")
    if member.status in ("left", "kicked") or (chat.type == "channel" and member.status != "administrator"):
        raise HTTPException(400, "请先把 bot 设为频道管理员" if chat.type == "channel" else "请先把 bot 加进群组")
    r.see_chat(chat)
    return {"ok": True, "title": chat.title}


@app.patch("/api/b/{bot_id}/chats/{chat_id}")
def api_edit_chat(chat_id: int, payload: dict, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        c = db.get(Chat, (r.id, chat_id))
        if not c or c.kind != "channel":
            raise HTTPException(404, "找不到这个频道")
        if isinstance(payload.get("to_users"), bool):
            c.to_users = payload["to_users"]
        if payload.get("mode") in ("forward", "copy"):
            c.mode = payload["mode"]
        if isinstance(payload.get("targets"), list):
            want = {str(x) for x in payload["targets"]}
            groups = db.scalars(select(Chat.chat_id).where(Chat.bot_id == r.id, Chat.kind == "group"))
            c.targets = json.dumps(sorted(g for g in groups if str(g) in want))
        db.commit()
    return {"ok": True}


@app.put("/api/b/{bot_id}/chats/{chat_id}/quiet")
async def api_quiet_chat(chat_id: int, payload: dict, r: BotRunner = Depends(need_bot)):
    """自动删除群组里「xx 加入了群组 / 离开了群组」的提示。"""
    on = payload.get("on") is True
    with SessionLocal() as db:
        c = db.get(Chat, (r.id, chat_id))
        if not c or c.kind != "group":
            raise HTTPException(404, "找不到这个群组")
    if on:
        need_running(r)
        try:
            allowed = await r.can_hide(chat_id)
        except TelegramError as e:
            logger.warning("读取 %s 的权限失败: %s", chat_id, e)
            raise HTTPException(400, "读不到这个群组的权限，请确认 bot 还在群里")
        if not allowed:
            raise HTTPException(400, "请先在 Telegram 把 bot 设为这个群组的管理员，并开启「删除消息」权限")
    with SessionLocal() as db:
        if on:
            db.merge(Meta(key=r.quiet_key(chat_id), value="1"))
        else:
            db.execute(delete(Meta).where(Meta.key == r.quiet_key(chat_id)))
        db.commit()
    r.quiet_fail.discard(chat_id)
    return {"ok": True}


@app.put("/api/b/{bot_id}/chats/{chat_id}/account")
async def api_account_chat(chat_id: int, payload: dict, r: BotRunner = Depends(need_bot)):
    """后台发到这个频道的消息，改由 Premium 账号发帖。"""
    on = payload.get("on") is True
    with SessionLocal() as db:
        c = db.get(Chat, (r.id, chat_id))
        if not c or c.kind != "channel":
            raise HTTPException(404, "找不到这个频道")
    if on:
        try:
            await poster.check_channel(chat_id)
        except PosterError as e:
            raise HTTPException(400, str(e))
    with SessionLocal() as db:
        if on:
            db.merge(Meta(key=r.account_key(chat_id), value="1"))
        else:
            db.execute(delete(Meta).where(Meta.key == r.account_key(chat_id)))
        db.commit()
    return {"ok": True}


@app.delete("/api/b/{bot_id}/chats/{chat_id}")
async def api_leave_chat(chat_id: int, r: BotRunner = Depends(need_bot)):
    need_running(r)
    with SessionLocal() as db:
        if not db.get(Chat, (r.id, chat_id)):
            raise HTTPException(404, "找不到，可能刚被别人移除了")
    try:
        await r.bot.leave_chat(chat_id)
    except TelegramError as e:
        logger.warning("退出 %s 时出错（可能早已不在里面）: %s", chat_id, e)
    r.detach(chat_id, forget=True)
    return {"ok": True}


# ---- 发送与记录 ----
def post_link(chat_id: int, message_id: int) -> str:
    return f"https://t.me/c/{str(chat_id)[4:]}/{message_id}"        # 频道成员才打得开，私密频道也适用


@app.get("/api/b/{bot_id}/views")
async def api_views(r: BotRunner = Depends(need_bot)):
    """每次发送在频道留下的帖子和浏览数。"""
    await r.refresh_views()
    out = {}
    with SessionLocal() as db:
        recent = select(Send.id).where(Send.bot_id == r.id).order_by(desc(Send.id)).limit(50)
        for p, title in db.execute(select(SendPost, Chat.title).outerjoin(Chat, (Chat.chat_id == SendPost.chat_id) & (Chat.bot_id == SendPost.bot_id))
                                   .where(SendPost.send_id.in_(recent))):
            out.setdefault(str(p.send_id), []).append({"title": title or str(p.chat_id), "link": post_link(p.chat_id, p.message_id), "views": p.views, "forwards": p.forwards})
    return {"poster": poster.ready, "posts": out}


@app.get("/api/b/{bot_id}/sends")
def api_sends(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        rows = db.scalars(select(Send).where(Send.bot_id == r.id).order_by(desc(Send.id)).limit(50)).all()
        detailed = set(db.scalars(select(SendResult.send_id).where(SendResult.send_id.in_([x.id for x in rows])).distinct()))
        return [{"id": x.id, "kind": x.kind, "actor": x.actor, "source": x.source_title, "snippet": x.snippet, "status": x.status,
                 "note": x.note, "total": x.total, "sent": x.sent, "blocked": x.blocked, "failed": x.failed,
                 "details": x.id in detailed, "created_at": iso(x.created_at)} for x in rows]


@app.post("/api/b/{bot_id}/sends")
async def api_send_now(payload: dict, r: BotRunner = Depends(need_bot), me: Me = Depends(need_login)):
    need_running(r)
    with SessionLocal() as db:
        d = destination(db, r, payload)
    return {"ok": True, "id": r.broadcast("manual", d["message_id"], d["to_users"], d["targets"], actor=me.name, via=d["via"])}


@app.post("/api/b/{bot_id}/sends/once")
async def api_send_once(text: str = Form(""), buttons: str = Form("[]"), sticker: str = Form(""), to: str = Form(...), file: Optional[UploadFile] = File(None),
                        r: BotRunner = Depends(need_bot), me: Me = Depends(need_login)):
    """写好就发，只发这一次：不会加入已保存的消息，排程也抽不到。"""
    need_running(r)
    text, rows = lines(text).strip(), clean_buttons(buttons)
    with SessionLocal() as db:
        st = pick_sticker(db, r, sticker)
    if not text and not file and not st:
        raise HTTPException(400, "请填写文案，或添加图片或贴纸")
    check_length(text, bool(file))
    try:
        where = json.loads(to)
        where = {k: where.get(k) for k in ("to_users", "targets", "via")}
    except (ValueError, AttributeError):
        raise HTTPException(400, "请至少选一个发送对象")
    with SessionLocal() as db:
        d = destination(db, r, where)
    image = await save_image(file, r.id, "once_") if file else None
    return {"ok": True, "id": r.broadcast("manual", None, d["to_users"], d["targets"], actor=me.name, via=d["via"],
                                          once={"text": text, "image": image, "rows": rows, "sticker": st})}


@app.post("/api/b/{bot_id}/sends/{sid}/stop")
async def api_stop_send(sid: int, r: BotRunner = Depends(need_bot)):
    if not r.cancel(sid):
        raise HTTPException(400, "这次发送已经结束")
    return {"ok": True}


@app.get("/api/b/{bot_id}/sends/{sid}/results")
def api_results(sid: int, r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        own(db, Send, sid, r.id)
        rows = db.execute(
            select(SendResult, Subscriber.name, Subscriber.username, Chat.title)
            .outerjoin(Subscriber, (Subscriber.chat_id == SendResult.chat_id) & (Subscriber.bot_id == r.id))
            .outerjoin(Chat, (Chat.chat_id == SendResult.chat_id) & (Chat.bot_id == r.id))
            .where(SendResult.send_id == sid).order_by(SendResult.chat_id)).all()
        return [{"chat_id": str(x.chat_id), "result": x.result, "reason": x.reason, "name": name or title or "",
                 "username": username if username and username[0] != "!" else ""} for x, name, username, title in rows]


# ---- 订阅者 ----
@app.get("/api/b/{bot_id}/users")
def api_users(r: BotRunner = Depends(need_bot)):
    with SessionLocal() as db:
        rows = db.scalars(select(Subscriber).where(Subscriber.bot_id == r.id).order_by(desc(Subscriber.created_at), desc(Subscriber.chat_id))).all()
    return {"names": r.names, "users": [{
        "chat_id": str(u.chat_id), "name": u.name, "username": "" if u.username.startswith("!") else u.username,
        "state": "ok" if u.name else {"!gone": "gone", "!missing": "missing"}.get(u.username, "todo"),
        "created_at": iso(u.created_at), "local": utc(u.created_at).astimezone(TZ).strftime("%Y-%m-%d %H:%M")} for u in rows]}


@app.delete("/api/b/{bot_id}/users/{chat_id}")
def api_delete_user(chat_id: int, r: BotRunner = Depends(need_bot)):
    r.unsubscribe(chat_id)
    return {"ok": True}


@app.post("/api/b/{bot_id}/users/import")
async def api_import_users(payload: dict, r: BotRunner = Depends(need_bot)):
    """从旧后台导出的 CSV 搬名单：每行第一栏是 chat_id。只加新的，不删旧的。"""
    ids = {}
    for line in str(payload.get("text") or "").lstrip("\ufeff").splitlines():
        cells = [c.strip().strip('"') for c in line.split(",")]
        if re.fullmatch(r"\d{4,18}", cells[0]):
            when = None
            if len(cells) > 1:
                try:
                    when = utc(datetime.fromisoformat(cells[1].replace("Z", "+00:00")))
                except ValueError:
                    pass
            ids.setdefault(int(cells[0]), when if when and when <= now() else now())
    if not ids:
        raise HTTPException(400, "文件里没有找到 Chat ID")
    if len(ids) > 200000:
        raise HTTPException(400, "一次最多 20 万位")
    with SessionLocal() as db:
        have = set(db.scalars(select(Subscriber.chat_id).where(Subscriber.bot_id == r.id)))
        new = [Subscriber(bot_id=r.id, chat_id=k, created_at=v) for k, v in ids.items() if k not in have]
        db.add_all(new)
        db.commit()
    if new and r.app:
        r.spawn(r.fill_names())
    return {"added": len(new), "skipped": len(ids) - len(new)}


# ---- 频道与群组的成员 ----
def own_chats(r: BotRunner) -> list:
    with SessionLocal() as db:
        return [(c.chat_id, c.title, c.kind) for c in db.scalars(select(Chat).where(Chat.bot_id == r.id, Chat.active.is_(True)).order_by(Chat.kind, Chat.title))]


@app.get("/api/b/{bot_id}/members")
async def api_members(chat: Optional[int] = None, r: BotRunner = Depends(need_bot)):
    chats = own_chats(r)
    if chat is None or chat not in [c[0] for c in chats]:
        chat = chats[0][0] if chats else None
    out = {"chats": [{"id": str(i), "title": t, "kind": k} for i, t, k in chats], "chat": str(chat) if chat else None, "job": r.checking,
           "facts": await r.chat_facts(chat) if chat and r.app else {"count": None, "admin": None}, "rows": [], "joined": 0, "left": 0}
    if not chat:
        return out
    day = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    local = lambda d: utc(d).astimezone(TZ).strftime("%Y-%m-%d %H:%M") if d else ""
    with SessionLocal() as db:
        rows = db.execute(select(Member, Subscriber.chat_id).outerjoin(Subscriber, (Subscriber.bot_id == r.id) & (Subscriber.chat_id == Member.user_id))
                          .where(Member.bot_id == r.id, Member.chat_id == chat)).all()
    for m, sub in rows:
        out["joined"] += bool(m.joined_at and utc(m.joined_at) >= day)
        out["left"] += bool(m.left_at and utc(m.left_at) >= day)
    rows.sort(key=lambda x: utc(x[0].left_at or x[0].joined_at or x[0].seen_at), reverse=True)
    out["rows"] = [{"chat_id": str(m.user_id), "name": m.name, "username": m.username, "inside": m.inside, "joined": local(m.joined_at),
                    "left": local(m.left_at), "subscribed": sub is not None} for m, sub in rows]
    return out


@app.post("/api/b/{bot_id}/members/check")
async def api_check_members(payload: dict, r: BotRunner = Depends(need_bot)):
    """给 user：查这个人在哪些频道和群组；给 chat：检查全部订阅者。"""
    need_running(r)
    chats = own_chats(r)
    if payload.get("chat"):
        chat = next((c[0] for c in chats if str(c[0]) == str(payload["chat"])), None)
        if chat is None:
            raise HTTPException(404, "找不到这个频道或群组")
        if r.checking["running"]:
            raise HTTPException(400, "正在检查，请等它完成")
        r.spawn(r.check_all(chat))
        await asyncio.sleep(0)
        return r.checking
    ref = str(payload.get("user") or "").strip().lstrip("@")
    with SessionLocal() as db:
        if not re.fullmatch(r"\d{4,18}", ref):      # bot 不能用 @用户名 查人，只能从见过的人里找
            ref = ref.lower()
            found = db.scalar(select(Subscriber.chat_id).where(Subscriber.bot_id == r.id, func.lower(Subscriber.username) == ref)) or \
                db.scalar(select(Member.user_id).where(Member.bot_id == r.id, func.lower(Member.username) == ref))
            if not found or not ref:
                raise HTTPException(400, "没见过这个用户名，请改用数字 ID")
            ref = found
    uid, out = int(ref), []
    for cid, title, kind in chats[:30]:
        try:
            state = "in" if await r.is_inside(cid, uid) else "out"
        except TelegramError as e:
            logger.warning("检查 %s 在 %s 失败: %s", uid, cid, e)
            state = "unknown"
        out.append({"id": str(cid), "title": title, "kind": kind, "state": state})
    return {"user": str(uid), "chats": out}


@app.post("/api/b/{bot_id}/names")
async def api_names(r: BotRunner = Depends(need_bot)):
    need_running(r)
    if not r.names["running"]:
        r.spawn(r.fill_names(retry=True))
        await asyncio.sleep(0)
    return r.names


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
