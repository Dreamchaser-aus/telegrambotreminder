# -*- coding: utf-8 -*-
"""群发核心：排队、限速、限流重试、发送记录，以及频道帖子的自动转发。"""
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Awaitable, Callable, List, Optional

from sqlalchemy import delete, desc, select
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError

from db import SessionLocal
from models import Broadcast, BroadcastResult, LinkedChat, User, UserProfile

logger = logging.getLogger("broadcaster")

SEND_GAP = 0.04            # 每条间隔，约每秒 25 条以内（Telegram 建议不超过 30）
KEEP_DETAILS = 50          # 保留最近多少次的收件名单（和记录页显示的次数一致）
MAX_POST_AGE = 3600        # 停机后补收到的旧帖子，超过 1 小时就不再转发
ABORT = re.compile(r"messages? to (be )?(forward|copy|copied)|can't be (forwarded|copied)|protected content|message_id_invalid", re.I)


class AbortBroadcast(Exception):
    """原帖已删除或禁止转发：对所有人都会失败，立即停止。"""


REASONS = (
    ("blocked by the user", "用户拉黑了 bot"),
    ("user is deactivated", "账号已注销"),
    ("bot was kicked", "bot 被移出"),
    ("is not a member", "bot 不在里面"),
    ("chat not found", "Telegram 找不到此用户"),
    ("initiate conversation", "用户没有和 bot 对话过"),
    ("not enough rights", "bot 没有发消息的权限"),
    ("have no rights", "bot 没有发消息的权限"),
    ("timed out", "网络超时，可能其实已收到"),
)


def explain(e: Exception) -> str:
    text = str(e)
    return next((zh for en, zh in REASONS if en in text.lower()), text)[:200]


def utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


class Broadcaster:
    def __init__(self, delay: int = 60):
        self.delay = max(5, delay)      # 至少留几秒，用来收齐同一相册的图片
        self.bot = None
        self._lock = asyncio.Lock()     # 一次只跑一个群发，避免合计超速
        self._tasks = set()             # 保留引用，避免任务被回收
        self._stops = set()

    # ---------- 记录 ----------
    def create(self, **fields) -> int:
        with SessionLocal() as db:
            row = Broadcast(**fields)
            db.add(row)
            db.commit()
            return row.id

    def save(self, bid: int, **fields):
        with SessionLocal() as db:
            row = db.get(Broadcast, bid)
            if row:
                for k, v in fields.items():
                    setattr(row, k, v)
                db.commit()

    def recent(self, limit: int = 50) -> List[dict]:
        with SessionLocal() as db:
            rows = db.scalars(select(Broadcast).order_by(desc(Broadcast.id)).limit(limit)).all()
            detailed = set(db.scalars(select(BroadcastResult.broadcast_id).distinct()))
            return [{
                "id": r.id, "kind": r.kind, "source": r.source_title, "snippet": r.snippet,
                "status": r.status, "note": r.note, "total": r.total, "sent": r.sent,
                "blocked": r.blocked, "failed": r.failed, "details": r.id in detailed, "created_at": utc(r.created_at).isoformat(),
            } for r in rows]

    def progress(self, bid: int, counts: dict, results: list):
        """把人数和这一批的名单一起写入。"""
        with SessionLocal() as db:
            row = db.get(Broadcast, bid)
            for k, v in counts.items():
                setattr(row, k, v)
            for uid, result, reason in results:
                db.merge(BroadcastResult(broadcast_id=bid, chat_id=uid, result=result, reason=reason))
            db.commit()

    def prune(self):
        with SessionLocal() as db:
            keep = db.scalars(select(Broadcast.id).order_by(desc(Broadcast.id)).limit(KEEP_DETAILS)).all()
            if len(keep) == KEEP_DETAILS:
                db.execute(delete(BroadcastResult).where(BroadcastResult.broadcast_id < keep[-1]))
                db.commit()

    def results(self, bid: int) -> List[dict]:
        with SessionLocal() as db:
            rows = db.execute(
                select(BroadcastResult, UserProfile.name, UserProfile.username, LinkedChat.title)
                .outerjoin(UserProfile, UserProfile.chat_id == BroadcastResult.chat_id)
                .outerjoin(LinkedChat, LinkedChat.chat_id == BroadcastResult.chat_id)
                .where(BroadcastResult.broadcast_id == bid)
                .order_by(BroadcastResult.chat_id)
            ).all()
            return [{
                "chat_id": str(r.chat_id), "result": r.result, "reason": r.reason, "name": name or title or "",
                "username": username if username and not username.startswith("!") else "",
            } for r, name, username, title in rows]

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def stop(self, bid: int) -> bool:
        with SessionLocal() as db:
            row = db.get(Broadcast, bid)
            if not row or row.status not in ("pending", "sending"):
                return False
            self._stops.add(bid)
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
                logger.warning("被限流，等待 %s 秒后重试", e.retry_after)
                await asyncio.sleep(float(e.retry_after) + 1)
            except Forbidden as e:
                return uid, "blocked", explain(e)
            except ChatMigrated as e:
                self.migrate(uid, e.new_chat_id)
                uid = e.new_chat_id
            except BadRequest as e:
                if ABORT.search(e.message):
                    raise AbortBroadcast(e.message)
                logger.error("发送给 %s 失败: %s", uid, e)
                return uid, "failed", explain(e)
            except TelegramError as e:
                # 超时等网络错误：可能其实已送达，不重发，避免用户收到两次
                logger.error("发送给 %s 失败: %s", uid, e)
                return uid, "failed", explain(e)
        return uid, "failed", "多次被 Telegram 限流"

    async def run(self, bid: int, targets: List[int], send: Callable[[int], Awaitable]):
        async with self._lock:
            if bid in self._stops:
                self._stops.discard(bid)
                return
            n = {"sent": 0, "blocked": 0, "failed": 0}
            batch = []
            status, note = "done", ""
            self.save(bid, status="sending", total=len(targets))
            try:
                for i, uid in enumerate(targets, 1):
                    if bid in self._stops:
                        status, note = "stopped", "已手动停止"
                        break
                    item = await self._one(uid, send)
                    n[item[1]] += 1
                    batch.append(item)
                    if i % 20 == 0:
                        self.progress(bid, n, batch)
                        batch = []
                    await asyncio.sleep(SEND_GAP)
            except AbortBroadcast as e:
                status, note = "failed", f"原帖已删除或禁止转发（{e}）"[:255]
            except Exception as e:
                logger.exception("群发 %s 出错", bid)
                status, note = "failed", f"程序出错：{e}"[:255]
            finally:
                self._stops.discard(bid)
                try:
                    self.progress(bid, n, batch)
                    self.prune()
                except Exception:
                    logger.exception("保存群发 %s 的名单出错", bid)
                self.save(bid, status=status, note=note, **n)
            logger.info("群发 %s 结束：送达 %s，拉黑 %s，失败 %s", bid, n["sent"], n["blocked"], n["failed"])

    # ---------- 频道 / 群组 ----------
    def see_chat(self, chat, active: bool = True):
        """记下 bot 见到的频道或群组。新频道默认不转发。"""
        kind = "channel" if chat.type == "channel" else "group"
        with SessionLocal() as db:
            row = db.get(LinkedChat, chat.id)
            if not row:
                row = LinkedChat(chat_id=chat.id, kind=kind)
                db.add(row)
            row.title = (chat.title or row.title or str(chat.id))[:255]
            row.active = active
            db.commit()

    def chats(self) -> List[dict]:
        with SessionLocal() as db:
            rows = db.scalars(select(LinkedChat).order_by(LinkedChat.title)).all()
            return [{"id": str(r.chat_id), "kind": r.kind, "title": r.title, "active": r.active, "to_users": r.to_users,
                     "targets": [str(x) for x in json.loads(r.targets)], "mode": r.mode} for r in rows]

    def migrate(self, old: int, new: int):
        """普通群升级为超级群后，ID 会改变。"""
        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.chat_id == old))
            if user:
                if db.scalar(select(User).where(User.chat_id == new)):
                    db.delete(user)
                else:
                    user.chat_id = new
            row = db.get(LinkedChat, old)
            if row:
                if not db.get(LinkedChat, new):
                    db.add(LinkedChat(chat_id=new, kind=row.kind, title=row.title, active=True))
                db.delete(row)
            for ch in db.scalars(select(LinkedChat).where(LinkedChat.kind == "channel")):
                ids = json.loads(ch.targets)
                if old in ids:
                    ch.targets = json.dumps(sorted({new if x == old else x for x in ids}))
            db.commit()

    def forget(self, chat_id: int):
        with SessionLocal() as db:
            row = db.get(LinkedChat, chat_id)
            if row:
                db.delete(row)
            user = db.scalar(select(User).where(User.chat_id == chat_id))
            if user:
                db.delete(user)
            for ch in db.scalars(select(LinkedChat).where(LinkedChat.kind == "channel")):
                ids = json.loads(ch.targets)
                if chat_id in ids:
                    ch.targets = json.dumps([x for x in ids if x != chat_id])
            db.commit()

    # ---------- 频道帖子 ----------
    def on_post(self, post):
        """收到频道新帖：登记并在延迟后转发。同一相册合并成一次。"""
        self.see_chat(post.chat)
        with SessionLocal() as db:
            ch = db.get(LinkedChat, post.chat.id)
            if not ch.to_users and not json.loads(ch.targets):
                return
            q = select(Broadcast).where(Broadcast.source_id == post.chat.id)
            if db.scalar(q.where(Broadcast.first_message_id == post.message_id)):
                return      # 重复收到的更新
            if post.media_group_id:
                album = db.scalar(q.where(Broadcast.album_id == post.media_group_id))
                if album:
                    ids = json.loads(album.message_ids)
                    if album.status == "pending" and post.message_id not in ids:
                        album.message_ids = json.dumps(sorted(ids + [post.message_id]))
                        album.snippet = album.snippet if post.caption is None else post.caption[:200]
                        db.commit()
                    return
            title = ch.title
        old = (datetime.now(timezone.utc) - utc(post.date)).total_seconds() > MAX_POST_AGE
        bid = self.create(
            kind="channel", source_id=post.chat.id, source_title=title,
            message_ids=json.dumps([post.message_id]), first_message_id=post.message_id, album_id=post.media_group_id,
            snippet=(post.text or post.caption or "（图片、视频或其他内容）")[:200],
            status="skipped" if old else "pending", note="停机期间的旧帖子，没有转发" if old else "",
        )
        if not old:
            self.spawn(self.forward(bid, self.delay))

    async def forward(self, bid: int, wait: float):
        await asyncio.sleep(wait)
        with SessionLocal() as db:
            row = db.get(Broadcast, bid)
            if not row or row.status != "pending":
                self._stops.discard(bid)
                return
            source, ids = row.source_id, json.loads(row.message_ids)
            ch = db.get(LinkedChat, source)
            targets = set(json.loads(ch.targets)) if ch else set()
            mode = ch.mode if ch else "forward"
            if ch and ch.to_users:      # 群组只由上面的勾选决定，这里只取个人订阅者
                targets |= {x for x in db.scalars(select(User.chat_id)) if x > 0}
        try:    # 频道绑定的讨论组由 Telegram 自动同步，再发会重复
            targets.discard((await self.bot.get_chat(source)).linked_chat_id)
        except TelegramError as e:
            logger.warning("读取频道资料失败: %s", e)
        if not targets:
            self.save(bid, status="skipped", note="没有转发对象")
            return
        many = len(ids) > 1

        async def send(uid: int):
            if mode == "copy":
                if many:
                    await self.bot.copy_messages(uid, source, ids)
                else:
                    await self.bot.copy_message(uid, source, ids[0])
            elif many:
                await self.bot.forward_messages(uid, source, ids)
            else:
                await self.bot.forward_message(uid, source, ids[0])

        # 群组排在前面，先发完
        await self.run(bid, sorted(targets), send)

    def resume(self):
        """重启后：未开始的转发继续；发到一半的不自动重发，避免重复。"""
        again = []
        with SessionLocal() as db:
            for r in db.scalars(select(Broadcast).where(Broadcast.status.in_(("pending", "sending")))):
                if r.kind == "channel" and r.status == "pending":
                    again.append((r.id, max(5.0, self.delay - (datetime.now(timezone.utc) - utc(r.created_at)).total_seconds())))
                else:
                    r.status, r.note = "interrupted", "程序重启，发送中断，未自动重发"
            db.commit()
        for bid, wait in again:
            self.spawn(self.forward(bid, wait))
