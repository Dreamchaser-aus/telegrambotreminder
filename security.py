# -*- coding: utf-8 -*-
"""密码、token 加密、登录限次。"""
import base64
import hashlib
import hmac
import logging
import os
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

import config

logger = logging.getLogger("security")

SECRET_KEY = config.SECRET_KEY
SECRET_IS_TEMP = not SECRET_KEY or SECRET_KEY == "change-me-please"
if SECRET_IS_TEMP:
    logger.warning("SECRET_KEY 未设置，本次使用临时随机值；重启后要重新登录，也不能新增 bot")
    SECRET_KEY = secrets.token_urlsafe(48)

_box = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"bot-token:" + SECRET_KEY.encode()).digest()))


def encrypt(token: str) -> str:
    return _box.encrypt(token.encode()).decode()


def decrypt(value: str) -> str:
    """解不开（SECRET_KEY 改过）时返回空字串。"""
    try:
        return _box.decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    return salt.hex() + "$" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def check_password(pw: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex(), digest)


DUMMY_HASH = hash_password(secrets.token_hex(8))    # 账号不存在时也照样计算，避免从耗时猜出账号


class LoginLimit:
    """同一来源对同一账号，10 分钟内最多错 5 次。"""
    def __init__(self, tries: int = 5, window: int = 600):
        self.tries, self.window, self.fails = tries, window, {}

    def blocked(self, key) -> bool:
        cut = time.time() - self.window
        self.fails = {k: v for k, v in ((k, [t for t in v if t > cut]) for k, v in self.fails.items()) if v}
        return len(self.fails.get(key, [])) >= self.tries

    def fail(self, key):
        self.fails.setdefault(key, []).append(time.time())

    def ok(self, key):
        self.fails.pop(key, None)
