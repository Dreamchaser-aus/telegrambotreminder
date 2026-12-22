# -*- coding: utf-8 -*-
"""把单 bot 版的数据搬进多 bot 版的新表。旧表和旧文件只读不改，随时可以退回旧版。"""
import json
import logging
import os
from datetime import datetime

from sqlalchemy import desc, select

import config
from db import SessionLocal
from models import (Bot, Broadcast, BroadcastResult, Chat, LinkedChat, Message, Meta, Schedule, Send, SendResult,
                    Subscriber, User, UserProfile, now, utc)

logger = logging.getLogger("migrate")

MONOAUD = {
    "start_text": "✅ Cheers for jumpin’ on the MONOAUD Bot, mate! We’ll sling ya the latest promos as soon as they drop — stay tuned for the good stuff！",
    "stop_text": "✅ You’ve unsubscribed from the MONOAUD Bot. No worries, mate — you can rejoin anytime to catch our latest promos and offers!",
    "none_text": "❌ G’day mate 👋 You haven’t joined the MONOAUD Bot yet! Subscribe now to get the latest promos, free chips, and hot offers straight to your Telegram. Don’t miss out!",
}


def _file(path: str, key: str, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:     # 文件坏了就报错停下，不要悄悄丢数据
        data = json.load(f)
    return data.get(key, default) if isinstance(data, dict) else data


def _copy(db):
    bot = Bot(tg_id=int(config.BOT_TOKEN.split(":")[0]), name="MONOAUD", **MONOAUD)
    db.add(bot)
    db.flush()

    users = {u.chat_id: u.created_at or now() for u in db.scalars(select(User))}
    if not users:
        users = {int(x): now() for x in _file(config.USER_FILE, "users", [])}
    profiles = {p.chat_id: p for p in db.scalars(select(UserProfile))}
    for cid, created in users.items():
        if cid > 0:
            p = profiles.get(cid)
            db.add(Subscriber(bot_id=bot.id, chat_id=cid, created_at=created, name=p.name if p else "",
                              username=p.username if p else "", checked_at=p.updated_at if p else None))

    chats = {}
    for c in db.scalars(select(LinkedChat)):
        chats[c.chat_id] = Chat(bot_id=bot.id, chat_id=c.chat_id, kind=c.kind, title=c.title, active=c.active,
                                to_users=c.to_users, targets=c.targets, mode=c.mode)
    groups = sorted(cid for cid in users if cid < 0)      # 以前在群里 /start 的群组，继续收定时发送
    for cid in groups:
        if cid not in chats:
            p = profiles.get(cid)
            chats[cid] = Chat(bot_id=bot.id, chat_id=cid, kind="group", title=(p and p.name) or str(cid))
    db.add_all(chats.values())

    for g in _file(config.GROUPS_FILE, "groups", []):
        db.add(Message(bot_id=bot.id, text=g.get("message") or "", image=os.path.basename(g["image"]) if g.get("image") else None))
        db.flush()      # 保持原来的顺序
    times = {(int(s.get("hour", 9)), int(s.get("minute", 0))) for s in _file(config.SCHEDULES_FILE, "schedules", config.SCHEDULES_DEFAULT)}
    for hour, minute in sorted(times):
        db.add(Schedule(bot_id=bot.id, hour=hour, minute=minute, to_users=True, targets=json.dumps(groups)))

    for old in reversed(db.scalars(select(Broadcast).order_by(desc(Broadcast.id)).limit(50)).all()):
        live = old.status in ("pending", "sending")
        new = Send(bot_id=bot.id, kind=old.kind, source_id=old.source_id, source_title=old.source_title, message_ids=old.message_ids,
                   first_message_id=old.first_message_id, album_id=old.album_id, snippet=old.snippet,
                   status="interrupted" if live else old.status, note="系统升级时中断，未自动重发" if live else old.note,
                   total=old.total, sent=old.sent, blocked=old.blocked, failed=old.failed, created_at=old.created_at)
        db.add(new)
        db.flush()
        for r in db.scalars(select(BroadcastResult).where(BroadcastResult.broadcast_id == old.id)):
            db.add(SendResult(send_id=new.id, chat_id=r.chat_id, result=r.result, reason=r.reason))
    db.add(Meta(key="multi_bot", value=json.dumps({"bot_id": bot.id, "at": now().isoformat()})))
    logger.info("✅ 已搬迁：%s 位订阅者，%s 个频道和群组", sum(1 for x in users if x > 0), len(chats))


def _catch_up(db, mark):
    """曾退回旧版又再升级时，补上那段时间在旧版的订阅和退订。"""
    bot_id, at = mark["bot_id"], datetime.fromisoformat(mark["at"])
    if not db.get(Bot, bot_id):
        return
    old = {u.chat_id: utc(u.created_at) for u in db.scalars(select(User)) if u.chat_id > 0}
    if not old:
        return
    have = {s.chat_id: s for s in db.scalars(select(Subscriber).where(Subscriber.bot_id == bot_id))}
    added = [cid for cid, t in old.items() if t > at and cid not in have]
    gone = [s for cid, s in have.items() if utc(s.created_at) <= at and cid not in old]
    for cid in added:
        db.add(Subscriber(bot_id=bot_id, chat_id=cid, created_at=old[cid]))
    for s in gone:
        db.delete(s)
    if added or gone:
        logger.info("补上旧版期间的变动：新增 %s，退订 %s", len(added), len(gone))


def migrate():
    """全部在同一个事务里：中途出错就整个撤销，不会留下一半的数据。"""
    with SessionLocal() as db, db.begin():
        mark = db.get(Meta, "multi_bot")
        if mark:
            _catch_up(db, json.loads(mark.value))
        elif config.BOT_TOKEN:
            _copy(db)
