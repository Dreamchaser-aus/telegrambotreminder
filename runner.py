# -*- coding: utf-8 -*-
"""一个 BotRunner 管一个 bot：收指令、排队发送、频道自动转发、读取名字。各 bot 互不影响。"""
import asyncio
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, List, Optional

from sqlalchemy import delete, desc, func, select, update
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, Conflict, Forbidden, InvalidToken, RetryAfter, TelegramError
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, ChatMemberHandler, CommandHandler, MessageHandler, filters

import config
from db import SessionLocal
from models import Bot, Chat, EmojiPack, Member, Message, MessageButtons, MessageSticker, Meta, Reply, Schedule, ScheduleVia, Send, SendPost, SendResult, Subscriber, now, utc
from poster import PosterError, PosterUnsure, poster, to_entities
from security import decrypt

logger = logging.getLogger("runner")

SEND_GAP = 0.04             # 每条间隔；Telegram 建议每个 bot 每秒不超过 30 条
KEEP_SENDS = 50             # 每个 bot 保留最近多少次的收件名单
MAX_POST_AGE = 3600         # 停机后补收到的旧帖子，超过 1 小时不再转发
ABORT = re.compile(r"messages? to (be )?(forward|copy|copied)|can't be (forwarded|copied)|protected content|message_id_invalid", re.I)
REASONS = (
    ("blocked by the user", "用户拉黑了 bot"), ("user is deactivated", "账号已注销"),
    ("bot was kicked", "bot 被移出"), ("is not a member", "bot 不在里面"),
    ("chat not found", "Telegram 找不到此用户"), ("initiate conversation", "用户没有和 bot 对话过"),
    ("not enough rights", "bot 没有发消息的权限"), ("have no rights", "bot 没有发消息的权限"),
    ("need administrator rights", "bot 不是频道管理员"), ("timed out", "网络超时，可能其实已收到"),
)

# 自定义表情：<ce:123>、＜ce：123＞、< ce : 123 >
CE_PATTERN = re.compile(r"[<＜]\s*ce\s*[:：]\s*(\d+)\s*[>＞]", re.IGNORECASE)

# 文字链接：<a:https://网址>显示的文字</a>，文字里可以有 Premium emoji
LINK_PATTERN = re.compile(r"<a:((?:https?|tg)://[^\s<>]+)>(.+?)</a>", re.IGNORECASE | re.DOTALL)


def plain_text(src: str, alts: Optional[dict] = None) -> str:
    """只留下看得见的文字：Premium emoji 换成普通 emoji，链接只留文字。"""
    return CE_PATTERN.sub(lambda m: (alts or {}).get(m.group(1), "🙂"), LINK_PATTERN.sub(r"\2", src or ""))


def render_text(src: str, alts: Optional[dict] = None, plain: bool = False):
    """有自定义表情或文字链接时转成 HTML，否则原样发送。返回 (文字, parse_mode)。
    alts：emoji ID → 对应的普通 emoji，显示不了 Premium emoji 的地方会看到它；plain：emoji 全部改用普通的，链接照旧。"""
    src, alts = src or "", alts or {}
    if not LINK_PATTERN.search(src) and (plain or not CE_PATTERN.search(src)):
        return plain_text(src, alts), None

    def emoji(part: str) -> str:
        if plain:
            return html.escape(plain_text(part, alts), quote=False)
        out, last = [], 0
        for m in CE_PATTERN.finditer(part):
            out += [html.escape(part[last:m.start()], quote=False), f'<tg-emoji emoji-id="{m.group(1)}">{alts.get(m.group(1), "🙂")}</tg-emoji>']
            last = m.end()
        return "".join(out) + html.escape(part[last:], quote=False)

    out, last = [], 0
    for m in LINK_PATTERN.finditer(src):
        out += [emoji(src[last:m.start()]), f'<a href="{html.escape(m.group(1))}">{emoji(m.group(2))}</a>']
        last = m.end()
    return "".join(out) + emoji(src[last:]), "HTML"


def keyboard(rows, plain: bool = False, username: str = "") -> Optional[InlineKeyboardMarkup]:
    """plain：不带图标和颜色；username：把「订阅」做成链接，这样在群组和频道里也能用。"""
    def one(b):
        extra = {} if plain else {k: v for k, v in (("icon_custom_emoji_id", b.get("icon")), ("style", b.get("style"))) if v}
        if b.get("url"):
            return InlineKeyboardButton(b["text"], url=b["url"], api_kwargs=extra)
        if username:
            return InlineKeyboardButton(b["text"], url=f"https://t.me/{username}?start=subscribe", api_kwargs=extra)
        return InlineKeyboardButton(b["text"], callback_data=b["action"], api_kwargs=extra)
    return InlineKeyboardMarkup([[one(b) for b in row] for row in rows]) if rows else None


def explain(e: Exception) -> str:
    text = str(e)
    return next((zh for en, zh in REASONS if en in text.lower()), text)[:200]


FANCY = re.compile(r"emoji|icon|entit|style|button", re.I)
BAD_BUTTON = re.compile(r"button|keyboard|reply_markup|reply markup", re.I)


class AbortSend(Exception):
    """原帖已删除、按钮不正确等：对所有人都会失败，立即停止。"""


class BotRunner:
    def __init__(self, bot_id: int, delay: int = 60):
        self.id = bot_id
        self.delay = max(5, delay)          # 频道发帖后等多久才转发；至少几秒，用来收齐同一相册
        self.app = None
        self.state = "off"                  # off / starting / running / error
        self.error = ""
        self._conflict_at = 0.0
        self._lock = asyncio.Lock()         # 同一个 bot 一次只跑一个发送
        self._tasks = set()
        self._stops = set()
        self._photo_ids = {}                # 自动回复的图片只上传一次
        self._own_posts = set()             # 自己发到频道的帖子，不再当成新帖转发
        self._posting = set()               # 发帖账号正在发帖的频道
        self._views_at = 0.0                # 上次读取浏览数的时间
        self.checking = {"running": False, "chat": "", "total": 0, "done": 0, "inside": 0, "waiting": 0, "error": ""}
        self.quiet_fail = set()             # 想删「xx 加入了群组」但没有权限的群组
        self._facts = {}                    # 频道人数等，缓存一分钟
        self.names = {"running": False, "total": 0, "done": 0, "waiting": 0}

    @property
    def bot(self):
        return self.app.bot

    def status(self) -> dict:
        if self.state == "running" and time.time() - self._conflict_at < 90:
            return {"state": "error", "error": "同一个 token 正在别处运行，请先停掉旧的程序"}
        return {"state": self.state, "error": self.error}

    # ---------- 启动 / 停止 ----------
    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def launch(self):
        self.state, self.error = "starting", ""
        self.spawn(self._start())

    async def _start(self):
        with SessionLocal() as db:
            row = db.get(Bot, self.id)
            token = decrypt(row.token_enc) if row.token_enc else config.BOT_TOKEN
        if not token:
            self.state, self.error = "error", "读不到 token（SECRET_KEY 可能改过），请重新填写"
            return
        while True:
            app = ApplicationBuilder().token(token).build()
            for name in ("start", "stop", "test", "ce_ids", "ce_test"):
                app.add_handler(CommandHandler(name, getattr(self, "cmd_" + name)))
            app.add_handler(CallbackQueryHandler(self.on_button))
            app.add_handler(ChatMemberHandler(self.on_membership, ChatMemberHandler.MY_CHAT_MEMBER))
            app.add_handler(ChatMemberHandler(self.on_member, ChatMemberHandler.CHAT_MEMBER))
            app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER, self.on_member_message))
            app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & ~filters.StatusUpdate.ALL, self.on_channel_post))
            app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, self.on_migrated))
            try:
                await app.initialize()
                await app.start()
                self.app = app
                with SessionLocal() as db:
                    db.get(Bot, self.id).username = app.bot.username or ""
                    db.commit()
                self.resume()
                await app.updater.start_polling(
                    allowed_updates=["message", "edited_message", "channel_post", "my_chat_member", "chat_member", "callback_query"], error_callback=self._poll_error)
                self.state, self.error = "running", ""
                logger.info("✅ bot %s（@%s）已启动", self.id, app.bot.username)
                self.spawn(self.fill_names())
                self.spawn(self.sync_avatar())
                return
            except InvalidToken:
                self.state, self.error = "error", "token 无效或已重置，请重新填写"
                return
            except Exception as e:
                self.state, self.error = "error", "连不上 Telegram，30 秒后自动重试"
                logger.warning("bot %s 启动失败: %r", self.id, e)
                self.app = None
                await self._close(app)
            await asyncio.sleep(30)
            self.state = "starting"

    def _poll_error(self, e: TelegramError):
        if isinstance(e, Conflict):
            self._conflict_at = time.time()
        logger.warning("bot %s 收消息出错: %s", self.id, e)

    @staticmethod
    async def _close(app):
        for step in (lambda: app.updater.stop() if app.updater.running else None,
                     lambda: app.stop() if app.running else None, app.shutdown):
            try:
                r = step()
                if r:
                    await r
            except Exception as e:
                logger.warning("关闭 bot 时出错: %r", e)

    async def stop(self):
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        app, self.app = self.app, None
        if app:
            await self._close(app)
        self.state, self.error = "off", ""

    # ---------- 订阅者 ----------
    def subscribe(self, chat) -> None:
        with SessionLocal() as db:
            row = db.get(Subscriber, (self.id, chat.id))
            if not row:
                row = Subscriber(bot_id=self.id, chat_id=chat.id)
                db.add(row)
            row.name, row.username, row.checked_at = (chat.full_name or "")[:255], (chat.username or "")[:64], now()
            db.commit()

    def unsubscribe(self, chat_id: int) -> bool:
        with SessionLocal() as db:
            n = db.execute(delete(Subscriber).where(Subscriber.bot_id == self.id, Subscriber.chat_id == chat_id)).rowcount
            db.commit()
            return bool(n)

    def subscriber_count(self) -> int:
        with SessionLocal() as db:
            return db.scalar(select(func.count()).select_from(Subscriber).where(Subscriber.bot_id == self.id)) or 0

    def audience(self, to_users: bool, targets: List[int]) -> List[int]:
        """频道和群组排前面，只取 bot 还在里面的。"""
        with SessionLocal() as db:
            live = set(db.scalars(select(Chat.chat_id).where(Chat.bot_id == self.id, Chat.active.is_(True))))
            people = db.scalars(select(Subscriber.chat_id).where(Subscriber.bot_id == self.id)).all() if to_users else []
        return sorted(live & set(targets)) + sorted(people)

    # ---------- 指令 ----------
    async def _allowed(self, update: Update) -> bool:
        """私聊放行；群组里只有管理员可以用。"""
        chat, user, sender = update.effective_chat, update.effective_user, update.effective_message.sender_chat
        if chat.type == "private":
            return True
        self.see_chat(chat)
        if sender and sender.id == chat.id:     # 匿名管理员
            return True
        try:
            return (await self.bot.get_chat_member(chat.id, user.id)).status in ("creator", "administrator")
        except TelegramError as e:
            logger.warning("查询群管理员失败: %s", e)
            return False

    def reply_content(self, kind: str) -> tuple:
        """返回 (文字, 图片文件名, 按钮)。"""
        with SessionLocal() as db:
            row = db.get(Reply, (self.id, kind))
            if row:
                return row.text.replace("\r\n", "\n"), row.image, json.loads(row.buttons)
            return getattr(db.get(Bot, self.id), kind + "_text"), None, []

    def alts(self) -> dict:
        with SessionLocal() as db:
            return {i[0]: i[1] for items in db.scalars(select(EmojiPack.items).where(EmojiPack.bot_id == self.id)) for i in json.loads(items)}

    async def deliver(self, uid: int, c: dict):
        """发送一条带图片、按钮、Premium emoji 的内容。c 在同一次群发里共用，记住图片 file_id 和是否要降级。"""
        path = os.path.join(config.MEDIA_DIR, c["image"]) if c["image"] else None
        key = "people" if uid > 0 else uid        # 频道不支持时，不能连累个人订阅者
        fancy = bool(CE_PATTERN.search(c["text"])) or any(b.get("icon") or b.get("style") for row in c["rows"] for b in row)
        while True:
            plain = key in c.setdefault("plain", set())
            text, mode = render_text(c["text"], c["alts"], plain)
            markup = keyboard(c["rows"], plain, c.get("username", ""))
            try:
                if not path or not os.path.exists(path):
                    m = await self.bot.send_message(uid, text, parse_mode=mode, reply_markup=markup)
                elif c.get("photo"):
                    m = await self.bot.send_photo(uid, c["photo"], caption=text, parse_mode=mode, reply_markup=markup)
                else:
                    with open(path, "rb") as f:
                        m = await self.bot.send_photo(uid, f, caption=text, parse_mode=mode, reply_markup=markup)
                    if m.photo:
                        c["photo"] = m.photo[-1].file_id
                break
            except BadRequest as e:
                if fancy and not plain and FANCY.search(e.message):     # 不能用 Premium emoji 或颜色：改用普通样式再发一次
                    logger.warning("bot %s 改用普通样式: %s", self.id, e)
                    c["plain"].add(key)
                    continue
                raise
        # Telegram 会在不允许时悄悄换成普通 emoji，从返回的内容可以看出来
        if plain or CE_PATTERN.search(c["text"]) and not any(e.type == "custom_emoji" for e in (*m.entities, *m.caption_entities)):
            c.setdefault("lost", set()).add("channel" if m.chat.type == "channel" else "chat")
        return m

    async def reply(self, chat_id: int, kind: str):
        text, image, rows = self.reply_content(kind)
        c = {"text": text, "image": image, "rows": rows, "alts": self.alts(), "photo": self._photo_ids.get(image)}
        try:
            await self.deliver(chat_id, c)
            if c["photo"]:
                self._photo_ids[image] = c["photo"]
        except BadRequest as e:     # 图片或按钮被 Telegram 拒绝：至少把文字发出去
            logger.warning("bot %s 的 %s 回复改发纯文字: %s", self.id, kind, e)
            self._photo_ids.pop(image, None)
            await self.bot.send_message(chat_id, plain_text(text, c["alts"]))

    async def on_button(self, update: Update, _):
        q = update.callback_query
        chat = q.message.chat if q.message else None
        if q.data != "subscribe" or not chat or chat.type != "private":
            await q.answer()
            return
        with SessionLocal() as db:
            known = db.get(Subscriber, (self.id, chat.id)) is not None
        self.subscribe(chat)
        try:
            await q.answer("✅")
        except TelegramError:       # 点得太久以前，Telegram 不再接受应答，不影响订阅
            pass
        if not known:               # 连续点几次也只回复一次
            await self.reply(chat.id, "start")

    async def cmd_start(self, update: Update, _):
        if not await self._allowed(update):
            return
        if update.effective_chat.type != "private":
            await update.effective_message.reply_text("✅ Group connected.")
            return
        self.subscribe(update.effective_chat)
        await self.reply(update.effective_chat.id, "start")

    async def cmd_stop(self, update: Update, _):
        if not await self._allowed(update):
            return
        chat = update.effective_chat
        if chat.type != "private":
            self.detach(chat.id)
            await update.effective_message.reply_text("✅ This group will no longer receive messages.")
            return
        await self.reply(chat.id, "stop" if self.unsubscribe(chat.id) else "none")

    async def cmd_test(self, update: Update, _):
        if not await self._allowed(update):
            return
        msg = self.pick(None)
        if not msg:
            await update.effective_message.reply_text("后台还没有消息")
            return
        try:
            await self.sender(self.content(msg))(update.effective_chat.id)
        except TelegramError as e:
            logger.error("测试发送失败: %s", e)

    async def cmd_ce_ids(self, update: Update, _):
        msg = update.effective_message.reply_to_message or update.effective_message
        ids = [e.custom_emoji_id for e in (*msg.entities, *msg.caption_entities) if e.type == "custom_emoji" and e.custom_emoji_id]
        await update.effective_message.reply_text(
            "custom_emoji_id:\n" + "\n".join(ids) + "\n\n后台文案可写成 <ce:ID>" if ids else "这条消息里没有 Telegram 自定义表情。")

    async def cmd_ce_test(self, update: Update, context):
        if not context.args or not context.args[0].isdigit():
            await update.effective_message.reply_text("用法：/ce_test <custom_emoji_id>")
            return
        text, mode = render_text(f"测试 <ce:{context.args[0]}> OK")
        await update.effective_message.reply_text(text, parse_mode=mode)

    async def on_membership(self, update: Update, _):
        change = update.my_chat_member
        if change.chat.type != "private":
            self.see_chat(change.chat, change.new_chat_member.status not in ("left", "kicked"))

    async def on_migrated(self, update: Update, _):
        m = update.effective_message
        if m.migrate_to_chat_id:
            self.migrate(m.chat.id, m.migrate_to_chat_id)

    async def on_channel_post(self, update: Update, _):
        self.on_post(update.channel_post)

    # ---------- 频道 / 群组 ----------
    def see_chat(self, chat, active: bool = True):
        with SessionLocal() as db:
            row = db.get(Chat, (self.id, chat.id))
            if not row:
                row = Chat(bot_id=self.id, chat_id=chat.id, kind="channel" if chat.type == "channel" else "group", title="")
                db.add(row)
            row.title, row.active = (chat.title or row.title or str(chat.id))[:255], active
            db.commit()

    def _retarget(self, db, change: Callable[[list], list]):
        for model in (Chat, Schedule):
            for row in db.scalars(select(model).where(model.bot_id == self.id)):
                ids = json.loads(row.targets)
                new = change(ids)
                if new != ids:
                    row.targets = json.dumps(new)

    def detach(self, chat_id: int, forget: bool = False):
        """从所有排程和转发里拿掉；forget=True 时连登记也删除。"""
        with SessionLocal() as db:
            self._retarget(db, lambda ids: [x for x in ids if x != chat_id])
            if forget:
                db.execute(delete(Chat).where(Chat.bot_id == self.id, Chat.chat_id == chat_id))
                db.execute(delete(Member).where(Member.bot_id == self.id, Member.chat_id == chat_id))
                db.execute(delete(Meta).where(Meta.key.in_([self.quiet_key(chat_id), self.account_key(chat_id)])))
            db.commit()

    def migrate(self, old: int, new: int):
        """普通群升级为超级群后，ID 会改变。"""
        with SessionLocal() as db:
            row = db.get(Chat, (self.id, old))
            if row:
                if not db.get(Chat, (self.id, new)):
                    db.add(Chat(bot_id=self.id, chat_id=new, kind=row.kind, title=row.title))
                db.delete(row)
                if not db.scalar(select(Member.user_id).where(Member.bot_id == self.id, Member.chat_id == new).limit(1)):
                    db.execute(update(Member).where(Member.bot_id == self.id, Member.chat_id == old).values(chat_id=new))
            if db.get(Meta, self.quiet_key(old)):
                db.merge(Meta(key=self.quiet_key(new), value="1"))
                db.execute(delete(Meta).where(Meta.key == self.quiet_key(old)))
            self._retarget(db, lambda ids: sorted({new if x == old else x for x in ids}) if old in ids else ids)
            db.commit()

    # ---------- 成员 ----------
    def note_member(self, chat_id: int, user_id: int, name: str, username: str, inside: bool, event=None):
        """event 是加入或离开的时间；主动检查时没有时间，只更新在不在。"""
        with SessionLocal() as db:
            row = db.get(Member, (self.id, chat_id, user_id))
            if not row:
                if not inside and event is None:
                    return              # 没加入过的人不必记
                row = Member(bot_id=self.id, chat_id=chat_id, user_id=user_id, inside=not inside)
                db.add(row)
            if name:
                row.name, row.username = name[:255], (username or "")[:64]
            if inside and not row.inside:
                row.joined_at, row.left_at = event, None
            elif not inside and row.inside:
                row.left_at = event or now()
            row.inside, row.seen_at = inside, now()
            db.commit()

    async def on_member(self, upd: Update, _):
        c = upd.chat_member
        user, new = c.new_chat_member.user, c.new_chat_member
        if user.is_bot:
            return
        inside = new.status in ("creator", "administrator", "member") or (new.status == "restricted" and new.is_member)
        self.see_chat(c.chat)
        self.note_member(c.chat.id, user.id, user.full_name, user.username, inside, c.date)

    async def on_member_message(self, upd: Update, _):
        """bot 不是管理员的群组收不到 chat_member，靠「xx 加入了群组」这类消息补上。"""
        m = upd.effective_message
        for u in m.new_chat_members or ():
            if not u.is_bot:
                self.note_member(m.chat.id, u.id, u.full_name, u.username, True, m.date)
        if m.left_chat_member and not m.left_chat_member.is_bot:
            u = m.left_chat_member
            self.note_member(m.chat.id, u.id, u.full_name, u.username, False, m.date)
        with SessionLocal() as db:
            quiet = db.get(Meta, self.quiet_key(m.chat.id))
        if quiet:
            self.spawn(self.hide(m.chat.id, m.message_id))      # 先记录再删，删得慢也不耽误其他消息

    def quiet_key(self, chat_id: int) -> str:
        return f"quiet:{self.id}:{chat_id}"

    async def hide(self, chat_id: int, message_id: int):
        for _ in range(3):
            try:
                await self.bot.delete_message(chat_id, message_id)
                self.quiet_fail.discard(chat_id)
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                continue
            except (BadRequest, Forbidden) as e:
                if "not found" not in e.message.lower():        # 找不到 = 已经被别人删了
                    self.quiet_fail.add(chat_id)
                    logger.warning("删除 %s 的加入提示失败: %s", chat_id, e)
            except TelegramError as e:
                logger.warning("删除 %s 的加入提示失败，重试: %s", chat_id, e)
                await asyncio.sleep(1)
                continue
            return

    async def can_hide(self, chat_id: int) -> bool:
        me = await self.bot.do_api_request("getChatMember", api_kwargs={"chat_id": chat_id, "user_id": self.bot.id})
        return me["status"] == "administrator" and bool(me.get("can_delete_messages"))

    async def is_inside(self, chat_id: int, user_id: int) -> bool:
        try:
            r = await self.bot.do_api_request("getChatMember", api_kwargs={"chat_id": chat_id, "user_id": user_id})
        except BadRequest as e:
            text = e.message.lower()
            if "user not found" in text or "participant_id_invalid" in text or "user_id_invalid" in text:
                return False
            raise
        inside = r["status"] in ("creator", "administrator", "member") or (r["status"] == "restricted" and bool(r.get("is_member")))
        u = r.get("user") or {}
        self.note_member(chat_id, user_id, " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x), u.get("username") or "", inside)
        return inside

    async def chat_facts(self, chat_id: int) -> dict:
        """总人数，以及 bot 是不是管理员（不是的话记录会不完整）。"""
        old = self._facts.get(chat_id)
        if old and time.time() - old[0] < 60:
            return old[1]
        out = {"count": None, "admin": None}
        try:
            out["count"] = await self.bot.get_chat_member_count(chat_id)
            me = await self.bot.do_api_request("getChatMember", api_kwargs={"chat_id": chat_id, "user_id": self.bot.id})
            out["admin"] = me["status"] in ("creator", "administrator")
        except TelegramError as e:
            logger.warning("读取 %s 的人数失败: %s", chat_id, e)
        self._facts[chat_id] = (time.time(), out)
        return out

    async def check_all(self, chat_id: int):
        """逐个检查订阅者在不在这个频道或群组。"""
        job = self.checking
        job.update(running=True, chat=str(chat_id), total=0, done=0, inside=0, waiting=0, error="")
        try:
            with SessionLocal() as db:
                ids = list(db.scalars(select(Subscriber.chat_id).where(Subscriber.bot_id == self.id).order_by(desc(Subscriber.created_at))))
            job["total"] = len(ids)
            misses = 0
            for uid in ids:
                for _ in range(3):
                    try:
                        job["inside"] += await self.is_inside(chat_id, uid)
                        misses = 0
                    except RetryAfter as e:
                        job["waiting"] = int(e.retry_after) + 1
                        await asyncio.sleep(job["waiting"])
                        job["waiting"] = 0
                        continue
                    except (BadRequest, Forbidden) as e:
                        logger.warning("检查 %s 失败: %s", uid, e)
                        misses += 1
                        if misses >= 5:         # 连续失败是权限问题，不是个别用户
                            job["error"] = "检查不了，请确认 bot 是这里的管理员"
                            return
                    except TelegramError as e:
                        logger.warning("检查 %s 失败: %s", uid, e)
                    break
                job["done"] += 1
                await asyncio.sleep(0.05)
        except Exception:
            logger.exception("检查成员出错")
            job["error"] = "检查中断，请重试"
        finally:
            job.update(running=False, waiting=0)

    # ---------- 发送记录 ----------
    def create(self, **fields) -> int:
        with SessionLocal() as db:
            row = Send(bot_id=self.id, **fields)
            db.add(row)
            db.commit()
            return row.id

    def save(self, sid: int, results=(), **fields):
        with SessionLocal() as db:
            row = db.get(Send, sid)
            if not row:
                return
            for k, v in fields.items():
                setattr(row, k, v)
            for uid, result, reason in results:
                db.merge(SendResult(send_id=sid, chat_id=uid, result=result, reason=reason))
            db.commit()

    def prune(self):
        with SessionLocal() as db:
            old = db.scalars(select(Send.id).where(Send.bot_id == self.id).order_by(desc(Send.id)).offset(KEEP_SENDS).limit(500)).all()
            if old:
                db.execute(delete(SendResult).where(SendResult.send_id.in_(old)))
                db.execute(delete(SendPost).where(SendPost.send_id.in_(old)))
                db.commit()

    def cancel(self, sid: int) -> bool:
        with SessionLocal() as db:
            row = db.get(Send, sid)
            if not row or row.bot_id != self.id or row.status not in ("pending", "sending"):
                return False
            self._stops.add(sid)
            if row.status == "pending":
                row.status, row.note = "stopped", "发送前已取消"
                db.commit()
            return True

    # ---------- 发送 ----------
    async def _one(self, uid: int, send: Callable[[int], Awaitable]) -> tuple:
        """返回 (实际 chat_id, 结果, 原因)。"""
        for _ in range(5):
            try:
                await send(uid)
                return uid, "sent", ""
            except RetryAfter as e:
                logger.warning("bot %s 被限流，等待 %s 秒", self.id, e.retry_after)
                await asyncio.sleep(float(e.retry_after) + 1)
            except Forbidden as e:
                return uid, "blocked", explain(e)
            except ChatMigrated as e:
                self.migrate(uid, e.new_chat_id)
                uid = e.new_chat_id
            except BadRequest as e:
                if ABORT.search(e.message):
                    raise AbortSend(f"原帖已删除或禁止转发（{e.message}）")
                if BAD_BUTTON.search(e.message):
                    raise AbortSend(f"Telegram 不接受这条消息的按钮，请检查链接（{e.message}）")
                return uid, "failed", explain(e)
            except TelegramError as e:      # 超时等：可能其实已送达，不重发，避免收到两次
                return uid, "failed", explain(e)
        return uid, "failed", "多次被 Telegram 限流"

    async def run(self, sid: int, targets: List[int], send: Callable[[int], Awaitable], remark: Optional[Callable[[], str]] = None):
        async with self._lock:
            if sid in self._stops:
                self._stops.discard(sid)
                return
            n = {"sent": 0, "blocked": 0, "failed": 0}
            batch, status, note = [], "interrupted", "程序停止，发送中断，未自动重发"
            self.save(sid, status="sending", total=len(targets))
            try:
                for i, uid in enumerate(targets, 1):
                    if sid in self._stops:
                        status, note = "stopped", "已手动停止"
                        break
                    item = await self._one(uid, send)
                    n[item[1]] += 1
                    batch.append(item)
                    if i % 20 == 0:
                        self.save(sid, batch, **n)
                        batch = []
                    await asyncio.sleep(SEND_GAP)
                else:
                    status, note = "done", remark() if remark else ""
            except AbortSend as e:
                status, note = "failed", str(e)[:255]
            except Exception as e:
                logger.exception("发送 %s 出错", sid)
                status, note = "failed", f"程序出错：{e}"[:255]
            finally:
                self._stops.discard(sid)
                self.save(sid, batch, status=status, note=note, **n)
            self.prune()
            logger.info("bot %s 发送 %s：送达 %s，拉黑 %s，失败 %s", self.id, sid, n["sent"], n["blocked"], n["failed"])

    def pick(self, message_id: Optional[int]) -> Optional[Message]:
        with SessionLocal() as db:
            if message_id is not None:
                m = db.get(Message, message_id)
                return m if m and m.bot_id == self.id else None
            rows = db.scalars(select(Message).where(Message.bot_id == self.id)).all()
            return random.choice(rows) if rows else None

    def content(self, msg: Message) -> dict:
        with SessionLocal() as db:
            row = db.get(MessageButtons, msg.id)
            rows = json.loads(row.buttons) if row else []
            row = db.get(MessageSticker, msg.id)
            sticker = json.loads(row.data) if row else None
        return {"sticker": sticker, "text": msg.text.replace("\r\n", "\n"), "image": msg.image, "rows": rows, "alts": self.alts(), "username": self.bot.username}

    def sender(self, c: dict) -> Callable[[int], Awaitable]:
        via = c.get("via")

        sticker, main = c.get("sticker"), bool(c["text"] or c["image"])
        parts = ["main"] if not sticker else ["sticker"] if not main else ["main", "sticker"] if sticker.get("place") == "after" else ["sticker", "main"]
        sent = {}       # 被限流后会重试，已经发出的那一条不能再发

        async def one(uid: int, part: str) -> Optional[int]:
            if part == "main":
                mid = await self.post_as_account(uid, c) if self.uses_account(uid) else None
                if mid is None:                     # 频道本身；频道发不出去时，其他人也走这里直接发送
                    m = await self.deliver(uid, c)
                    mid = m.message_id
                    if m.chat.type == "channel":
                        self.note_post(c.get("sid"), uid, mid)
                return mid
            try:
                return await self.send_sticker(uid, c, not main)
            except (RetryAfter, Forbidden, ChatMigrated):
                raise
            except TelegramError as e:
                if not main:
                    raise
                logger.warning("bot %s 给 %s 发贴纸失败: %s", self.id, uid, e)
                c["no_sticker"] = explain(e)        # 贴纸发不出去，不影响帖子
                return None

        async def send(uid: int):
            if via and c.get("post"):       # 频道已经发好：转发过去，贴纸和帖子一起
                if len(c["posts"]) > 1:
                    ids = [m.message_id for m in await self.bot.forward_messages(uid, via, c["posts"])]
                    if not ids:         # 这个方法找不到原帖时不会报错，只会少转发几条
                        raise BadRequest("Message to forward not found")
                else:
                    ids = [(await self.bot.forward_message(uid, via, c["post"])).message_id]
            else:
                done = sent.setdefault(uid, {})
                for part in parts:
                    if part not in done:
                        done[part] = await one(uid, part)
                ids = [done[p] for p in parts if done[p]]
                del sent[uid]
                if uid == via:
                    c["post"], c["posts"] = done.get("main") or ids[0], ids
            if uid < 0:
                self._own_posts.update((uid, i) for i in ids)
        return send

    @staticmethod
    def remark(c: dict) -> str:
        """发完后写进记录的提醒。"""
        if c.get("via") and not c.get("post"):
            return "没能先发到频道，其他对象已改为直接发送，不会累计频道浏览数"
        if c.get("fallback"):
            return f"账号没能发到频道（{c['fallback']}），已改由 bot 发送，Premium emoji 会显示成普通 emoji"
        if c.get("no_sticker"):
            return f"贴纸没能发送（{c['no_sticker']}），帖子已照常发送。Premium 贴纸最好由发帖账号先发到频道，再转发"
        if c.get("no_buttons"):
            return "按钮没能加到频道帖子上，请在 Telegram 给 bot 开启「编辑消息」权限"
        if c.get("account_lost"):
            return "频道里的 Premium emoji 变成了普通 emoji，请确认发帖账号的 Premium 还有效"
        lost = c.get("lost", set())
        if "chat" in lost:
            return "Premium emoji 或按钮样式没有生效，已改用普通样式。请确认 bot 拥有者的 Telegram 账号有 Premium"
        return "频道不支持 bot 发送 Premium emoji，频道里显示的是普通 emoji" if lost else ""

    def broadcast(self, kind: str, message_id: Optional[int], to_users: bool, targets: List[int], actor: str = "",
                  via: Optional[int] = None, once: Optional[dict] = None) -> int:
        """建立记录并在后台发送。once 是只发这一次的内容 (text, image, rows)，不在已保存的消息里，发完就删掉图片。"""
        msg = None if once else self.pick(message_id)
        people = self.audience(to_users, targets)
        problem = "bot 没有在运行" if not self.app else "没有可发送的消息" if not msg and not once else "没有发送对象" if not people else ""
        text = once["text"] if once else msg.text if msg else ""
        snippet = plain_text(text, self.alts())[:200] or ("（图片、视频或其他内容）" if once and once["image"] or msg and msg.image else "（贴纸）" if once or msg else "")
        sid = self.create(kind=kind, actor=actor, snippet=snippet, status="skipped" if problem else "pending", note=problem)
        if not problem:
            c = {**once, "alts": self.alts(), "username": self.bot.username} if once else self.content(msg)
            c["via"], c["sid"] = via, sid
            self.spawn(self._start_send(sid, people, c, bool(once)))
        elif once:
            self._drop(once["image"])
        return sid

    @staticmethod
    def _drop(image: Optional[str]):
        if image:
            try:
                os.remove(os.path.join(config.MEDIA_DIR, image))
            except OSError:
                pass

    async def _start_send(self, sid: int, people: List[int], c: dict, once: bool = False):
        try:
            await self._send_all(sid, people, c)
        finally:
            if once:
                self._drop(c["image"])

    async def _send_all(self, sid: int, people: List[int], c: dict):
        via = c["via"]
        if via in people:
            people = [via] + [x for x in people if x != via]        # 频道一定要最先发
            try:    # 频道绑定的讨论组由 Telegram 自动同步，再转发会重复
                linked = (await self.bot.get_chat(via)).linked_chat_id
                people = [x for x in people if x != linked]
            except TelegramError as e:
                logger.warning("读取频道资料失败: %s", e)
        await self.run(sid, people, self.sender(c), lambda: self.remark(c))

    # ---------- 发帖账号 ----------
    def account_key(self, chat_id: int) -> str:
        return f"account:{self.id}:{chat_id}"

    def uses_account(self, chat_id: int) -> bool:
        if chat_id > 0:
            return False
        with SessionLocal() as db:
            return db.get(Meta, self.account_key(chat_id)) is not None

    async def _by_account(self, chat_id: int, c: dict, run: Callable[[], Awaitable]):
        """用发帖账号做一件事，返回 (帖子编号, 附带结果)；确定没发出去时返回 None，改由 bot 发送。"""
        self._posting.add(chat_id)
        try:
            found = await run()
            self._claim(chat_id, found[0])
            return found
        except PosterError as e:
            logger.warning("bot %s 改由 bot 发到 %s: %s", self.id, chat_id, e)
            c["fallback"] = str(e)
            return None
        except PosterUnsure as e:
            raise TelegramError(f"账号发帖中断，可能其实已发出，请到频道确认（{e}）")
        finally:
            self._posting.discard(chat_id)

    async def _finish_post(self, chat_id: int, mid: int, c: dict):
        self.note_post(c.get("sid"), chat_id, mid)
        if c["rows"] and not await self._add_buttons(chat_id, mid, c):
            c["no_buttons"] = True

    async def post_as_account(self, chat_id: int, c: dict) -> Optional[int]:
        """用 Premium 账号把文案和图片发到频道。"""
        text, marks = to_entities(c["text"], c["alts"], CE_PATTERN, LINK_PATTERN)
        found = await self._by_account(chat_id, c, lambda: poster.post(chat_id, text, marks, os.path.join(config.MEDIA_DIR, c["image"]) if c["image"] else None))
        if not found:
            return None
        if not found[1]:
            c["account_lost"] = True
        await self._finish_post(chat_id, found[0], c)
        return found[0]

    async def send_sticker(self, uid: int, c: dict, alone: bool) -> int:
        """贴纸是单独一条。alone：没有帖子，按钮和浏览数都算在贴纸上。"""
        st = c["sticker"]
        if self.uses_account(uid):
            async def run():
                return await poster.post_sticker(uid, st["set"], st["uid"]), True
            found = await self._by_account(uid, c, run)
            if found:
                if alone:
                    await self._finish_post(uid, found[0], c)
                return found[0]
        rows = c["rows"] if alone else []
        try:
            m = await self.bot.send_sticker(uid, st["file"], reply_markup=keyboard(rows, False, c.get("username", "")))
        except BadRequest as e:
            if not rows or not FANCY.search(e.message):
                raise
            m = await self.bot.send_sticker(uid, st["file"], reply_markup=keyboard(rows, True, c.get("username", "")))
        if alone and m.chat.type == "channel":
            self.note_post(c.get("sid"), uid, m.message_id)
        return m.message_id

    def _claim(self, chat_id: int, mid: int):
        """bot 会收到账号发的帖子。这是自己发的，不能再当成新帖自动转发。"""
        self._own_posts.add((chat_id, mid))
        with SessionLocal() as db:
            same = db.scalars(select(Send.id).where(Send.bot_id == self.id, Send.kind == "channel", Send.status == "pending",
                                                    Send.source_id == chat_id, Send.first_message_id == mid)).all()
            db.execute(delete(SendPost).where(SendPost.send_id.in_(same)))
            db.execute(delete(Send).where(Send.id.in_(same)))
            db.commit()

    async def _add_buttons(self, chat_id: int, mid: int, c: dict) -> bool:
        """个人账号不能发按钮，由 bot 补上。先试带图标的，不行再用普通样式。"""
        for plain, wait in ((False, 0), (True, 0), (True, 2)):
            await asyncio.sleep(wait)
            try:
                await self.bot.edit_message_reply_markup(chat_id, mid, reply_markup=keyboard(c["rows"], plain, c.get("username", "")))
                return True
            except RetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after), 30) + 1)
            except TelegramError as e:
                if "not modified" in str(e).lower():
                    return True
                logger.warning("bot %s 给 %s 加按钮失败: %s", self.id, chat_id, e)
        return False

    def note_post(self, sid: Optional[int], chat_id: int, mid: int):
        if sid:
            with SessionLocal() as db:
                db.merge(SendPost(send_id=sid, chat_id=chat_id, bot_id=self.id, message_id=mid))
                db.commit()

    async def refresh_views(self):
        """读取最近帖子的浏览数。有数字的一分钟内最多读一次；读不到就保留上次的数字。"""
        if not poster.ready:
            return
        todo, fresh = {}, False
        with SessionLocal() as db:
            recent = select(Send.id).where(Send.bot_id == self.id).order_by(desc(Send.id)).limit(KEEP_SENDS)
            for p in db.scalars(select(SendPost).where(SendPost.send_id.in_(recent))):
                todo.setdefault(p.chat_id, set()).add(p.message_id)
                fresh = fresh or p.views is None
        if time.time() - self._views_at < (5 if fresh else 60):     # 刚发的帖子还没有数字，早一点再读
            return
        self._views_at = time.time()
        for chat_id, ids in todo.items():
            try:
                found = await poster.views(chat_id, ids)
            except PosterError as e:
                logger.warning("读取 %s 的浏览数失败: %s", chat_id, e)
                continue
            with SessionLocal() as db:
                for mid, views, forwards in found:
                    db.execute(update(SendPost).where(SendPost.bot_id == self.id, SendPost.chat_id == chat_id, SendPost.message_id == mid)
                               .values(views=views, forwards=forwards))
                db.commit()

    def fire(self, schedule_id: int):
        with SessionLocal() as db:
            s = db.get(Schedule, schedule_id)
            if not s:
                return
            args = s.message_id, s.to_users, json.loads(s.targets)
            row = db.get(ScheduleVia, schedule_id)
            via = row.chat_id if row else None
        self.broadcast("schedule", *args, via=via)

    # ---------- 频道帖子自动转发 ----------
    def on_post(self, post):
        self.see_chat(post.chat)
        if (post.chat.id, post.message_id) in self._own_posts:
            return
        with SessionLocal() as db:
            ch = db.get(Chat, (self.id, post.chat.id))
            if not ch.to_users and not json.loads(ch.targets):
                return
            if db.scalar(select(SendPost).where(SendPost.bot_id == self.id, SendPost.chat_id == post.chat.id, SendPost.message_id == post.message_id)):
                return                  # 重启后才收到的、自己发的帖子
            q = select(Send).where(Send.bot_id == self.id, Send.source_id == post.chat.id)
            if db.scalar(q.where(Send.first_message_id == post.message_id)):
                return
            if post.media_group_id:
                album = db.scalar(q.where(Send.album_id == post.media_group_id))
                if album:
                    ids = json.loads(album.message_ids)
                    if album.status == "pending" and post.message_id not in ids:
                        album.message_ids = json.dumps(sorted(ids + [post.message_id]))
                        if post.caption is not None:
                            album.snippet = post.caption[:200]
                        db.commit()
                    return
            title = ch.title
        old = (datetime.now(timezone.utc) - utc(post.date)).total_seconds() > MAX_POST_AGE
        sid = self.create(
            kind="channel", source_id=post.chat.id, source_title=title, message_ids=json.dumps([post.message_id]),
            first_message_id=post.message_id, album_id=post.media_group_id,
            snippet=(post.text or post.caption or "（图片、视频或其他内容）")[:200],
            status="skipped" if old else "pending", note="停机期间的旧帖子，没有转发" if old else "")
        self.note_post(sid, post.chat.id, post.message_id)
        if not old:
            self.spawn(self.forward(sid, self.delay))

    async def forward(self, sid: int, wait: float):
        await asyncio.sleep(wait)
        with SessionLocal() as db:
            source = db.scalar(select(Send.source_id).where(Send.id == sid))
        while source in self._posting:          # 可能就是账号正在发的那一帖，等它发完才知道
            await asyncio.sleep(1)
        with SessionLocal() as db:
            row = db.get(Send, sid)
            if not row or row.status != "pending":
                self._stops.discard(sid)
                return
            source, ids = row.source_id, json.loads(row.message_ids)
            ch = db.get(Chat, (self.id, source))
            to_users, targets, mode = (ch.to_users, set(json.loads(ch.targets)), ch.mode) if ch else (False, set(), "forward")
        try:        # 频道绑定的讨论组由 Telegram 自动同步，再发会重复
            targets.discard((await self.bot.get_chat(source)).linked_chat_id)
        except TelegramError as e:
            logger.warning("读取频道资料失败: %s", e)
        people = self.audience(to_users, list(targets))
        if not people:
            self.save(sid, status="skipped", note="没有转发对象")
            return
        one, many = (self.bot.copy_message, self.bot.copy_messages) if mode == "copy" else (self.bot.forward_message, self.bot.forward_messages)

        async def send(uid: int):
            await (many(uid, source, ids) if len(ids) > 1 else one(uid, source, ids[0]))
        await self.run(sid, people, send)

    def resume(self):
        """重启后：还没开始的转发继续；发到一半的不自动重发，避免重复。"""
        again = []
        with SessionLocal() as db:
            for r in db.scalars(select(Send).where(Send.bot_id == self.id, Send.status.in_(("pending", "sending")))):
                if r.kind == "channel" and r.status == "pending":
                    again.append((r.id, max(5.0, self.delay - (now() - utc(r.created_at)).total_seconds())))
                else:
                    r.status, r.note = "interrupted", "程序重启，发送中断，未自动重发"
            db.commit()
        for sid, wait in again:
            self.spawn(self.forward(sid, wait))

    # ---------- 头像 ----------
    async def sync_avatar(self) -> bool:
        """把 bot 在 Telegram 的头像存一份到后台。返回现在有没有头像；失败时保留原来的。"""
        key = f"avatar:{self.id}"
        try:
            photos = await self.bot.get_user_profile_photos(self.bot.id, limit=1)
            name = ""
            if photos.photos:
                sizes = sorted(photos.photos[0], key=lambda p: p.width)
                pick = next((p for p in sizes if p.width >= 160), sizes[-1])     # 后台最大只显示 48px，不必下载原图
                name = f"avatar_{self.id}_{re.sub(r'[^A-Za-z0-9_-]', '', pick.file_unique_id)}.jpg"
                path = os.path.join(config.MEDIA_DIR, name)
                if not os.path.exists(path):
                    # 必须由服务器下载：Telegram 的文件网址里含有 token，不能交给浏览器
                    data = bytes(await (await self.bot.get_file(pick.file_id)).download_as_bytearray())
                    if not data.startswith(b"\xff\xd8"):
                        raise ValueError("头像不是 JPG")
                    with open(path, "wb") as f:
                        f.write(data)
        except (TelegramError, OSError, ValueError) as e:
            logger.warning("bot %s 同步头像失败: %s", self.id, type(e).__name__)
            with SessionLocal() as db:
                return bool(db.get(Meta, key))
        with SessionLocal() as db:
            row = db.get(Meta, key)
            old = row.value if row else ""
            if name:
                db.merge(Meta(key=key, value=name))
            elif row:
                db.delete(row)
            db.commit()
        if old and old != name:
            try:
                os.remove(os.path.join(config.MEDIA_DIR, os.path.basename(old)))
            except OSError:
                pass
        return bool(name)

    # ---------- 名字 ----------
    def _set_name(self, cid: int, name: str, username: str):
        with SessionLocal() as db:
            row = db.get(Subscriber, (self.id, cid))
            if row:
                row.name, row.username, row.checked_at = name[:255], username[:64], now()
                db.commit()

    async def _read_name(self, cid: int):
        """直接取原始资料，不解析用不到的字段，避免个别用户的特殊资料导致出错。"""
        try:
            c = await self.bot.do_api_request("getChat", api_kwargs={"chat_id": cid})
        except BadRequest as e:
            if "not found" not in e.message.lower():
                raise
            self._set_name(cid, "", "!missing")
            return
        name = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
        self._set_name(cid, name, (c.get("username") or "") if name else "!gone")

    async def fill_names(self, retry: bool = False):
        job = self.names
        if job["running"]:
            return
        job.update(running=True, total=0, done=0, waiting=0)
        try:
            empty = (Subscriber.name == "") if retry else ((Subscriber.name == "") & (Subscriber.username == ""))
            with SessionLocal() as db:
                ids = list(db.scalars(select(Subscriber.chat_id).where(
                    Subscriber.bot_id == self.id,
                    empty | Subscriber.checked_at.is_(None) | (Subscriber.checked_at < now() - timedelta(days=30)),
                ).order_by(desc(Subscriber.created_at), desc(Subscriber.chat_id))))
            job["total"] = len(ids)
            for round_no in range(3):
                again = []
                for cid in ids:
                    try:
                        await self._read_name(cid)
                        job["done"] += 1
                    except RetryAfter as e:
                        again.append(cid)
                        job["waiting"] = int(e.retry_after) + 1
                        await asyncio.sleep(job["waiting"])
                        job["waiting"] = 0
                    except Exception as e:
                        again.append(cid)
                        logger.warning("读取 %s 的名字失败: %r", cid, e)
                    await asyncio.sleep(0.15)
                if not again:
                    break
                ids = again
                if round_no < 2:
                    await asyncio.sleep(10)
        except Exception:
            logger.exception("读取名字出错")
        finally:
            job.update(running=False, waiting=0)
