from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import Boolean, Integer, BigInteger, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from db import Base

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
