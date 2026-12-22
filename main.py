# -*- coding: utf-8 -*-
import os
import re
import json
import asyncio
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from contextlib import asynccontextmanager

import pytz
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Header
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, func, desc

from telegram.ext import ApplicationBuilder, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram import Update
from telegram.error import BadRequest, RetryAfter, TelegramError

# --- Config & DB ---
from config import (
    BOT_TOKEN, USER_FILE, BACKUP_DIR, MEDIA_DIR, RANDOM_DIR,
    DEFAULT_MESSAGE_TEMPLATE, DEFAULT_IMAGE, RANDOM_MESSAGES,
    SCHEDULES_DEFAULT, TIMEZONE, GROUPS_FILE, SCHEDULES_FILE,
    ADMIN_KEY, ADMIN_USER, ADMIN_PASS, SECRET_KEY,
)
from db import SessionLocal, init_db
from models import User, LinkedChat, UserProfile
from broadcaster import Broadcaster

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("daily_sender")
# httpx 的 INFO 日志会打印含 Bot token 的完整网址，必须关掉
logging.getLogger("httpx").setLevel(logging.WARNING)

# SECRET_KEY 未设置时不再使用公开的默认值，改用临时随机值（重启后需重新登录后台）
if not SECRET_KEY or SECRET_KEY == "change-me-please":
    logger.warning("SECRET_KEY 未设置，本次使用临时随机值；请在环境变量中设置")
    SECRET_KEY = secrets.token_urlsafe(48)

# 上传限制
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # Telegram 图片上限 10MB

TZ = pytz.timezone(TIMEZONE)

# ---------------- Managers ----------------
class UserManagerDB:
    def add(self, chat_id: int):
        with SessionLocal() as db:
            exists = db.scalar(select(User).where(User.chat_id == chat_id))
            if not exists:
                db.add(User(chat_id=int(chat_id)))  # models.py 默认 UTC now()
                db.commit()

    def remove(self, chat_id: int):
        with SessionLocal() as db:
            u = db.scalar(select(User).where(User.chat_id == chat_id))
            if u:
                db.delete(u)
                profile = db.get(UserProfile, chat_id)
                if profile:
                    db.delete(profile)
                db.commit()

    def save_profile(self, chat_id: int, name: str, username: Optional[str]):
        """name 为空时，username 存放原因：!gone 账号已注销，!missing Telegram 找不到。"""
        with SessionLocal() as db:
            p = db.get(UserProfile, chat_id)
            if not p:
                p = UserProfile(chat_id=chat_id, name="", username="")
                db.add(p)
            p.name, p.username = name[:255], (username or "")[:64]
            p.updated_at = datetime.now(timezone.utc)
            db.commit()

    def need_profile(self, days: int = 30, retry: bool = False) -> List[int]:
        """要读取名字的订阅者，最新的排前面（和后台显示顺序一致）。retry=True 时连读不到的也重试。"""
        limit = datetime.now(timezone.utc) - timedelta(days=days)
        with SessionLocal() as db:
            empty = (UserProfile.name == "") if retry else ((UserProfile.name == "") & (UserProfile.username == ""))
            q = (select(User.chat_id).outerjoin(UserProfile, UserProfile.chat_id == User.chat_id)
                 .where((UserProfile.chat_id.is_(None)) | empty | (UserProfile.updated_at < limit))
                 .order_by(desc(User.created_at), desc(User.id)))
            return list(db.scalars(q))

    def is_subscribed(self, chat_id: int) -> bool:
        with SessionLocal() as db:
            count = db.scalar(select(func.count()).select_from(User).where(User.chat_id == chat_id))
            return bool(count and count > 0)

    def all_chat_ids(self) -> List[int]:
        with SessionLocal() as db:
            rows = db.execute(select(User.chat_id)).all()
            return [r[0] for r in rows]

class MessageGroupManager:
    def __init__(self, groups_file: str):
        self.groups_file = groups_file
        self.groups: List[dict] = self._load()
        os.makedirs(MEDIA_DIR, exist_ok=True)
        for g in self.groups:
            if g.get("image"):
                g["image"] = os.path.basename(g["image"])

    def _load(self) -> List[dict]:
        try:
            if os.path.exists(self.groups_file):
                with open(self.groups_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "groups" in data:
                        return list(data["groups"])
                    elif isinstance(data, list):
                        return list(data)
        except Exception as e:
            logger.error(f"加载消息组失败: {e}")
        return []

    def save(self):
        try:
            with open(self.groups_file, "w", encoding="utf-8") as f:
                json.dump({"groups": self.groups}, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"保存消息组失败: {e}")

    def add(self, image_filename: Optional[str], message: str):
        self.groups.append({
            "image": os.path.basename(image_filename) if image_filename else None,
            "message": message.strip(),
        })
        self.save()

    def delete(self, idx: int):
        if 0 <= idx < len(self.groups):
            del self.groups[idx]
            self.save()
        else:
            raise IndexError("group index out of range")

    def update(self, idx: int, message: Optional[str] = None, image: Optional[str] = None):
        if not (0 <= idx < len(self.groups)):
            raise IndexError("group index out of range")
        if message is not None:
            self.groups[idx]["message"] = (message or "").strip()
        if image is not None:
            self.groups[idx]["image"] = os.path.basename(image) if image else None
        self.save()

    def random(self):
        import random
        if not self.groups:
            return None
        return random.choice(self.groups)

class ScheduleManager:
    def __init__(self, schedules_file: str, default: List[dict]):
        self.schedules_file = schedules_file
        self.default = default

    def list(self) -> List[dict]:
        try:
            if os.path.exists(self.schedules_file):
                with open(self.schedules_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "schedules" in data:
                        return list(data["schedules"])
                    elif isinstance(data, list):
                        return list(data)
        except Exception as e:
            logger.error(f"加载日程失败: {e}")
        return list(self.default)

    def save_all(self, items: List[dict]):
        with open(self.schedules_file, "w", encoding="utf-8") as f:
            json.dump({"schedules": items}, f, ensure_ascii=False, indent=2)

    def add(self, hour: int, minute: int):
        items = self.list()
        items.append({"hour": int(hour), "minute": int(minute)})
        uniq  = {(x["hour"], x["minute"]) for x in items}
        items = [{"hour": h, "minute": m} for (h, m) in sorted(uniq)]
        self.save_all(items)

    def delete(self, hour: int, minute: int):
        items = self.list()
        items = [x for x in items if not (x.get("hour") == hour and x.get("minute") == minute)]
        self.save_all(items)

# ---------------- Globals ----------------
user_manager     = UserManagerDB()
group_manager    = MessageGroupManager(GROUPS_FILE)
schedule_manager = ScheduleManager(SCHEDULES_FILE, SCHEDULES_DEFAULT)

telegram_app = None
# 频道发帖后等多久才转发（秒）；期间可以改帖、删帖或在后台取消
broadcaster  = Broadcaster(delay=int(os.getenv("FORWARD_DELAY", "60")))
scheduler    = AsyncIOScheduler(
    timezone=TZ,
    job_defaults={"misfire_grace_time": 300, "coalesce": True},  # 迟到 5 分钟内仍会发送
)

# ---------------- Custom Emoji（HTML 标签法） ----------------
# 允许：<ce:123>, ＜ce：123＞, < ce : 123 > 等写法
CE_PATTERN = re.compile(r"[<＜]\s*ce\s*[:：]\s*(\d+)\s*[>＞]", re.IGNORECASE)

def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def render_text_with_ce(src: str):
    """
    把占位符替换为 <tg-emoji emoji-id="...">🙂</tg-emoji> ，并返回 (text, parse_mode)
    如果没有占位符，返回原文与 None。
    """
    if not src:
        return src, None

    parts = []
    last = 0
    matched = 0
    for m in CE_PATTERN.finditer(src):
        parts.append(_html_escape(src[last:m.start()]))
        ceid = m.group(1)
        parts.append(f'<tg-emoji emoji-id="{ceid}">🙂</tg-emoji>')
        last = m.end()
        matched += 1
    parts.append(_html_escape(src[last:]))

    if matched:
        logger.info(f"[CE/HTML] matched {matched} custom emoji placeholder(s)")
        return "".join(parts), "HTML"
    else:
        logger.info("[CE/HTML] no placeholder matched")
        return src, None

# ---------------- Telegram handlers ----------------
async def group_admin_only(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """私聊一律放行；群组里只有管理员可以用 /start、/stop、/test。"""
    chat, user, sender = update.effective_chat, update.effective_user, update.effective_message.sender_chat
    if chat.type == "private":
        return True
    broadcaster.see_chat(chat)
    if sender and sender.id == chat.id:     # 匿名管理员
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("creator", "administrator")
    except TelegramError as e:
        logger.warning(f"查询群管理员失败: {e}")
        return False

async def on_bot_membership(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """bot 被加入 / 移出频道或群组时自动登记。"""
    change = update.my_chat_member
    if change.chat.type != "private":
        broadcaster.see_chat(change.chat, active=change.new_chat_member.status not in ("left", "kicked"))

async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    broadcaster.on_post(update.channel_post)

async def on_group_migrated(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if msg.migrate_to_chat_id:
        broadcaster.migrate(msg.chat.id, msg.migrate_to_chat_id)

def remember_name(chat):
    """记下名字；失败也不影响订阅。"""
    try:
        user_manager.save_profile(chat.id, chat.title or chat.full_name or "", chat.username)
    except Exception:
        logger.exception("保存用户名字失败")

names_job = {"running": False, "total": 0, "done": 0, "waiting": 0}

async def read_name(cid: int):
    """直接取原始资料，不解析用不到的字段，避免个别用户的特殊资料导致出错。"""
    try:
        c = await telegram_app.bot.do_api_request("getChat", api_kwargs={"chat_id": cid})
    except BadRequest as e:
        if "not found" not in e.message.lower():
            raise
        user_manager.save_profile(cid, "", "!missing")
        return
    name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
    user_manager.save_profile(cid, name, c.get("username") if name else "!gone")

async def fill_names(retry: bool = False):
    """在后台补齐订阅者的名字。单个用户出错不影响其他人，失败的最后再试两轮。"""
    if names_job["running"]:
        return
    names_job.update(running=True, total=0, done=0, waiting=0)
    try:
        ids = user_manager.need_profile(retry=retry)
        names_job["total"] = len(ids)
        for round_no in range(3):
            again = []
            for cid in ids:
                try:
                    await read_name(cid)
                    names_job["done"] += 1
                except RetryAfter as e:
                    again.append(cid)
                    names_job["waiting"] = int(e.retry_after) + 1
                    logger.warning(f"读取名字被限流，等待 {names_job['waiting']} 秒")
                    await asyncio.sleep(names_job["waiting"])
                    names_job["waiting"] = 0
                except Exception as e:
                    again.append(cid)
                    logger.warning(f"读取 {cid} 的名字失败: {e!r}")
                await asyncio.sleep(0.15)
            if not again:
                break
            ids = again
            if round_no < 2:
                await asyncio.sleep(10)
        logger.info(f"名字读取结束：{names_job['done']} / {names_job['total']}")
    except Exception:
        logger.exception("读取名字出错")
    finally:
        names_job.update(running=False, waiting=0)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await group_admin_only(update, context):
        return
    chat_id = update.effective_chat.id
    if user_manager.is_subscribed(chat_id):
        remember_name(update.effective_chat)
        await update.effective_message.reply_text("✅ Cheers for jumpin’ on the MONOAUD Bot, mate! We’ll sling ya the latest promos as soon as they drop — stay tuned for the good stuff！")
    else:
        user_manager.add(chat_id)
        remember_name(update.effective_chat)
        await update.effective_message.reply_text("✅ Cheers for jumpin’ on the MONOAUD Bot, mate! We’ll sling ya the latest promos as soon as they drop — stay tuned for the good stuff！")

async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await group_admin_only(update, context):
        return
    chat_id = update.effective_chat.id
    if user_manager.is_subscribed(chat_id):
        user_manager.remove(chat_id)
        await update.effective_message.reply_text("✅ You’ve unsubscribed from the MONOAUD Bot. No worries, mate — you can rejoin anytime to catch our latest promos and offers!")
    else:
        await update.effective_message.reply_text("❌ G’day mate 👋 You haven’t joined the MONOAUD Bot yet! Subscribe now to get the latest promos, free chips, and hot offers straight to your Telegram. Don’t miss out!")

async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await group_admin_only(update, context):
        return
    await update.effective_message.reply_text("⏳ 正在发送测试消息...")
    # 只发给执行命令的人；群发请用后台的 Send Random Now
    await send_daily_message(only_chat_id=update.effective_chat.id)

# 提取一条消息中的 custom_emoji_id（支持回复别人的消息）
async def cmd_ce_ids(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message.reply_to_message or update.effective_message
    ents = getattr(msg, "entities", []) or getattr(msg, "caption_entities", []) or []
    ids = [getattr(e, "custom_emoji_id", None) for e in ents if getattr(e, "type", None) == "custom_emoji"]
    ids = [x for x in ids if x]
    if ids:
        await update.effective_message.reply_text(
            "custom_emoji_id:\n" + "\n".join(ids) +
            "\n\n后台文案可写成 <ce:ID> 或 ＜ce：ID＞ 发送这些自定义表情。"
        )
    else:
        await update.effective_message.reply_text("这条消息里没有 Telegram 自定义表情。")

# 自测：/ce_test <id>
async def cmd_ce_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("用法：/ce_test <custom_emoji_id>")
        return
    ceid = context.args[0].strip()
    html = f'测试 <tg-emoji emoji-id="{ceid}">🙂</tg-emoji> OK'
    await update.effective_message.reply_text(html, parse_mode="HTML")

# ---------------- Core sending ----------------
async def send_daily_message(only_chat_id: Optional[int] = None, kind: str = "schedule", wait: bool = True):
    group   = group_manager.random()
    image   = None
    message = None
    if group:
        message = group.get("message") or DEFAULT_MESSAGE_TEMPLATE.format(
            time=datetime.now(TZ).strftime("%H:%M")
        )
        if group.get("image"):
            candidate = os.path.join(MEDIA_DIR, group["image"])
            if os.path.exists(candidate):
                image = candidate
    if not message:
        message = DEFAULT_MESSAGE_TEMPLATE.format(time=datetime.now(TZ).strftime("%H:%M"))

    text, parse_mode = render_text_with_ce(message)

    photo = {"ref": image}      # 第一次上传后改用 file_id，不再重复上传

    async def send(uid: int):
        if not image:
            await telegram_app.bot.send_message(chat_id=uid, text=text, parse_mode=parse_mode)
            return
        if photo["ref"] == image:
            with open(image, "rb") as fp:
                m = await telegram_app.bot.send_photo(chat_id=uid, photo=fp, caption=text, parse_mode=parse_mode)
            if m.photo:
                photo["ref"] = m.photo[-1].file_id
        else:
            await telegram_app.bot.send_photo(chat_id=uid, photo=photo["ref"], caption=text, parse_mode=parse_mode)

    if only_chat_id is not None:        # /test：不进发送记录
        try:
            await send(only_chat_id)
        except TelegramError as e:
            logger.error(f"测试发送失败: {e}")
        return
    bid = broadcaster.create(kind=kind, snippet=message[:200])
    task = broadcaster.spawn(broadcaster.run(bid, user_manager.all_chat_ids(), send))
    if wait:
        await task

# ---------------- Auth helpers ----------------
def is_logged_in(request: Request) -> bool:
    return request.session.get("auth") == "ok"

def require_admin_header(x_admin_key: Optional[str]):
    # 没设 ADMIN_KEY 时一律拒绝（只能登录后台操作）
    if not ADMIN_KEY or not secrets.compare_digest((x_admin_key or "").encode(), ADMIN_KEY.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")

def require_admin_access(request: Request, x_admin_key: Optional[str]):
    if is_logged_in(request):
        return
    require_admin_header(x_admin_key)

# ---------------- Admin HTML（亮色 + 缩略图 + 在线编辑 + 保留换行） ----------------
ADMIN_HTML = r'''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>MONOAUD 群发后台</title>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Manrope:wght@500;700;800&display=swap"/>
  <style>
    :root{ --bg:#EEF2F1; --panel:#fff; --line:#D5DEDA; --edge:#C3CFCA; --field:#8FA099; --ink:#12211C; --muted:#4A5D55;
           --green:#0A6B50; --deep:#10332A; --tint:#DCEBE5; --sun:#FFC64D; --danger:#A8321B; }
    *{ box-sizing:border-box; }
    body{ margin:0; background:var(--bg); color:var(--ink); font:16px/1.6 Manrope,'Noto Sans SC','PingFang SC','Microsoft YaHei',system-ui,sans-serif; }
    h1,h2,p{ margin:0; } h1{ font-size:26px; line-height:1.3; } h2{ font-size:20px; line-height:1.3; }
    [hidden]{ display:none !important; }
    :focus-visible{ outline:3px solid #E09A00; outline-offset:2px; }
    button,input,textarea{ font:inherit; color:var(--ink); }
    button{ cursor:pointer; white-space:nowrap; min-height:44px; padding:0 14px; border:1px solid var(--edge); border-radius:10px; background:#fff; font-weight:500; }
    button:hover{ filter:brightness(.95); }
    button:disabled{ cursor:not-allowed; background:#DDE5E2 !important; color:var(--muted) !important; }
    .primary{ min-height:48px; padding:0 20px; border:0; background:var(--green); color:#fff; font-weight:700; }
    .primary.bad{ background:var(--danger); }
    .plain{ border:0; background:transparent; } .red{ color:var(--danger); }
    .muted{ color:var(--muted); } .small{ font-size:14px; }
    .card{ background:var(--panel); border:1px solid var(--line); border-radius:14px; }
    input[type=time],input[type=search],select,textarea{ display:block; width:100%; min-height:48px; padding:10px 14px; border:1px solid var(--field); border-radius:10px; background:#fff; }
    textarea{ resize:vertical; } input[type=time]{ min-height:56px; font-size:22px; font-weight:700; }
    .lab{ display:block; font-weight:500; margin-bottom:6px; }

    header{ background:#fff; border-bottom:1px solid var(--line); }
    .bar{ max-width:1280px; margin:0 auto; padding:12px 24px; display:flex; align-items:center; gap:32px; }
    .brand{ font-weight:800; font-size:18px; white-space:nowrap; } .bar form{ margin-left:auto; }
    nav{ display:flex; gap:4px; }
    nav a{ padding:9px 16px; border-radius:8px; color:#42544D; font-weight:500; text-decoration:none; text-align:center; }
    nav a[aria-current]{ background:var(--tint); color:#074A38; font-weight:700; }
    main{ max-width:1280px; margin:0 auto; padding:24px; }
    .panel{ display:flex; flex-direction:column; gap:28px; }
    .cols{ display:flex; flex-wrap:wrap; align-items:flex-start; gap:32px; }
    .wide{ flex:999 1 480px; min-width:0; } .side{ flex:1 1 360px; min-width:0; padding:24px; display:flex; flex-direction:column; gap:16px; }
    .stack{ display:flex; flex-direction:column; gap:16px; }
    .head{ display:flex; align-items:center; justify-content:space-between; gap:12px; }

    .band{ background:var(--deep); color:#fff; border-radius:16px; padding:28px 32px; display:flex; flex-wrap:wrap; align-items:center; gap:24px 48px; }
    .next{ font-size:60px; line-height:1.1; font-weight:800; letter-spacing:-.02em; color:var(--sun); }
    .soft{ color:#B9D0C7; font-size:15px; }
    .lineBox{ flex:1 1 280px; min-width:0; } .track{ position:relative; height:34px; }
    .track i{ position:absolute; display:block; }
    .rail,.past{ left:0; top:15px; height:4px; border-radius:2px; } .rail{ right:0; background:#2F5A4D; } .past{ background:#7FA797; }
    .dot{ top:9px; width:16px; height:16px; margin-left:-8px; border-radius:50%; border:3px solid var(--sun); background:var(--deep); } .dot.done{ background:var(--sun); }
    .now{ top:2px; width:2px; height:30px; background:#fff; }
    .axis{ display:flex; justify-content:space-between; color:#B9D0C7; font-size:13px; }
    .band .send{ min-height:48px; padding:0 24px; border:0; color:var(--deep); font-weight:700; }

    .msg{ padding:16px; display:flex; flex-wrap:wrap; gap:16px; } .msg.on{ border-color:var(--green); box-shadow:0 0 0 1px var(--green); }
    .msg img{ width:132px; height:100px; object-fit:cover; border-radius:8px; background:var(--bg); display:block; }
    .txt{ flex:1 1 220px; min-width:0; white-space:pre-wrap; overflow-wrap:anywhere; }
    .acts{ display:flex; gap:4px; align-self:flex-start; margin-left:auto; }
    .pick{ position:relative; display:inline-block; } .pick input{ position:absolute; opacity:0; width:1px; height:1px; }
    .pick span{ display:inline-flex; align-items:center; min-height:44px; padding:0 16px; border:1px solid var(--edge); border-radius:8px; font-weight:500; cursor:pointer; }
    .pick input:focus-visible + span{ outline:3px solid #E09A00; outline-offset:2px; }
    .chat{ background:#CFE0E6; border-radius:10px; padding:20px 16px; }
    .bubble{ max-width:300px; background:#fff; border-radius:14px 14px 14px 4px; overflow:hidden; }
    .bubble img{ display:block; width:100%; max-height:220px; object-fit:cover; } .bubble div{ padding:10px 14px; font-size:15px; white-space:pre-wrap; overflow-wrap:anywhere; }
    .row{ display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; }

    .chan{ padding:20px 24px; display:flex; flex-direction:column; gap:14px; } .off{ opacity:.65; }
    .chk{ display:flex; align-items:center; gap:10px; min-height:44px; cursor:pointer; overflow-wrap:anywhere; } .chk input{ width:20px; height:20px; flex:none; accent-color:var(--green); }
    .checks{ display:grid; grid-template-columns:repeat(auto-fill,minmax(200px,1fr)); gap:0 16px; }
    .tag{ display:inline-block; padding:2px 10px; border-radius:6px; font-size:14px; font-weight:500; background:#E3EAE7; color:#42544D; white-space:nowrap; }
    .tag.go{ background:var(--tint); color:#074A38; } .tag.warn{ background:#FCE9C2; color:#6B4500; } .tag.bad{ background:#F7DDD7; color:#8A2513; }
    .log{ padding:18px 24px; display:flex; flex-direction:column; gap:10px; } .log .what{ overflow-wrap:anywhere; }
    .nums{ display:flex; flex-wrap:wrap; gap:4px 24px; font-variant-numeric:tabular-nums; } .nums b{ font-size:20px; font-weight:800; }
    .num{ min-height:44px; padding:0 14px; font-weight:500; }
    #who{ max-width:760px; padding:0; overflow:hidden; } #who[open]{ display:flex; flex-direction:column; height:min(760px,calc(100vh - 48px)); height:min(760px,calc(100dvh - 48px)); }
    #who > *{ padding:0 24px; } #who .top{ padding-top:20px; } #who h2{ margin:0; }
    .tabs{ display:flex; gap:4px; margin-top:12px; } .tabs button{ flex:1; border:0; background:transparent; padding:0 6px; } .tabs button[aria-pressed=true]{ background:var(--tint); color:#074A38; font-weight:700; }
    .find{ display:flex; gap:8px; margin:12px 0; } .find input{ min-width:0; flex:1; }
    #whoList{ flex:1; min-height:0; overflow-y:auto; border-top:1px solid var(--line); border-bottom:1px solid var(--line); overscroll-behavior:contain; }
    .person{ display:flex; align-items:center; justify-content:space-between; gap:16px; padding:10px 0; border-bottom:1px solid #E3EAE7; } .person:last-child{ border-bottom:0; } .person > div{ min-width:0; } .person b{ display:block; overflow-wrap:anywhere; } .why{ text-align:right; flex:0 1 45%; }
    #who .foot{ padding-top:12px; padding-bottom:16px; }
    .meter{ height:6px; border-radius:3px; background:#DEE6E3; overflow:hidden; } .meter i{ display:block; height:100%; background:var(--green); }
    .slots{ padding:8px 24px; } .slot{ display:flex; align-items:center; gap:20px; padding:16px 0; } .slot + .slot{ border-top:1px solid #DEE6E3; }
    .slot b{ font-size:34px; line-height:1.2; font-weight:800; font-variant-numeric:tabular-nums; } .slot span{ flex:1; }
    .empty{ padding:28px 24px; }

    .scroll{ overflow-x:auto; } table{ width:100%; min-width:480px; border-collapse:separate; border-spacing:0; font-variant-numeric:tabular-nums; }
    th,td{ padding:12px 24px; text-align:left; border-bottom:1px solid #E3EAE7; } thead th{ font-size:14px; font-weight:500; color:var(--muted); }
    tbody th{ font-size:17px; font-weight:700; } tbody tr:last-child > *{ border-bottom:0; } th:last-child,td:last-child{ text-align:right; }

    .who{ display:block; overflow-wrap:anywhere; } .sub{ display:block; font-size:14px; font-weight:500; color:var(--muted); overflow-wrap:anywhere; } .sub a{ color:var(--green); }
    .pager{ display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px 24px; } .pager select{ width:auto; min-height:44px; padding:6px 10px; }
    dialog{ width:calc(100% - 40px); max-width:440px; border:0; border-radius:16px; padding:28px; color:var(--ink); }
    dialog::backdrop{ background:rgba(9,28,22,.6); } dialog h2{ font-size:22px; margin-bottom:12px; }
    .btns{ display:flex; justify-content:flex-end; gap:8px; margin-top:24px; } .btns button{ min-height:48px; padding:0 20px; }
    #toast{ position:fixed; left:50%; bottom:24px; transform:translateX(-50%); z-index:9; width:max-content; max-width:calc(100% - 32px); background:var(--ink); color:#fff; border-radius:10px; padding:8px 20px; display:flex; align-items:center; gap:8px; min-height:48px; }
    #toast button{ border:0; background:transparent; color:var(--sun); font-weight:700; }
    .onlyPhone{ display:none; }

    @media (max-width:720px){
      body{ padding-bottom:84px; } main{ padding:16px; } .bar{ padding:8px 16px; } .bar form button{ border:0; }
      nav{ position:fixed; left:0; right:0; bottom:0; z-index:5; background:#fff; border-top:1px solid var(--line); padding:8px 12px calc(12px + env(safe-area-inset-bottom)); }
      nav a{ flex:1; padding:11px 0; font-size:15px; }
      .chan,.log{ padding:16px; }
      .panel{ gap:20px; } .band{ padding:20px; gap:14px; } .band > *{ flex:1 1 100%; } .next{ font-size:52px; }
      .cols{ gap:20px; } .wide,.side{ flex:1 1 100%; } .side{ padding:20px 16px; }
      .msg img{ width:100%; height:150px; } .msg .pic{ width:100%; } .txt{ flex-basis:100%; }
      .onlyPhone{ display:inline-block; } h1{ font-size:22px; }
      dialog{ width:100%; max-width:100%; margin:auto 0 0; border-radius:20px 20px 0 0; padding:28px 20px 32px; }
      table{ min-width:0; } th,td{ padding:10px 6px 10px 12px; } tbody th{ font-size:15px; } td{ font-size:14px; } td button{ padding:0 8px; }
      #who{ padding:0; } #who[open]{ height:88vh; height:88dvh; } #who > *{ padding-left:16px; padding-right:16px; } .nums{ gap:8px; }
      .btns{ flex-direction:column-reverse; } #toast{ bottom:96px; }
    }
  </style>
</head>
<body>
  <header><div class="bar">
    <div class="brand">MONOAUD 群发后台</div>
    <nav aria-label="主导航"><a href="#groups">消息组</a><a href="#schedules">排程</a><a href="#chats">频道</a><a href="#logs">记录</a><a href="#users">用户</a></nav>
    <form action="/logout" method="post"><button class="plain">退出登录</button></form>
  </div></header>

  <main>
    <div class="panel" id="p-groups">
      <section class="band" aria-label="下一次发送">
        <div><div class="soft" id="nextDay">下一次发送</div><div class="next" id="nextTime">--:--</div><div id="nextIn"></div></div>
        <div class="lineBox"><div class="track" id="track" aria-hidden="true"></div>
          <div class="axis" aria-hidden="true"><span>0 时</span><span>6 时</span><span>12 时</span><span>18 时</span><span>24 时</span></div></div>
        <button class="send" id="sendBtn">立即群发</button>
      </section>
      <div class="cols">
        <section class="wide stack">
          <div class="head"><div><h1>消息组</h1><p class="muted" id="groupNote">正在读取…</p></div>
            <button class="primary onlyPhone" id="jumpBtn">新增</button></div>
          <div class="stack" id="groupList"></div>
        </section>
        <section class="side card" id="composer">
          <h2 id="formTitle">新增消息</h2>
          <div>
            <div class="head"><label class="lab" for="draft">文案</label><span class="small muted" id="count"></span></div>
            <textarea id="draft" rows="6" placeholder="输入要发送的内容"></textarea>
            <p class="small red" id="over" hidden></p>
          </div>
          <div class="row" id="imageRow">
            <label class="pick"><input type="file" id="image" accept="image/jpeg,image/png,image/webp"/><span id="imageLabel">添加图片（可选）</span></label>
            <button class="plain red" id="clearImage" hidden>移除图片</button>
            <span class="small muted">JPG、PNG、WEBP，10MB 以内</span>
          </div>
          <div><div class="lab">用户会看到</div>
            <div class="chat"><div class="bubble"><img id="pvImage" alt="图片预览" hidden/><div id="pvText"></div></div></div></div>
          <div class="row"><button class="primary" id="saveBtn" style="flex:1">加入消息组</button><button id="cancelBtn" style="min-height:48px" hidden>取消</button></div>
        </section>
      </div>
    </div>

    <div class="panel" id="p-schedules" hidden>
      <div><h1>每天的发送时间</h1><p class="muted" id="slotNote">正在读取…</p></div>
      <section class="band" aria-hidden="true"><div class="lineBox"><div class="track" id="track2"></div>
        <div class="axis"><span>0 时</span><span>6 时</span><span>12 时</span><span>18 时</span><span>24 时</span></div></div></section>
      <div class="cols">
        <section class="wide card slots" id="slotList" aria-label="发送时间列表"></section>
        <section class="side card">
          <h2>新增时间</h2>
          <div><label class="lab" for="time">时间</label><input type="time" id="time"/></div>
          <p class="muted" id="timeHint" role="status"></p>
          <button class="primary" id="addTime">加入排程</button>
        </section>
      </div>
    </div>

    <div class="panel" id="p-chats" hidden>
      <div><h1>频道与群组</h1><p class="muted" id="chatNote">正在读取…</p></div>
      <div class="cols">
        <div class="wide stack" id="channelList"></div>
        <div class="side" style="padding:0;gap:20px">
          <section class="card stack" style="padding:24px">
            <h2>连接新的</h2>
            <p><b>频道：</b>把 bot 设为管理员，它会自动出现在这里。</p>
            <p><b>群组：</b>把 bot 加进群，它会自动出现在这里。</p>
            <p class="muted">bot 早就在里面、但这里没显示？在频道发一帖，或在下面填写。</p>
            <div><label class="lab" for="ref">频道或群组</label><input type="search" id="ref" placeholder="@用户名 或 -100 开头的 ID"/></div>
            <button class="primary" id="addChat">连接</button>
          </section>
          <section class="card" style="padding:20px 24px"><h2 id="groupHead">群组</h2><div id="chatGroups"></div></section>
        </div>
      </div>
    </div>

    <div class="panel" id="p-logs" hidden>
      <div><h1>发送记录</h1><p class="muted">最近 50 次。送达表示 Telegram 已收下，不代表对方看过。</p></div>
      <div class="stack" id="logList"></div>
    </div>

    <div class="panel" id="p-users" hidden>
      <div class="row" style="align-items:flex-end;gap:16px 24px">
        <div style="flex:1 1 260px"><h1 id="userTitle">订阅用户</h1><p class="muted">每次群发都会发给这里的所有人。</p>
          <div class="row" id="namesRow" hidden><span class="small" id="namesInfo" role="status"></span><button id="namesBtn">重新读取名字</button></div></div>
        <div style="flex:0 1 300px"><label class="lab" for="q">查找用户</label><input type="search" id="q" placeholder="名字、@用户名或 Chat ID"/></div>
        <button id="csv" style="min-height:48px">导出 CSV</button>
      </div>
      <div class="card scroll"><table><thead><tr><th scope="col">用户</th><th scope="col" id="thTime">订阅时间</th><th scope="col">操作</th></tr></thead><tbody id="userRows"></tbody></table>
        <p class="empty muted" id="userEmpty" hidden></p></div>
      <div class="pager" id="pager">
        <span class="muted" id="pageInfo" role="status"></span>
        <label class="row" style="gap:8px">每页 <select id="pageSize"><option>20</option><option selected>50</option><option>100</option></select></label>
        <div class="row" style="flex-wrap:nowrap"><button id="prev">上一页</button><span id="pageNo" style="white-space:nowrap"></span><button id="next">下一页</button></div>
      </div>
    </div>
  </main>

  <dialog id="dlg" aria-labelledby="dlgTitle"><h2 id="dlgTitle"></h2><p class="muted" id="dlgBody"></p>
    <div class="btns"><button id="dlgNo">取消</button><button class="primary" id="dlgYes"></button></div></dialog>
  <dialog id="who" aria-labelledby="whoTitle">
    <div class="top"><div class="head"><div><h2 id="whoTitle">收件名单</h2><p class="small muted" id="whoSub"></p></div><button id="whoClose">关闭</button></div>
      <div class="tabs" id="whoTabs"></div>
      <div class="find"><input type="search" id="whoQ" aria-label="查找用户" placeholder="名字、@用户名或 Chat ID"/><button id="whoCsv" style="min-height:48px">导出 CSV</button></div></div>
    <div id="whoList"></div>
    <div class="foot"><div class="pager"><span class="small muted" id="whoInfo" role="status"></span>
      <div class="row" style="flex-wrap:nowrap"><button id="whoPrev">上一页</button><span id="whoNo" style="white-space:nowrap"></span><button id="whoNext">下一页</button></div></div></div>
  </dialog>
  <div id="toast" role="status" hidden></div>

<script>
  const TZ = %TZ%;
  const TZ_NAME = TZ === 'Asia/Kuala_Lumpur' ? '吉隆坡' : TZ;
  const $ = (id) => document.getElementById(id);
  // 一律用 textContent 建立元素，避免把文案当成 HTML
  const el = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props || {}); n.append(...kids); return n; };
  const pad = (n) => String(n).padStart(2, '0');
  const hhmm = (s) => pad(s.hour) + ':' + pad(s.minute);
  const mins = (s) => s.hour * 60 + s.minute;
  let groups = [], slots = [], users = null, editing = null, imageFile = null, imageUrl = '', busy = false;

  // ---- 通用 ----
  let toastTimer;
  function toast(text, label, action) {
    clearTimeout(toastTimer); const t = $('toast'); t.replaceChildren(el('span', { textContent: text }));
    if (label) t.append(el('button', { textContent: label, onclick: () => { t.hidden = true; action(); } }));
    t.hidden = false; toastTimer = setTimeout(() => { t.hidden = true; }, label ? 7000 : 3500);
  }
  async function api(path, opt) {
    const r = await fetch(path, opt);
    if (r.status === 401) { location.href = '/login'; throw new Error('登录已过期'); }
    if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(typeof e.detail === 'string' ? e.detail : '操作失败，请重试'); }
    return r.json();
  }
  const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const guard = (fn) => async (...a) => { try { await fn(...a); } catch (e) { toast(e instanceof TypeError ? '连不上服务器，请重试' : e.message); } };
  function ask(title, body, label, bad) {
    return new Promise((done) => {
      const d = $('dlg'); $('dlgTitle').textContent = title; $('dlgBody').textContent = body;
      $('dlgYes').textContent = label; $('dlgYes').className = bad ? 'primary bad' : 'primary';
      $('dlgYes').onclick = () => d.close('yes'); $('dlgNo').onclick = () => d.close('');
      d.returnValue = ''; d.onclose = () => done(d.returnValue === 'yes'); d.showModal(); $('dlgNo').focus();
    });
  }
  function nowMins() {
    const p = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date()).split(':');
    return +p[0] * 60 + +p[1];
  }

  // ---- 切换页面 ----
  const PAGES = ['groups', 'schedules', 'chats', 'logs', 'users'];
  const current = () => PAGES.find((x) => '#' + x === location.hash) || 'groups';
  function route() {
    const name = current();
    for (const x of PAGES) $('p-' + x).hidden = x !== name;
    document.querySelectorAll('nav a').forEach((a) => a.hash === '#' + name ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current'));
    window.scrollTo(0, 0);
    if (name === 'groups') { loadGroups(); loadSlots(); }
    if (name === 'schedules') loadSlots();
    if (name === 'chats') loadChats();
    if (name === 'logs') loadLogs();
    if (name === 'users') loadUsers();
  }

  // ---- 时间轴 ----
  function drawTime() {
    const now = nowMins(), at = (m) => (m / 14.4) + '%';
    for (const id of ['track', 'track2']) {
      const put = (cls, css) => { const i = el('i', { className: cls }); Object.assign(i.style, css); return i; };
      $(id).replaceChildren(put('rail', {}), put('past', { width: at(now) }),
        ...slots.map((s) => put(mins(s) <= now ? 'dot done' : 'dot', { left: at(mins(s)) })), put('now', { left: at(now) }));
    }
    const today = slots.find((s) => mins(s) > now), next = today || slots[0];
    if (!next) { $('nextDay').textContent = '没有排程'; $('nextTime').textContent = '--:--'; $('nextIn').textContent = '目前不会自动发送'; return; }
    const wait = mins(next) - now + (today ? 0 : 1440);
    $('nextDay').textContent = '下一次发送 · ' + (today ? '今天' : '明天'); $('nextTime').textContent = hhmm(next);
    $('nextIn').textContent = '还有 ' + (wait >= 60 ? Math.floor(wait / 60) + ' 小时 ' : '') + (wait % 60) + ' 分钟（' + TZ_NAME + '时间）';
  }

  // ---- 消息组 ----
  // 自定义表情 <ce:ID> 发送后是一个表情，预览和计数都按表情算
  const shown = (s) => s.trim().replace(/[<＜]\s*ce\s*[:：]\s*\d+\s*[>＞]/gi, '🙂');
  const mediaUrl = (name) => '/media/' + encodeURIComponent(name);
  const loadGroups = guard(async () => { groups = await api('/api/groups'); drawGroups(); drawForm(); });
  function drawGroups() {
    $('groupNote').textContent = groups.length ? '共 ' + groups.length + ' 组。每次发送会随机抽一组，发给所有订阅用户。' : '还没有消息组。到点时会发送默认提醒，建议先新增一组。';
    $('groupList').replaceChildren(...groups.map((g, i) => {
      const card = el('article', { className: 'card msg' + (editing && editing.i === i ? ' on' : '') });
      if (g.image) card.append(el('a', { className: 'pic', href: mediaUrl(g.image), target: '_blank' }, el('img', { src: mediaUrl(g.image), alt: '消息配图', loading: 'lazy' })));
      card.append(el('div', { className: 'txt', textContent: g.message || '（没有文案，会发送默认提醒）' }),
        el('div', { className: 'acts' }, el('button', { textContent: '编辑', onclick: () => startEdit(i) }), el('button', { className: 'plain red', textContent: '删除', onclick: () => delGroup(i) })));
      return card;
    }));
  }
  function drawForm() {
    const text = shown($('draft').value), hasImage = editing ? !!editing.g.image : !!imageFile, limit = hasImage ? 1024 : 4096, over = text.length > limit;
    $('formTitle').textContent = editing ? '编辑消息' : '新增消息'; $('imageRow').hidden = !!editing; $('cancelBtn').hidden = !editing;
    $('count').textContent = text.length + ' / ' + limit; $('count').className = over ? 'small red' : 'small muted';
    $('over').hidden = !over; $('over').textContent = '超出 Telegram 上限，请删减。' + (hasImage ? '带图片时最多 1024 字。' : '');
    $('imageLabel').textContent = imageFile ? '更换图片' : '添加图片（可选）'; $('clearImage').hidden = !imageFile;
    const src = editing ? (editing.g.image ? mediaUrl(editing.g.image) : '') : imageUrl;
    $('pvImage').hidden = !src; if (src) $('pvImage').src = src; else $('pvImage').removeAttribute('src');
    $('pvText').textContent = text || '文案会显示在这里，换行也会保留。'; $('pvText').className = text ? '' : 'muted';
    $('saveBtn').textContent = busy ? '正在保存…' : editing ? '保存修改' : '加入消息组'; $('saveBtn').disabled = busy || over || !text;
  }
  function setImage(f) { if (imageUrl) URL.revokeObjectURL(imageUrl); imageFile = f; imageUrl = f ? URL.createObjectURL(f) : ''; if (!f) $('image').value = ''; }
  function resetForm() { editing = null; $('draft').value = ''; setImage(null); drawGroups(); drawForm(); }
  async function startEdit(i) {
    const dirty = $('draft').value.trim() && $('draft').value !== (editing ? editing.g.message : '');
    if (dirty && !await ask('放弃还没保存的内容？', '右侧正在编辑的文案会被替换。', '放弃并继续', true)) return;
    setImage(null); editing = { i, g: groups[i] }; $('draft').value = groups[i].message || ''; drawGroups(); drawForm();
    $('composer').scrollIntoView({ block: 'nearest' }); $('draft').focus();
  }
  // 接口按序号操作：动手前确认该序号仍是同一组，避免两人同时操作时改错
  async function same(i, g) {
    const fresh = await api('/api/groups'), f = fresh[i];
    if (f && f.message === g.message && f.image === g.image) return;
    groups = fresh; if (editing) editing = null; drawGroups(); drawForm();
    throw new Error('消息组刚被别人改过，已刷新，请重新操作');
  }
  const delGroup = guard(async (i) => {
    const g = groups[i];
    if (!await ask('删除这组消息？', '「' + (g.message || '').split('\n')[0].slice(0, 30) + '」会从随机池中移除，无法恢复。', '删除', true)) return;
    await same(i, g); await api('/api/groups/' + i, { method: 'DELETE' });
    if (editing) resetForm(); toast('已删除'); await loadGroups();
  });
  const saveGroup = guard(async () => {
    if ($('saveBtn').disabled) return;
    busy = true; drawForm(); const wasEdit = !!editing;
    try {
      if (editing) { await same(editing.i, editing.g); await api('/api/groups/' + editing.i, json('PATCH', { message: $('draft').value })); }
      else { const fd = new FormData(); fd.append('message', $('draft').value.trim()); if (imageFile) fd.append('file', imageFile); await api('/api/groups', { method: 'POST', body: fd }); }
      resetForm(); toast(wasEdit ? '已保存' : '已加入消息组'); await loadGroups();
    } finally { busy = false; drawForm(); }
  });
  const sendNow = guard(async () => {
    const b = $('sendBtn'); if (b.disabled) return;
    const list = await api('/api/users'); groups = await api('/api/groups'); drawGroups();
    if (!list.length) { toast('还没有订阅用户，没有可发送的对象'); return; }
    if (!await ask('现在发给全部 ' + list.length + ' 位用户？', (groups.length ? '会从 ' + groups.length + ' 组消息里随机抽一组' : '目前没有消息组，会发送默认提醒') + '，马上发出。发出后无法撤回。', '确认群发')) return;
    b.disabled = true; b.textContent = '发送中…';
    try { const r = await fetch('/api/send-now', { method: 'POST' }); if (r.status === 401) { location.href = '/login'; return; } if (!r.ok) throw 0; toast('已开始群发', '查看进度', () => { location.hash = '#logs'; }); }
    catch (e) { toast('没有收到结果，消息可能仍在发送。请先看发送记录，不要马上重发'); }
    finally { b.disabled = false; b.textContent = '立即群发'; }
  });

  // ---- 排程 ----
  const loadSlots = guard(async () => {
    slots = (await api('/api/schedules')).map((s) => ({ hour: +s.hour, minute: +s.minute })).sort((a, b) => mins(a) - mins(b)); drawSlots(); drawTime();
  });
  const part = (h) => h < 5 ? '凌晨' : h < 11 ? '早上' : h < 13 ? '中午' : h < 18 ? '下午' : '晚上';
  function drawSlots() {
    $('slotNote').textContent = '每天 ' + slots.length + ' 次，按' + TZ_NAME + '时间。改动会马上生效。';
    $('slotList').replaceChildren(...(slots.length ? slots.map((s) => {
      const b = el('button', { className: 'plain red', textContent: '删除', onclick: () => delSlot(s) }); b.setAttribute('aria-label', '删除 ' + hhmm(s));
      return el('div', { className: 'slot' }, el('b', { textContent: hhmm(s) }), el('span', { className: 'muted', textContent: part(s.hour) }), b);
    }) : [el('p', { className: 'muted', style: 'padding:20px 0', textContent: '没有排程，目前不会自动发送。请新增一个时间。' })]));
    drawHint();
  }
  const picked = () => { const m = /^(\d\d):(\d\d)/.exec($('time').value); return m ? { hour: +m[1], minute: +m[2] } : null; };
  function drawHint() {
    const t = picked(), dup = t && slots.some((s) => mins(s) === mins(t));
    const near = t && slots.find((s) => { const d = Math.abs(mins(s) - mins(t)); return Math.min(d, 1440 - d) < 60; });
    $('timeHint').textContent = !t ? '选择一个时间' : dup ? '这个时间已经在排程里' : near ? '离 ' + hhmm(near) + ' 不到一小时，用户可能觉得太频繁' : '每天 ' + hhmm(t) + ' 会多发送一次';
    $('timeHint').className = dup ? 'red' : 'muted'; $('addTime').disabled = !t || dup;
  }
  const addSlot = guard(async (s) => { await api('/api/schedules', json('POST', s)); $('time').value = ''; toast('已加入 ' + hhmm(s)); await loadSlots(); });
  const delSlot = guard(async (s) => { await api('/api/schedules/' + s.hour + '/' + s.minute, { method: 'DELETE' }); toast('已删除 ' + hhmm(s), '撤销', () => addSlot(s)); await loadSlots(); });

  // ---- 频道与群组 ----
  let chats = [], subs = 0;
  const loadChats = guard(async () => { const d = await api('/api/chats'); chats = d.chats; subs = d.users; drawChats(d.delay); });
  const setChat = guard(async (c, change) => {
    try { await api('/api/chats/' + c.id, json('PATCH', change)); toast('已保存，对之后的新帖子生效'); } finally { await loadChats(); }
  });
  const check = (text, on, change) => el('label', { className: 'chk' }, el('input', { type: 'checkbox', checked: on, onchange: (e) => change(e.target.checked) }), el('span', { textContent: text }));
  const leaveBtn = (c) => { const b = el('button', { className: 'plain red', textContent: '移除', onclick: () => leaveChat(c) }); b.setAttribute('aria-label', '移除 ' + c.title); return b; };
  function drawChats(delay) {
    const chans = chats.filter((c) => c.kind === 'channel'), grps = chats.filter((c) => c.kind === 'group');
    $('chatNote').textContent = '在频道发帖后，bot 会等 ' + delay + ' 秒再自动转发。这段时间内可以改帖、删帖，或在「记录」里取消。';
    $('channelList').replaceChildren(...(chans.length ? chans.map((c) => {
      const live = c.to_users || c.targets.length;
      const card = el('article', { className: 'card chan' + (c.active ? '' : ' off') },
        el('div', { className: 'head' }, el('div', {}, el('h2', { textContent: c.title }), el('span', { className: 'tag ' + (!c.active ? 'bad' : live ? 'go' : ''), textContent: !c.active ? 'bot 已不在频道里' : live ? '自动转发中' : '未开启转发' })), leaveBtn(c)),
        check('转给全部个人订阅者（' + subs + ' 位）', c.to_users, (on) => setChat(c, { to_users: on })));
      const box = el('div', {}, el('div', { className: 'lab', textContent: '转给这些群组' }));
      if (grps.length) {
        const all = grps.every((g) => c.targets.includes(g.id));
        const list = el('div', { className: 'checks' });
        if (grps.length > 1) list.append(check('全部群组', all, (on) => setChat(c, { targets: on ? grps.map((g) => g.id) : [] })));
        list.append(...grps.map((g) => check(g.title + (g.active ? '' : '（bot 已不在群里）'), c.targets.includes(g.id), (on) => setChat(c, { targets: on ? [...c.targets, g.id] : c.targets.filter((x) => x !== g.id) }))));
        box.append(list);
      } else box.append(el('p', { className: 'muted', textContent: '还没有群组。把 bot 加进群后会显示在这里。' }));
      const sel = el('select', { id: 'mode' + c.id, onchange: (e) => setChat(c, { mode: e.target.value }) }, el('option', { value: 'forward', textContent: '显示来自哪个频道（浏览数会一起计算）' }), el('option', { value: 'copy', textContent: '隐藏来源，像 bot 自己发的（不计浏览数）' }));
      sel.value = c.mode;
      card.append(box, el('div', {}, el('label', { className: 'lab', htmlFor: 'mode' + c.id, textContent: '转发方式' }), sel));
      return card;
    }) : [el('div', { className: 'card empty muted', textContent: '还没有连接频道。把 bot 设为频道管理员，就会出现在这里。' })]));
    $('groupHead').textContent = '群组（' + grps.length + '）';
    $('chatGroups').replaceChildren(...(grps.length ? grps.map((g) => el('div', { className: 'head' + (g.active ? '' : ' off') }, el('span', { textContent: g.title + (g.active ? '' : '（bot 已不在群里）'), style: 'overflow-wrap:anywhere' }), leaveBtn(g))) : [el('p', { className: 'muted', style: 'padding-top:8px', textContent: '还没有群组' })]));
  }
  const leaveChat = guard(async (c) => {
    if (!await ask('移除「' + c.title + '」？', 'bot 会退出这个' + (c.kind === 'channel' ? '频道' : '群组') + '，不再收发消息。要恢复，需重新把 bot 加进去。', '移除并退出', true)) return;
    await api('/api/chats/' + c.id, { method: 'DELETE' }); toast('已移除'); await loadChats();
  });
  const addChat = guard(async () => {
    const ref = $('ref').value.trim(); if (!ref) { $('ref').focus(); return; }
    const r = await api('/api/chats', json('POST', { ref })); $('ref').value = ''; toast('已连接 ' + r.title); await loadChats();
  });

  // ---- 发送记录 ----
  let logTimer;
  const STATUS = { pending: ['等待发送', 'warn'], sending: ['发送中', 'go'], done: ['已完成', 'go'], stopped: ['已停止', ''], interrupted: ['中断', 'bad'], failed: ['失败', 'bad'], skipped: ['没有转发', ''] };
  const when = (iso) => new Intl.DateTimeFormat('zh-CN', { timeZone: TZ, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(iso));
  const loadLogs = guard(async () => {
    clearTimeout(logTimer); const rows = await api('/api/broadcasts');
    if (current() !== 'logs') return;
    $('logList').replaceChildren(...(rows.length ? rows.map((r) => {
      const [label, tone] = STATUS[r.status] || [r.status, ''], busy = r.status === 'pending' || r.status === 'sending';
      const from = r.kind === 'channel' ? '频道：' + r.source : r.kind === 'manual' ? '手动群发' : '定时发送';
      const head = el('div', { className: 'head' }, el('div', { className: 'row' }, el('span', { className: 'tag ' + tone, textContent: label }), el('span', { className: 'muted', textContent: when(r.created_at) + ' · ' + from })));
      if (busy) head.append(el('button', { className: 'plain red', textContent: r.status === 'pending' ? '取消' : '停止', onclick: () => stopLog(r) }));
      const card = el('article', { className: 'card log' }, head, el('div', { className: 'what', textContent: r.snippet }));
      if (r.total) {
        const num = (n, t, k) => r.details ? el('button', { className: 'num', title: '查看名单', onclick: () => openWho(r, k) }, el('b', { textContent: n }), ' ' + t) : el('span', {}, el('b', { textContent: n }), ' ' + t), bar = el('i'); bar.style.width = ((r.sent + r.blocked + r.failed) / r.total * 100) + '%';
        if (r.status === 'sending') card.append(el('div', { className: 'meter' }, bar));
        card.append(el('div', { className: 'nums' }, num(r.sent + ' / ' + r.total, '送达', 'sent'), num(r.blocked, '已拉黑或移除 bot', 'blocked'), num(r.failed, '失败', 'failed')));
        card.append(el('p', { className: 'small muted', textContent: r.details ? '点数字可以查看名单' : r.status === 'sending' ? '名单稍后可以查看' : '这次发送没有记录名单' }));
      }
      if (r.note) card.append(el('p', { className: 'small muted', textContent: r.note }));
      return card;
    }) : [el('div', { className: 'card empty muted', textContent: '还没有记录。下一次群发后会显示在这里。' })]));
    if (rows.some((r) => r.status === 'pending' || r.status === 'sending')) logTimer = setTimeout(loadLogs, 3000);
  });
  const stopLog = guard(async (r) => {
    if (r.status === 'sending' && !await ask('停止这次发送？', '已经发出的无法撤回，还没发的用户不会再收到。', '停止发送', true)) return;
    try { await api('/api/broadcasts/' + r.id + '/stop', { method: 'POST' }); toast('已停止'); } finally { await loadLogs(); }
  });

  // ---- 收件名单弹窗 ----
  let who = null;     // { r, list, tab, page }
  const GROUPS = { sent: '送达', blocked: '拉黑或移除', failed: '失败' };
  const openWho = guard(async (r, tab) => {
    who = { r, list: await api('/api/broadcasts/' + r.id + '/results'), tab, page: 1 };
    $('whoQ').value = ''; $('whoSub').textContent = when(r.created_at) + ' · ' + (r.kind === 'channel' ? '频道：' + r.source : r.kind === 'manual' ? '手动群发' : '定时发送');
    drawWho(); $('who').showModal(); $('whoClose').focus();
  });
  // 拼名字、@用户名和 Chat ID，用户页也共用
  function idLine(u) {
    const sub = el('span', { className: 'sub' });
    if (/^\w+$/.test(u.username)) sub.append(el('a', { href: 'https://t.me/' + u.username, target: '_blank', rel: 'noopener', textContent: '@' + u.username }), ' · ');
    sub.append(String(u.chat_id)); return sub;
  }
  const matches = (u, q) => !q || String(u.chat_id).includes(q) || u.name.toLowerCase().includes(q) || u.username.toLowerCase().includes(q);
  const clean = (id) => $(id).value.trim().toLowerCase().replace(/^@/, '');
  function drawWho() {
    const q = clean('whoQ'), rows = who.list.filter((u) => u.result === who.tab && matches(u, q)), size = 50, pages = Math.max(1, Math.ceil(rows.length / size));
    who.page = Math.min(Math.max(1, who.page), pages); const from = (who.page - 1) * size;
    $('whoTabs').replaceChildren(...Object.entries(GROUPS).map(([k, label]) => {
      const b = el('button', { textContent: label + ' ' + who.list.filter((u) => u.result === k).length, onclick: () => { who.tab = k; who.page = 1; drawWho(); $('whoTabs').querySelector('[aria-pressed=true]').focus(); } });
      b.setAttribute('aria-pressed', k === who.tab); return b;
    }));
    $('whoList').replaceChildren(...(rows.length ? rows.slice(from, from + size).map((u) => {
      const p = el('div', { className: 'person' }, el('div', {}, el('b', { textContent: u.name || '（暂无名字）' }), idLine(u)));
      if (u.reason) p.append(el('span', { className: 'small muted why', textContent: u.reason }));
      return p;
    }) : [el('p', { className: 'muted', style: 'padding:24px 0', textContent: q ? '没有符合的用户' : '这一项没有人' })]));
    $('whoList').scrollTop = 0;
    $('whoInfo').textContent = '共 ' + rows.length + ' 位'; $('whoNo').textContent = who.page + ' / ' + pages;
    $('whoPrev').disabled = who.page <= 1; $('whoNext').disabled = who.page >= pages;
  }
  const saveCsv = (name, rows) => {
    const url = URL.createObjectURL(new Blob(['\ufeff' + rows.map((r) => r.map((x) => '"' + String(x).replaceAll('"', '""') + '"').join(',')).join('\n')], { type: 'text/csv;charset=utf-8' }));
    el('a', { href: url, download: name }).click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const safe = (s) => /^[=+\-@\t\r]/.test(s) ? "'" + s : s;    // 防止名字被 Excel 当成公式执行
  const whoCsv = () => saveCsv('broadcast_' + who.r.id + '.csv', [['chat_id', 'name', 'username', 'result', 'reason'], ...who.list.map((u) => [u.chat_id, safe(u.name), u.username, GROUPS[u.result], safe(u.reason)])]);

  // ---- 用户 ----
  const local = (u) => u.created_at_local ? u.created_at_local.slice(0, 16).replace('T', ' ') : '';
  let namesTimer;
  const loadUsers = guard(async () => {
    clearTimeout(namesTimer);
    const [list, job] = await Promise.all([api('/api/users'), api('/api/names')]); users = list; drawUsers();
    const count = (k) => users.filter((u) => u.name_state === k).length, todo = count('todo'), missing = count('missing'), gone = count('gone');
    $('namesRow').hidden = !job.running && !(todo + missing + gone); $('namesBtn').hidden = job.running;
    $('namesInfo').textContent = job.running
      ? '正在读取名字：' + job.done + ' / ' + job.total + (job.waiting ? '（Telegram 限速，等待 ' + job.waiting + ' 秒后继续）' : '，会自动更新')
      : [todo && todo + ' 位还没读取', missing && missing + ' 位 Telegram 找不到', gone && gone + ' 位账号已注销'].filter(Boolean).join('，');
    if (job.running && current() === 'users') namesTimer = setTimeout(loadUsers, 5000);
  });
  const refreshNames = guard(async () => { await api('/api/names', { method: 'POST' }); await loadUsers(); });
  let page = 1;
  const nameOf = (u) => u.name || { gone: '账号已注销', missing: 'Telegram 找不到此用户' }[u.name_state] || '等待读取名字';
  function drawUsers() {
    if (!users) return;
    const q = clean('q'), size = +$('pageSize').value;
    const rows = users.filter((u) => matches(u, q));
    const pages = Math.max(1, Math.ceil(rows.length / size)); page = Math.min(Math.max(1, page), pages);
    const from = (page - 1) * size, shownRows = rows.slice(from, from + size);
    $('userTitle').textContent = users.length + ' 位订阅用户'; $('thTime').textContent = '订阅时间（' + TZ_NAME + '）';
    $('userEmpty').hidden = !!rows.length; $('userEmpty').textContent = users.length ? '没有符合的用户，换个名字或更短的数字试试。' : '还没有人订阅。用户向 bot 发送 /start 后会出现在这里。';
    $('pager').hidden = !rows.length;
    $('pageInfo').textContent = '第 ' + (from + 1) + ' 到 ' + (from + shownRows.length) + ' 位，共 ' + rows.length + ' 位' + (q ? '符合' : '');
    $('pageNo').textContent = page + ' / ' + pages; $('prev').disabled = page <= 1; $('next').disabled = page >= pages;
    $('userRows').replaceChildren(...shownRows.map((u) => {
      const b = el('button', { className: 'plain red', textContent: '移除', onclick: () => delUser(u) }); b.setAttribute('aria-label', '移除 ' + (u.name || u.chat_id));
      return el('tr', {}, el('th', { scope: 'row' }, el('span', { className: 'who' + (u.name ? '' : ' muted'), textContent: nameOf(u) }), idLine(u)), el('td', { textContent: local(u) || '未知' }), el('td', {}, b));
    }));
  }
  const turn = (n) => { page += n; drawUsers(); $('userTitle').scrollIntoView({ block: 'center' }); };
  const delUser = guard(async (u) => {
    if (!await ask('移除「' + (u.name || u.chat_id) + '」？', '对方将不再收到群发。除非他自己重新发送 /start，否则无法加回。', '移除用户', true)) return;
    await api('/api/users/' + u.chat_id, { method: 'DELETE' }); toast('已移除'); await loadUsers();
  });
  function exportCsv() {
    if (!users) return;
    const rows = [['chat_id', 'created_at_utc', 'created_at_local(short)', 'tz', 'name', 'username'], ...users.map((u) => [u.chat_id, u.created_at || '', local(u), u.tz || '', safe(u.name), u.username])];
    saveCsv('subscribed_users.csv', rows);
  }

  // ---- 绑定 ----
  $('draft').oninput = drawForm; $('saveBtn').onclick = saveGroup; $('cancelBtn').onclick = resetForm; $('sendBtn').onclick = sendNow;
  $('image').onchange = (e) => { const f = e.target.files[0]; if (!f) return; if (f.size > 10 * 1024 * 1024) { toast('图片超过 10MB'); e.target.value = ''; return; } setImage(f); drawForm(); };
  $('clearImage').onclick = () => { setImage(null); drawForm(); };
  $('jumpBtn').onclick = () => { if (editing) resetForm(); $('composer').scrollIntoView(); $('draft').focus({ preventScroll: true }); };
  $('time').oninput = drawHint; $('addTime').onclick = () => { const t = picked(); if (t) addSlot(t); };
  $('q').oninput = $('pageSize').onchange = () => { page = 1; drawUsers(); }; $('prev').onclick = () => turn(-1); $('next').onclick = () => turn(1); $('csv').onclick = exportCsv; $('whoClose').onclick = () => $('who').close(); $('whoQ').oninput = () => { who.page = 1; drawWho(); }; $('whoCsv').onclick = whoCsv;
  $('whoPrev').onclick = () => { who.page--; drawWho(); }; $('whoNext').onclick = () => { who.page++; drawWho(); }; $('who').onclick = (e) => { if (e.target === $('who')) $('who').close(); };
  $('namesBtn').onclick = refreshNames; $('addChat').onclick = addChat;
  window.addEventListener('hashchange', route); setInterval(drawTime, 30000);
  drawForm(); route();
</script>
</body>
</html>
'''

LOGIN_HTML = r'''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>登录 · MONOAUD 群发后台</title>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Manrope:wght@500;700;800&display=swap"/>
  <style>
    *{ box-sizing:border-box; }
    body{ margin:0; min-height:100vh; padding:24px; display:flex; align-items:center; justify-content:center; background:#10332A; color:#12211C; font:16px/1.6 Manrope,'Noto Sans SC','PingFang SC','Microsoft YaHei',system-ui,sans-serif; }
    svg{ position:fixed; inset:0; width:100%; height:100%; }
    form{ position:relative; width:100%; max-width:400px; background:#fff; border-radius:18px; padding:36px 32px; }
    h1{ margin:0; font-size:26px; line-height:1.3; font-weight:800; } p{ margin:4px 0 0; color:#4A5D55; }
    label{ display:block; font-weight:500; margin:18px 0 6px; }
    input,button{ display:block; width:100%; min-height:48px; padding:0 14px; border:1px solid #8FA099; border-radius:10px; background:#fff; font:inherit; color:#12211C; }
    button{ margin-top:22px; border:0; background:#0A6B50; color:#fff; font-weight:700; cursor:pointer; } button:hover{ filter:brightness(.95); }
    :focus-visible{ outline:3px solid #E09A00; outline-offset:2px; }
    .err{ color:#A8321B; margin-top:14px; } .err:empty{ display:none; }
  </style>
</head>
<body>
  <svg aria-hidden="true" viewBox="0 0 1360 860" preserveAspectRatio="xMidYMax slice"><circle cx="680" cy="640" r="430" fill="#FFC64D"/><path d="M0 640 L250 540 L470 640 L760 500 L1040 630 L1360 520 V860 H0Z" fill="#0A6B50"/><path d="M0 760 L380 670 L820 780 L1360 680 V860 H0Z" fill="#0B2821"/></svg>
  <form method="post" action="/login">
    <h1>MONOAUD 群发后台</h1>
    <p>用管理员账号登录</p>
    <div class="err" role="alert">%ERR%</div>
    <label for="u">用户名</label><input id="u" name="username" autocomplete="username" required />
    <label for="p">密码</label><input id="p" name="password" type="password" autocomplete="current-password" required />
    <button>登录</button>
  </form>
</body>
</html>
'''

# ---------------- Lifespan ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    try:
        if os.path.exists(USER_FILE):
            with SessionLocal() as db:
                count = db.scalar(select(func.count()).select_from(User))
                if not count:
                    with open(USER_FILE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, list):
                            for cid in data:
                                try:
                                    db.add(User(chat_id=int(cid)))
                                except Exception:
                                    pass
                            db.commit()
                            logger.info(f"🔁 已迁移 {len(data)} 个用户到数据库")
    except Exception as e:
        logger.error(f"用户迁移失败: {e}")

    global telegram_app
    telegram_app = ApplicationBuilder().token(BOT_TOKEN).build()
    telegram_app.add_handler(CommandHandler("start", cmd_start))
    telegram_app.add_handler(CommandHandler("stop", cmd_stop))
    telegram_app.add_handler(CommandHandler("test", cmd_test))
    telegram_app.add_handler(CommandHandler("ce_ids", cmd_ce_ids))
    telegram_app.add_handler(CommandHandler("ce_test", cmd_ce_test))
    telegram_app.add_handler(ChatMemberHandler(on_bot_membership, ChatMemberHandler.MY_CHAT_MEMBER))
    telegram_app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & ~filters.StatusUpdate.ALL, on_channel_post))
    telegram_app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_group_migrated))
    broadcaster.bot = telegram_app.bot

    if not scheduler.running:
        scheduler.start()
    for job in scheduler.get_jobs():
        job.remove()
    for s in schedule_manager.list():
        scheduler.add_job(send_daily_message, "cron",
                          hour=int(s.get("hour", 9)),
                          minute=int(s.get("minute", 0)))
        logger.info(f"⏰ 已添加计划任务: {int(s.get('hour', 9)):02d}:{int(s.get('minute', 0)):02d}")

    async def run_bot():
        try:
            await telegram_app.initialize()
            await telegram_app.start()
            broadcaster.resume()
            await telegram_app.updater.start_polling(
                allowed_updates=["message", "edited_message", "channel_post", "my_chat_member"])
        except Exception:
            logger.exception("❌ Bot 启动失败，请检查 BOT_TOKEN 和网络")
            return
        # 以前在群里用 /start 订阅过的群组，补登记到「频道与群组」
        with SessionLocal() as db:
            known = set(db.scalars(select(LinkedChat.chat_id)))
        for cid in user_manager.all_chat_ids():
            if cid < 0 and cid not in known:
                try:
                    broadcaster.see_chat(await telegram_app.bot.get_chat(cid))
                except TelegramError as e:
                    logger.warning(f"读取群组 {cid} 失败: {e}")
        await fill_names()
    broadcaster.spawn(run_bot())
    logger.info("✅ Startup complete: admin + bot running")

    yield

    try: scheduler.shutdown(wait=False)
    except Exception: pass
    if telegram_app:
        try:
            if telegram_app.updater.running:
                await telegram_app.updater.stop()
            await telegram_app.stop()
            await telegram_app.shutdown()
        except Exception as e:
            logger.warning(f"关闭 bot 时出错: {e}")

# ---------------- App & Routes ----------------
app = FastAPI(title="Daily Sender Admin", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, session_cookie="admin_session", same_site="lax")
app.mount("/media", StaticFiles(directory=MEDIA_DIR), name="media")

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    if not is_logged_in(request):
        return RedirectResponse(url="/login")
    return HTMLResponse(content=ADMIN_HTML.replace("%TZ%", json.dumps(TIMEZONE)))

@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return HTMLResponse(content=LOGIN_HTML.replace("%ERR%", ""))

@app.post("/login", response_class=HTMLResponse)
async def do_login(request: Request, username: str = Form(...), password: str = Form(...)):
    if username == ADMIN_USER and password == ADMIN_PASS and ADMIN_PASS:
        request.session["auth"] = "ok"
        return RedirectResponse(url="/", status_code=303)
    html = LOGIN_HTML.replace("%ERR%", "用户名或密码不正确。")
    return HTMLResponse(content=html)

@app.post("/logout")
async def do_logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)

@app.get("/logout")
async def do_logout_get(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)

@app.get("/health")
async def health():
    return {"ok": True, "time": datetime.utcnow().isoformat()}

# ---- APIs ----
@app.get("/api/groups")
async def api_groups(request: Request):
    if not is_logged_in(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return group_manager.groups

@app.post("/api/groups")
async def api_add_group(
    request: Request,
    message: str = Form(...),
    file: Optional[UploadFile] = File(None),
    x_admin_key: Optional[str] = Header(None),
):
    require_admin_access(request, x_admin_key)
    filename = None
    if file:
        ext = os.path.splitext(file.filename or "")[1].lower() or ".jpg"
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HTTPException(status_code=400, detail="只支持 JPG、PNG、WEBP 图片")
        content = await file.read(MAX_IMAGE_BYTES + 1)
        if len(content) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=400, detail="图片不能超过 10MB")
        safe = f"group_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
        dest = os.path.join(MEDIA_DIR, safe)
        with open(dest, "wb") as f:
            f.write(content)
        filename = safe
    group_manager.add(filename, message)
    return {"ok": True}

@app.delete("/api/groups/{idx}")
async def api_del_group(idx: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    try:
        group_manager.delete(idx)
        return {"ok": True}
    except IndexError:
        raise HTTPException(status_code=404, detail="Group not found")

@app.patch("/api/groups/{idx}")
async def api_edit_group(idx: int, payload: dict, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    try:
        msg = payload.get("message")
        img = payload.get("image")
        if msg is None and img is None:
            raise HTTPException(status_code=400, detail="Nothing to update")
        group_manager.update(idx, message=msg, image=img)
        return {"ok": True}
    except IndexError:
        raise HTTPException(status_code=404, detail="Group not found")

@app.get("/api/schedules")
async def api_list_schedules(request: Request):
    if not is_logged_in(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return schedule_manager.list()

@app.post("/api/schedules")
async def api_add_schedule(payload: dict, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    h = int(payload.get("hour", 0))
    m = int(payload.get("minute", 0))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise HTTPException(status_code=400, detail="Invalid time")
    schedule_manager.add(h, m)
    for job in scheduler.get_jobs():
        job.remove()
    for s in schedule_manager.list():
        scheduler.add_job(send_daily_message, "cron", hour=int(s["hour"]), minute=int(s["minute"]))
    return {"ok": True}

@app.delete("/api/schedules/{hour}/{minute}")
async def api_del_schedule(hour: int, minute: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    schedule_manager.delete(hour, minute)
    for job in scheduler.get_jobs():
        job.remove()
    for s in schedule_manager.list():
        scheduler.add_job(send_daily_message, "cron", hour=int(s["hour"]), minute=int(s["minute"]))
    return {"ok": True}

@app.post("/api/reload")
async def api_reload(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    for job in scheduler.get_jobs():
        job.remove()
    for s in schedule_manager.list():
        scheduler.add_job(send_daily_message, "cron", hour=int(s["hour"]), minute=int(s["minute"]))
    return {"ok": True}

@app.post("/api/send-now")
async def api_send_now(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    await send_daily_message(kind="manual", wait=False)     # 后台执行，进度看发送记录
    return {"ok": True}

# ---- 频道与群组 ----
@app.get("/api/chats")
async def api_chats(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    return {"chats": broadcaster.chats(), "delay": broadcaster.delay,
            "users": sum(1 for x in user_manager.all_chat_ids() if x > 0)}

@app.post("/api/chats")
async def api_add_chat(payload: dict, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    ref = str(payload.get("ref") or "").strip()
    ref = re.sub(r"^(https?://)?t\.me/", "@", ref).rstrip("/")
    if not re.fullmatch(r"@?[A-Za-z]\w{3,31}|-\d{5,20}", ref):
        raise HTTPException(status_code=400, detail="请填 @用户名 或以 - 开头的 ID")
    if ref[0] not in "@-":
        ref = "@" + ref
    try:
        chat = await telegram_app.bot.get_chat(int(ref) if ref[0] == "-" else ref)
        member = await telegram_app.bot.get_chat_member(chat.id, telegram_app.bot.id)
    except TelegramError:
        raise HTTPException(status_code=400, detail="找不到，请先把 bot 加进去")
    if chat.type == "private":
        raise HTTPException(status_code=400, detail="这是个人账号，不是频道或群组")
    if member.status in ("left", "kicked") or (chat.type == "channel" and member.status != "administrator"):
        raise HTTPException(status_code=400, detail="请先把 bot 设为频道管理员" if chat.type == "channel" else "请先把 bot 加进群组")
    broadcaster.see_chat(chat)
    return {"ok": True, "title": chat.title}

@app.patch("/api/chats/{chat_id}")
async def api_edit_chat(chat_id: int, payload: dict, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    with SessionLocal() as db:
        row = db.get(LinkedChat, chat_id)
        if not row or row.kind != "channel":
            raise HTTPException(status_code=404, detail="找不到这个频道")
        if "to_users" in payload:
            row.to_users = payload["to_users"] is True
        if payload.get("mode") in ("forward", "copy"):
            row.mode = payload["mode"]
        if isinstance(payload.get("targets"), list):
            groups = set(db.scalars(select(LinkedChat.chat_id).where(LinkedChat.kind == "group")))
            row.targets = json.dumps(sorted(g for g in groups if str(g) in {str(x) for x in payload["targets"]}))
        db.commit()
    return {"ok": True}

@app.delete("/api/chats/{chat_id}")
async def api_leave_chat(chat_id: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    if chat_id >= 0:
        raise HTTPException(status_code=400, detail="不是频道或群组")
    try:
        await telegram_app.bot.leave_chat(chat_id)
    except TelegramError as e:
        logger.warning(f"退出 {chat_id} 时出错（可能早已不在里面）: {e}")
    broadcaster.forget(chat_id)
    return {"ok": True}

# ---- 发送记录 ----
@app.get("/api/broadcasts")
async def api_broadcasts(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    return broadcaster.recent()

@app.get("/api/broadcasts/{bid}/results")
async def api_broadcast_results(bid: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    return broadcaster.results(bid)

@app.post("/api/broadcasts/{bid}/stop")
async def api_stop_broadcast(bid: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    if not broadcaster.stop(bid):
        raise HTTPException(status_code=400, detail="这次发送已经结束")
    return {"ok": True}

@app.get("/api/users")
async def api_list_users(request: Request):
    if not is_logged_in(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    with SessionLocal() as db:
        rows = db.execute(
            select(User.chat_id, User.created_at, UserProfile.name, UserProfile.username)
            .outerjoin(UserProfile, UserProfile.chat_id == User.chat_id)
            .order_by(desc(User.created_at), desc(User.id))
        ).all()

    out = []
    for chat_id, created_at, name, username in rows:
        why = username if (username or "").startswith("!") else ""
        item = {"chat_id": int(chat_id), "name": name or "", "username": "" if why else (username or ""),
                "name_state": "ok" if name else {"!gone": "gone", "!missing": "missing"}.get(why, "todo"),
                "created_at": None, "created_at_local": None, "tz": TIMEZONE}
        if created_at is not None:
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            item["created_at"] = created_at.astimezone(timezone.utc).isoformat()
            item["created_at_local"] = created_at.astimezone(TZ).isoformat()
        out.append(item)
    return out

@app.get("/api/names")
async def api_names_status(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    return names_job

@app.post("/api/names")
async def api_names_refresh(request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    if not names_job["running"]:
        broadcaster.spawn(fill_names(retry=True))
        await asyncio.sleep(0)      # 让任务先登记进度
    return names_job

@app.delete("/api/users/{chat_id}")
async def api_delete_user(chat_id: int, request: Request, x_admin_key: Optional[str] = Header(None)):
    require_admin_access(request, x_admin_key)
    user_manager.remove(chat_id)
    return {"ok": True}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
