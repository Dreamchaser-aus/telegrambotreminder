# -*- coding: utf-8 -*-
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


def now():
    return datetime.now(timezone.utc)


def utc(dt: datetime) -> datetime:
    """SQLite 读出来不带时区，统一补成 UTC。"""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# ================= 多 bot 版的表 =================
class Meta(Base):
    __tablename__ = "app_meta"
    key: Mapped[str]   = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Bot(Base):
    __tablename__ = "bots"
    id: Mapped[int]         = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int]      = mapped_column(BigInteger, unique=True)       # bot 自己的 Telegram ID
    name: Mapped[str]       = mapped_column(String(80))                    # 后台显示的品牌名
    username: Mapped[str]   = mapped_column(String(64), default="")
    token_enc: Mapped[str]  = mapped_column(Text, default="")              # 加密的 token；空 = 用环境变量 BOT_TOKEN
    enabled: Mapped[bool]   = mapped_column(Boolean, default=True)
    start_text: Mapped[str] = mapped_column(Text, default="")
    stop_text: Mapped[str]  = mapped_column(Text, default="")
    none_text: Mapped[str]  = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Account(Base):
    """同事账号。主管理员用环境变量 ADMIN_USER / ADMIN_PASS，不在这里。"""
    __tablename__ = "accounts"
    id: Mapped[int]        = mapped_column(Integer, primary_key=True)
    username: Mapped[str]  = mapped_column(String(64), unique=True)
    pw_hash: Mapped[str]   = mapped_column(String(255))
    enabled: Mapped[bool]  = mapped_column(Boolean, default=True)
    version: Mapped[int]   = mapped_column(Integer, default=1)             # 改密码后 +1，旧登录失效
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AccountBot(Base):
    __tablename__ = "account_bots"
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    bot_id: Mapped[int]     = mapped_column(Integer, primary_key=True, autoincrement=False)


class Subscriber(Base):
    __tablename__ = "subscribers"
    bot_id: Mapped[int]    = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]   = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    name: Mapped[str]      = mapped_column(String(255), default="")
    username: Mapped[str]  = mapped_column(String(64), default="")         # 没有名字时存原因：!gone / !missing
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class Chat(Base):
    """某个 bot 所在的频道 / 群组。"""
    __tablename__ = "bot_chats"
    bot_id: Mapped[int]    = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]   = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str]      = mapped_column(String(10))                     # channel / group
    title: Mapped[str]     = mapped_column(String(255), default="")
    active: Mapped[bool]   = mapped_column(Boolean, default=True)
    to_users: Mapped[bool] = mapped_column(Boolean, default=False)         # 频道新帖自动转给订阅者
    targets: Mapped[str]   = mapped_column(Text, default="[]")             # 频道新帖自动转给这些群组
    mode: Mapped[str]      = mapped_column(String(10), default="forward")  # forward / copy


class Member(Base):
    """频道 / 群组的成员记录。Telegram 不提供旧成员名单，所以只有开始记录之后的变动和主动检查过的人。"""
    __tablename__ = "members"
    bot_id: Mapped[int]   = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]  = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int]  = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str]     = mapped_column(String(255), default="")
    username: Mapped[str] = mapped_column(String(64), default="")
    inside: Mapped[bool]  = mapped_column(Boolean, default=True)
    joined_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)   # 空 = 检查时已在里面
    left_at: Mapped[Optional[datetime]]   = mapped_column(DateTime(timezone=True), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int]     = mapped_column(Integer, primary_key=True)
    bot_id: Mapped[int] = mapped_column(Integer, index=True)
    text: Mapped[str]   = mapped_column(Text, default="")
    image: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class MessageButtons(Base):
    """消息的 inline button。单独一张表，不改动 messages。"""
    __tablename__ = "message_buttons"
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    bot_id: Mapped[int]     = mapped_column(Integer, index=True)
    buttons: Mapped[str]    = mapped_column(Text, default="[]")            # 格式同 Reply.buttons


class EmojiPack(Base):
    """后台可以选用的 Premium emoji 包。文件 ID 只对各自的 bot 有效，所以按 bot 存。"""
    __tablename__ = "emoji_packs"
    bot_id: Mapped[int]  = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str]    = mapped_column(String(64), primary_key=True)
    title: Mapped[str]   = mapped_column(String(128), default="")
    items: Mapped[str]   = mapped_column(Text, default="[]")               # JSON：[[emoji ID, 普通 emoji, 预览图 file_id]]


class StickerPack(Base):
    """后台可以选用的贴纸包。文件 ID 只对各自的 bot 有效，所以按 bot 存。"""
    __tablename__ = "sticker_packs"
    bot_id: Mapped[int]  = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str]    = mapped_column(String(64), primary_key=True)
    title: Mapped[str]   = mapped_column(String(128), default="")
    items: Mapped[str]   = mapped_column(Text, default="[]")               # JSON：[{uid, set, file, thumb, emoji, premium, tgs}]


class MessageSticker(Base):
    """消息附带的贴纸。贴纸在 Telegram 是单独一条，place 决定排在帖子前面还是后面。"""
    __tablename__ = "message_stickers"
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    bot_id: Mapped[int]     = mapped_column(Integer, index=True)
    data: Mapped[str]       = mapped_column(Text)                          # JSON：StickerPack 的一项，加上 place


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[int]        = mapped_column(Integer, primary_key=True)
    bot_id: Mapped[int]    = mapped_column(Integer, index=True)
    hour: Mapped[int]      = mapped_column(Integer)
    minute: Mapped[int]    = mapped_column(Integer)
    message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 空 = 每次随机抽一条
    to_users: Mapped[bool] = mapped_column(Boolean, default=False)
    targets: Mapped[str]   = mapped_column(Text, default="[]")             # 群组和频道


class Reply(Base):
    """/start、/stop 的自动回复。没有这一行时，用 bots 表里的文字。"""
    __tablename__ = "replies"
    bot_id: Mapped[int]  = mapped_column(Integer, primary_key=True, autoincrement=False)
    kind: Mapped[str]    = mapped_column(String(10), primary_key=True)     # start / stop / none
    text: Mapped[str]    = mapped_column(Text, default="")
    image: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    buttons: Mapped[str] = mapped_column(Text, default="[]")               # JSON：[[{"text","url"} 或 {"text","action"}]]


class ScheduleVia(Base):
    """有这一行的排程：先发到这个频道，再从频道转发给其他对象，浏览数会累计在频道帖子上。"""
    __tablename__ = "schedule_via"
    schedule_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    bot_id: Mapped[int]      = mapped_column(Integer, index=True)
    chat_id: Mapped[int]     = mapped_column(BigInteger)


class Send(Base):
    __tablename__ = "sends"
    id: Mapped[int]         = mapped_column(Integer, primary_key=True)
    bot_id: Mapped[int]     = mapped_column(Integer, index=True)
    kind: Mapped[str]       = mapped_column(String(10))                    # schedule / manual / channel
    actor: Mapped[str]      = mapped_column(String(64), default="")        # 手动群发的操作人
    source_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    source_title: Mapped[str] = mapped_column(String(255), default="")
    message_ids: Mapped[str]  = mapped_column(Text, default="[]")
    first_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    album_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    snippet: Mapped[str]    = mapped_column(String(200), default="")
    status: Mapped[str]     = mapped_column(String(12), default="pending")
    note: Mapped[str]       = mapped_column(String(255), default="")
    total: Mapped[int]      = mapped_column(Integer, default=0)
    sent: Mapped[int]       = mapped_column(Integer, default=0)
    blocked: Mapped[int]    = mapped_column(Integer, default=0)
    failed: Mapped[int]     = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SendResult(Base):
    __tablename__ = "send_results"
    send_id: Mapped[int]  = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]  = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    result: Mapped[str]   = mapped_column(String(10))
    reason: Mapped[str]   = mapped_column(String(200), default="")


class SendPost(Base):
    """某次发送在频道里留下的帖子，用来显示浏览数。"""
    __tablename__ = "send_posts"
    send_id: Mapped[int]    = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]    = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    bot_id: Mapped[int]     = mapped_column(Integer, index=True)
    message_id: Mapped[int] = mapped_column(BigInteger)
    views: Mapped[Optional[int]]    = mapped_column(Integer, nullable=True)     # 空 = 还没读到
    forwards: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


# ================= 单 bot 版的旧表：只在搬迁时读取，不再写入 =================
class User(Base):
    __tablename__ = "users"

    id: Mapped[int]       = mapped_column(Integer, primary_key=True, index=True)
    chat_id: Mapped[int]  = mapped_column(BigInteger, unique=True, index=True)
    # 关键：存 UTC 带时区，显示时再转到 TZ
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


class LinkedChat(Base):
    """bot 所在的频道 / 群组。频道默认不转发，要在后台打开。"""
    __tablename__ = "linked_chats"

    chat_id: Mapped[int]   = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str]      = mapped_column(String(10))               # channel / group
    title: Mapped[str]     = mapped_column(String(255), default="")
    active: Mapped[bool]   = mapped_column(Boolean, default=True)    # bot 是否还在里面
    to_users: Mapped[bool] = mapped_column(Boolean, default=False)   # 频道：转给订阅者
    targets: Mapped[str]   = mapped_column(Text, default="[]")       # 频道：转给哪些群组（JSON）
    mode: Mapped[str]      = mapped_column(String(10), default="forward")  # forward 显示来源 / copy 隐藏来源


class Broadcast(Base):
    """每次群发一行：定时、手动、频道转发。"""
    __tablename__ = "broadcasts"

    id: Mapped[int]         = mapped_column(Integer, primary_key=True)
    kind: Mapped[str]       = mapped_column(String(10))              # schedule / manual / channel
    source_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    source_title: Mapped[str] = mapped_column(String(255), default="")
    message_ids: Mapped[str]  = mapped_column(Text, default="[]")    # JSON，相册会有多条
    first_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    album_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    snippet: Mapped[str]    = mapped_column(String(200), default="")
    # pending / sending / done / stopped / interrupted / failed / skipped
    status: Mapped[str]     = mapped_column(String(12), default="pending")
    note: Mapped[str]       = mapped_column(String(255), default="")
    total: Mapped[int]      = mapped_column(Integer, default=0)
    sent: Mapped[int]       = mapped_column(Integer, default=0)
    blocked: Mapped[int]    = mapped_column(Integer, default=0)
    failed: Mapped[int]     = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class UserProfile(Base):
    """订阅者在 Telegram 的名字。单独一张表，不改动原来的 users 表。"""
    __tablename__ = "user_profiles"

    chat_id: Mapped[int]  = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str]     = mapped_column(String(255), default="")   # 空 = 读取不到
    username: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class BroadcastResult(Base):
    """每次群发里每个人的结果。只保留最近 50 次，避免越积越多。"""
    __tablename__ = "broadcast_results"

    broadcast_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    chat_id: Mapped[int]      = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    result: Mapped[str]       = mapped_column(String(10))               # sent / blocked / failed
    reason: Mapped[str]       = mapped_column(String(200), default="")
