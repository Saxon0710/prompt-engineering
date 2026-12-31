"""Local accounts, permissions, and audit events for team workspaces."""

import re
from collections import OrderedDict
from functools import lru_cache
from threading import Lock
from time import monotonic
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from storage import accounts, audit_events, record_audit, schema_versions, utc_now


ROLES = {"admin": "管理员", "editor": "编辑员", "reviewer": "评审员", "publisher": "发布员"}
PASSWORD_METHOD = "scrypt:32768:8:1"
PERMISSIONS = {
    "admin": {"read", "edit", "review", "release", "manage"},
    "editor": {"read", "edit"},
    "reviewer": {"review"},
    "publisher": {"read", "release"},
}


def username_value(value):
    return value.strip().lower() if isinstance(value, str) else ""


def valid_username(value):
    return re.fullmatch(r"[a-z][a-z0-9._-]{0,47}", value) is not None


@lru_cache(maxsize=1)
def dummy_hash():
    return generate_password_hash(uuid4().hex, method=PASSWORD_METHOD)


class LoginThrottle:
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def allow(self, username, address):
        now = monotonic()
        keys = (("address", address, 40), ("user", username_value(username)[:48], 8))
        with self.lock:
            for kind, value, limit in keys:
                key = (kind, value)
                started, count = self.entries.pop(key, (now, 0))
                if now - started >= 60:
                    started, count = now, 0
                self.entries[key] = (started, count + 1)
                if len(self.entries) > 2048:
                    self.entries.popitem(last=False)
                if count >= limit:
                    return False
        return True


class TeamAccounts:
    def __init__(self, store):
        self.store = store
        self.engine = store.engine

    def enabled(self):
        with self.engine.connect() as conn:
            return conn.scalar(select(accounts.c.username).limit(1)) is not None

    def get(self, username, conn=None):
        if not valid_username(username):
            return None
        if conn is None:
            with self.engine.connect() as connection:
                return self.get(username, connection)
        return conn.execute(select(accounts).where(accounts.c.username == username)).mappings().one_or_none()

    def authenticate(self, username, password):
        account = self.get(username_value(username))
        if not 15 <= len(password) <= 256:
            return None
        fallback = dummy_hash()
        if not check_password_hash(account["password_hash"] if account else fallback, password):
            return None
        return account if account is not None and account["active"] else None

    def session_account(self, username, revision):
        account = self.get(username_value(username))
        return account if account is not None and account["active"] and account["session_revision"] == revision else None

    def require(self, account, permission):
        if account is None or permission not in PERMISSIONS.get(account["role"], set()):
            raise ValueError("此操作需要有相应权限的账号。")

    def create(self, username, password, role, *, actor=None):
        username = username_value(username)
        if not valid_username(username):
            raise ValueError("账号须以字母开头，最多 48 个英文字母、数字、点、下划线或连字符。")
        if role not in ROLES:
            raise ValueError("请选择有效的账号角色。")
        if not 15 <= len(password) <= 256:
            raise ValueError("密码长度须在 15 至 256 个字符之间。")
        password_hash = generate_password_hash(password, method=PASSWORD_METHOD)
        try:
            with self.engine.begin() as conn:
                conn.execute(schema_versions.update().where(schema_versions.c.version == 1).values(version=1))
                exists = conn.scalar(select(accounts.c.username).limit(1)) is not None
                if exists:
                    self.require(self.active_account(actor, conn), "manage")
                elif role != "admin":
                    raise ValueError("第一个账号须为管理员。")
                conn.execute(accounts.insert().values(username=username, role=role, password_hash=password_hash,
                                                      active=True, session_revision=uuid4().hex, created_at=utc_now()))
                record_audit(conn, actor or username, "account_created", username=username, role=role)
        except IntegrityError:
            raise ValueError("该账号已存在。") from None
        return username

    def active_account(self, username, conn):
        account = self.get(username, conn) if username is not None else None
        return account if account is not None and account["active"] else None

    def set_active(self, username, active, actor):
        if username == actor:
            raise ValueError("请由另一位管理员管理你的账号状态。")
        with self.engine.begin() as conn:
            conn.execute(schema_versions.update().where(schema_versions.c.version == 1).values(version=1))
            self.require(self.active_account(actor, conn), "manage")
            account = self.get(username, conn)
            if account is None:
                raise LookupError("找不到账号。")
            if account["active"] == active:
                return
            conn.execute(accounts.update().where(accounts.c.username == username).values(active=active, session_revision=uuid4().hex))
            record_audit(conn, actor, "account_status_changed", username=username, active=active)

    def list_users(self):
        with self.engine.connect() as conn:
            query = select(accounts.c.username, accounts.c.role, accounts.c.active).order_by(accounts.c.username)
            return conn.execute(query).mappings().all()

    def audit_page(self, page):
        query = select(audit_events).order_by(audit_events.c.created_at.desc(), audit_events.c.id.desc())
        return self.store.page(query, page)
