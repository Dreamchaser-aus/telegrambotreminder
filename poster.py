# -*- coding: utf-8 -*-
"""发帖账号：用一个有 Premium 的个人账号，以频道名义发帖，并读取浏览数。

只在需要时连线，闲置一分钟就断开。同一份登录资料同时从两台机器连线会被 Telegram 作废，
而部署新版时新旧程序会短暂并存，所以不能一直连着。"""
import asyncio
import io
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from PIL import Image, ImageOps
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest, GetEmojiStickersRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import Channel, DocumentAttributeCustomEmoji, InputMediaUploadedPhoto, MessageEntityBold, MessageEntityCustomEmoji, MessageEntityTextUrl

import config
import security
from db import SessionLocal
from models import Meta
from richtext import parse

logging.getLogger("telethon").setLevel(logging.WARNING)
logger = logging.getLogger("poster")

KEY = "poster"
API_KEY = "poster_api"
IDLE = 60               # 闲置多少秒后断开
LOGIN_TTL = 600         # 登录步骤多久没完成就作废
CONNECT_WAIT = 40
DEAD = "登录已失效，请主管理员重新登录发帖账号"


class PosterError(Exception):
    """确定没有发出去，可以改用别的方式发送。"""


class PosterUnsure(Exception):
    """不确定有没有发出去，不能再发一次。"""


def why(e: Exception) -> str:
    if isinstance(e, errors.FloodWaitError):
        return f"Telegram 限制了操作次数，请 {max(1, -(-e.seconds // 60))} 分钟后再试"
    for kind, text in (
        ((errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError), "账号没有在这个频道发帖的权限"),
        ((errors.ChannelPrivateError, errors.ChannelInvalidError), "账号不在这个频道里"),
        (errors.PremiumAccountRequiredError, "账号没有 Premium"),
        (errors.PhoneNumberInvalidError, "手机号不正确，请带上国家区号，例如 +60"),
        (errors.PhoneNumberBannedError, "这个账号已被 Telegram 停用"),
        (errors.PhoneNumberUnoccupiedError, "这个手机号还没有注册 Telegram"),
        (errors.PhoneCodeInvalidError, "验证码不正确"),
        (errors.PhoneCodeExpiredError, "验证码已过期，请重新开始"),
        (errors.PasswordHashInvalidError, "两步验证密码不正确"),
        (errors.ApiIdInvalidError, "API_ID 或 API_HASH 不正确，请重新填写"),
        ((errors.PhotoExtInvalidError, errors.PhotoInvalidError, errors.PhotoInvalidDimensionsError, errors.ImageProcessFailedError), "Telegram 不接受这张图片，请重新上传 JPG 或 PNG"),
        ((errors.UnauthorizedError, errors.AuthKeyError), DEAD),
    ):
        if isinstance(e, kind):
            return text
    if isinstance(e, (OSError, asyncio.TimeoutError)):
        return "连不上 Telegram，请稍后再试"
    return f"Telegram 没有接受（{type(e).__name__}）"


def to_entities(src: str, alts: dict) -> Tuple[str, list]:
    """换成看得见的文字，并标出 emoji、链接和粗体的位置。Telegram 按 UTF-16 计算位置。"""
    size = lambda s: len(s.encode("utf-16-le")) // 2
    out, marks = [], []

    def add(nodes: list, at: int) -> int:
        for x in nodes:
            start, here = at, len(marks)
            if len(x) > 2:
                at = add(x[2], at)
                if at > start:
                    marks.insert(here, MessageEntityBold(start, at - start) if x[0] == "b" else MessageEntityTextUrl(start, at - start, x[1]))
                continue
            text = alts.get(x[1], "🙂") if x[0] == "ce" else x[1]
            at += size(text)
            out.append(text)
            if x[0] == "ce":
                marks.append(MessageEntityCustomEmoji(start, at - start, int(x[1])))
        return at

    add(parse((src or "").strip()), 0)
    return "".join(out), marks


BAD_PHOTO = (errors.PhotoExtInvalidError, errors.PhotoInvalidError, errors.PhotoInvalidDimensionsError, errors.PhotoSaveFileInvalidError, errors.ImageProcessFailedError)


def read_photo(path: str, redo: bool = False) -> Tuple[bytes, str]:
    """返回 (图片内容, 文件名)。账号发图片只能用 JPG 或 PNG，而且文件名要对应；看内容判断，不看原本的扩展名。
    其他格式（例如 WEBP）转成 JPG。redo：Telegram 不接受原图时，缩小并重新存成 JPG。"""
    with open(path, "rb") as f:
        data = f.read()
    if not redo:
        for head, name in ((b"\xff\xd8\xff", "photo.jpg"), (b"\x89PNG\r\n", "photo.png")):
            if data.startswith(head):
                return data, name
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img).convert("RGBA")
        img.thumbnail((2560, 2560))
        flat = Image.new("RGB", img.size, "white")      # JPG 没有透明，垫白底
        flat.paste(img, mask=img.getchannel("A"))
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=92)
    return out.getvalue(), "photo.jpg"


class Poster:
    def __init__(self):
        self.error = ""
        self._client: Optional[TelegramClient] = None
        self._lock = asyncio.Lock()
        self._idle: Optional[asyncio.Task] = None
        self._channels: Dict[int, Channel] = {}
        self._login: Optional[dict] = None          # {client, phone, hash, step, at}

    # ---------- 资料 ----------
    @property
    def configured(self) -> bool:
        return self.api() is not None

    @staticmethod
    def api() -> Optional[Tuple[int, str]]:
        """后台填写的优先，没有才用环境变量。"""
        with SessionLocal() as db:
            row = db.get(Meta, API_KEY)
        saved = security.decrypt(row.value) if row else ""      # SECRET_KEY 改过就解不开，要重新填写
        if saved:
            api_id, api_hash = saved.split(":")
            return int(api_id), api_hash
        return (int(config.API_ID), config.API_HASH) if config.API_ID and config.API_HASH else None

    async def set_api(self, api_id: str, api_hash: str):
        if security.SECRET_IS_TEMP:
            raise PosterError("请先在 Railway 设置 SECRET_KEY，才能安全保存登录资料")
        if self._load() and self.configured:      # 旧资料解不开时要让他重填
            raise PosterError("请先移除目前的账号")
        await self.cancel()
        with SessionLocal() as db:
            db.merge(Meta(key=API_KEY, value=security.encrypt(f"{api_id}:{api_hash}")))
            db.commit()

    @staticmethod
    def _load() -> Optional[dict]:
        with SessionLocal() as db:
            row = db.get(Meta, KEY)
            return json.loads(row.value) if row else None

    @staticmethod
    def _store(data: Optional[dict]):
        with SessionLocal() as db:
            if data:
                db.merge(Meta(key=KEY, value=json.dumps(data, ensure_ascii=False)))
            else:
                row = db.get(Meta, KEY)
                if row:
                    db.delete(row)
            db.commit()

    @property
    def ready(self) -> bool:
        return self.configured and not self.error and self._load() is not None

    def status(self) -> dict:
        data = self._load()
        api = self.api()
        return {"configured": api is not None, "api_id": str(api[0]) if api else "", "can_login": not security.SECRET_IS_TEMP, "error": self.error, "step": self._login["step"] if self._login else "",
                "account": {k: data.get(k) for k in ("name", "username", "phone", "premium")} if data else None}

    @classmethod
    def _new(cls, session: str = "") -> TelegramClient:
        return TelegramClient(StringSession(session), *cls.api(), receive_updates=False,
                              device_model="TraxSend", app_version="1.0", system_version="Server")

    # ---------- 连线 ----------
    @asynccontextmanager
    async def _use(self):
        """一次只做一件事；用完等一分钟再断开。没有发出去的错误一律变成 PosterError。"""
        async with self._lock:
            if self._idle:
                self._idle.cancel()
                self._idle = None
            try:
                data = self._load()
                if not self.configured or not data:
                    raise PosterError("还没有登录发帖账号")
                if not self._client:
                    session = security.decrypt(data["session"])
                    if not session:
                        self.error = DEAD
                        raise PosterError(DEAD)
                    self._client = self._new(session)
                if not self._client.is_connected():
                    await asyncio.wait_for(self._client.connect(), CONNECT_WAIT)
                yield self._client
                self.error = ""
            except (errors.UnauthorizedError, errors.AuthKeyError) as e:
                logger.warning("发帖账号登录失效: %s", type(e).__name__)
                self.error = DEAD
                raise PosterError(DEAD)
            except (errors.RPCError, OSError, asyncio.TimeoutError, ValueError) as e:
                logger.warning("发帖账号出错: %r", e)
                raise PosterError(why(e))
            finally:
                self._idle = asyncio.create_task(self._sleep())

    async def _sleep(self):
        await asyncio.sleep(IDLE)
        async with self._lock:
            self._idle = None
            await self._drop()

    async def _drop(self):
        client, self._client = self._client, None
        self._channels = {}
        if client:
            await self._bye(client)

    @staticmethod
    async def _bye(client):
        try:
            await asyncio.wait_for(client.disconnect(), 10)
        except Exception as e:
            logger.warning("断开发帖账号时出错: %r", e)

    async def close(self):
        if self._idle:
            self._idle.cancel()
            self._idle = None
        await self.cancel()
        await self._drop()

    # ---------- 登录 ----------
    async def cancel(self):
        login, self._login = self._login, None
        if login:
            login["timer"].cancel()
            await self._bye(login["client"])

    async def _expire(self):
        await asyncio.sleep(LOGIN_TTL)
        login, self._login = self._login, None
        if login:
            await self._bye(login["client"])

    async def start_login(self, phone: str):
        if not self.configured:
            raise PosterError("请先填写 API_ID 和 API_HASH")
        if security.SECRET_IS_TEMP:
            raise PosterError("请先在 Railway 设置 SECRET_KEY，才能安全保存登录资料")
        if self._load() and not self.error:
            raise PosterError("请先移除目前的账号")
        await self.cancel()
        client = self._new()
        try:
            await asyncio.wait_for(client.connect(), CONNECT_WAIT)
            sent = await client.send_code_request(phone)
        except (errors.RPCError, OSError, asyncio.TimeoutError, ValueError, TypeError) as e:
            await self._bye(client)
            raise PosterError(why(e))
        self._login = {"client": client, "phone": phone, "hash": sent.phone_code_hash, "step": "code", "timer": asyncio.create_task(self._expire())}

    async def _step(self, name: str, **kw) -> bool:
        """返回是否已经登录完成；False 表示还要输入两步验证密码。"""
        login = self._login
        if not login or login["step"] != name:
            raise PosterError("登录已过期，请重新开始")
        client = login["client"]
        try:
            await client.sign_in(**kw)
            me = await client.get_me()
        except errors.SessionPasswordNeededError:
            login["step"] = "password"
            return False
        except errors.PhoneCodeExpiredError as e:
            await self.cancel()
            raise PosterError(why(e))
        except (errors.RPCError, OSError, asyncio.TimeoutError, ValueError) as e:
            raise PosterError(why(e))
        data = {**self._about(me), "session": security.encrypt(client.session.save())}
        login["timer"].cancel()
        self._login = None
        async with self._lock:
            await self._drop()
            await self._bye(client)
            self._store(data)
            self.error = ""
        return True

    async def enter_code(self, code: str) -> bool:
        login = self._login or {}
        return await self._step("code", phone=login.get("phone"), code=code, phone_code_hash=login.get("hash"))

    async def enter_password(self, password: str) -> bool:
        return await self._step("password", password=password)

    @staticmethod
    def _about(me) -> dict:
        return {"name": " ".join(x for x in (me.first_name, me.last_name) if x), "username": me.username or "",
                "phone": "••" + (me.phone or "")[-4:], "premium": bool(me.premium)}

    async def refresh(self):
        """重新读取名字和 Premium 状态。"""
        async with self._use() as client:
            me = await client.get_me()
            if me is None:
                self.error = DEAD
                raise PosterError(DEAD)
            data = self._load()
            if data:
                self._store({**data, **self._about(me)})

    async def logout(self):
        try:
            async with self._use() as client:
                await client.log_out()
        except PosterError as e:        # 早已失效也照样移除
            logger.warning("登出发帖账号: %s", e)
        async with self._lock:
            await self._drop()
            self._store(None)
            self.error = ""

    # ---------- 频道 ----------
    async def _find(self, client, chat_id: int, fresh: bool = False) -> Channel:
        """只凭 ID 找不到频道，要先读一次账号的对话列表。"""
        if fresh or chat_id not in self._channels:
            found = {}
            async for d in client.iter_dialogs():
                if isinstance(d.entity, Channel):
                    found[d.id] = d.entity
            self._channels = found
        if chat_id not in self._channels:
            raise PosterError("账号不在这个频道里")
        return self._channels[chat_id]

    async def check_channel(self, chat_id: int):
        """不能发帖就抛出原因。"""
        async with self._use() as client:
            ch = await self._find(client, chat_id, True)
            if not ch.creator and not (ch.admin_rights and ch.admin_rights.post_messages):
                raise PosterError("账号没有在这个频道发帖的权限")

    @staticmethod
    async def _real_alts(client, ids: List[int]) -> Dict[str, str]:
        """每个 Premium emoji 对应的普通 emoji。文字里放的不是这一个，Telegram 就会忽略 Premium emoji。"""
        out = {}
        for i in range(0, len(ids), 100):
            for doc in await client(GetCustomEmojiDocumentsRequest(document_id=ids[i:i + 100])):
                alt = next((a.alt for a in getattr(doc, "attributes", ()) if isinstance(a, DocumentAttributeCustomEmoji)), "")
                if alt:
                    out[str(doc.id)] = alt
        return out

    async def post(self, chat_id: int, ids: List[int], build: Callable[[dict], Tuple[str, list]], path: Optional[str]) -> Tuple[int, bool]:
        """ids：文案里的 Premium emoji；build：给它正确的普通 emoji，返回 (文字, 标记)。返回 (帖子编号, Premium emoji 是否保留)。"""
        async with self._use() as client:
            ch = await self._find(client, chat_id)
            try:
                real = await self._real_alts(client, ids) if ids else {}
            except errors.RPCError as e:    # 查不到就用后台已有的资料，照常发
                logger.warning("读取 emoji 资料失败: %r", e)
                real = {}
            text, marks = build(real)
            if not path or not os.path.exists(path):
                m = await self._final(client.send_message(ch, text, parse_mode=None, formatting_entities=marks))
            else:
                for redo in (False, True):
                    media = await self._upload(client, path, redo)
                    try:
                        m = await self._final(client.send_file(ch, media, caption=text, parse_mode=None, formatting_entities=marks))
                        break
                    except BAD_PHOTO as e:      # 明确拒绝了这张图，帖子没有发出去，可以换一种格式再发
                        if redo:
                            raise
                        logger.warning("Telegram 不接受原图，转成 JPG 再试: %r", e)
            has = lambda found: any(isinstance(e, MessageEntityCustomEmoji) for e in found or ())
            return m.id, not has(marks) or has(m.entities)

    @staticmethod
    async def _upload(client, path: str, redo: bool) -> InputMediaUploadedPhoto:
        """图片先单独上传：这一步失败时帖子肯定还没发出去。"""
        try:
            data, name = await asyncio.to_thread(read_photo, path, redo)
        except Exception as e:
            logger.warning("读不到图片: %r", e)
            raise PosterError("图片读不到，请重新上传 JPG 或 PNG")
        return InputMediaUploadedPhoto(await asyncio.wait_for(client.upload_file(data, file_name=name), 180))

    @staticmethod
    async def _final(sending):
        """真正发出的那一步。分清「Telegram 明确拒绝」和「可能已经发出」。"""
        try:
            return await asyncio.wait_for(sending, 90)
        except errors.ServerError as e:
            raise PosterUnsure(type(e).__name__)
        except errors.RPCError:
            raise                   # Telegram 明确拒绝
        except Exception as e:      # 断线、超时
            raise PosterUnsure(type(e).__name__)

    async def has_emoji(self, chat_id: int, mid: int) -> bool:
        """重新读取帖子，看 Premium emoji 还在不在。"""
        async with self._use() as client:
            m = await client.get_messages(await self._find(client, chat_id), ids=mid)
            return any(isinstance(e, MessageEntityCustomEmoji) for e in (m and m.entities) or ())

    async def bot_picture(self, username: str) -> Optional[Tuple[bytes, str]]:
        """bot 的简介图片（在 BotFather 设置的），可能是 MP4 动画。返回 (内容, 类型)，没有设置时返回 None。bot 自己读不到。"""
        async with self._use() as client:
            info = (await client(GetFullUserRequest("@" + username))).full_user.bot_info
            moving = getattr(info, "description_document", None)
            found = moving or getattr(info, "description_photo", None)
            if not found or getattr(moving, "size", 0) > 15 * 1024 * 1024:
                return None
            data = await asyncio.wait_for(client.download_media(found, file=bytes), 60)
            return (data, "video/mp4" if moving else "image/jpeg") if data else None

    async def emoji_packs(self) -> List[dict]:
        """这个账号加入过的 Premium emoji 包。"""
        async with self._use() as client:
            found = await client(GetEmojiStickersRequest(hash=0))
            return [{"name": s.short_name, "title": s.title, "count": s.count} for s in getattr(found, "sets", ())]

    async def views(self, chat_id: int, ids: Iterable[int]) -> List[Tuple[int, Optional[int], Optional[int]]]:
        """返回 [(帖子编号, 浏览数, 转发数)]。只读取，不会增加浏览数。"""
        async with self._use() as client:
            ch = await self._find(client, chat_id)
            found = await client.get_messages(ch, ids=list(ids))
            return [(m.id, m.views, m.forwards) for m in found if m]


poster = Poster()
