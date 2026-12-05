"""Account persistence and atomic invariants, shared by HTTP and local recovery."""

import hashlib
import hmac
import secrets
import time
import uuid
from .config import settings
from .db import connect, one, audit, now, transaction_lock

PUBLIC_FIELDS = (
    "id",
    "username",
    "role",
    "enabled",
    "version",
    "created_at",
    "updated_at",
)


class AccountError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def backoffice_allowed(user):
    owner = settings.backoffice_owner_id
    return not owner or (user["id"] == owner and user["role"] == "owner")


def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return salt.hex() + ":" + digest.hex()


def verify(password, stored):
    salt, digest = stored.split(":")
    actual = hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1
    )
    return hmac.compare_digest(actual.hex(), digest)


def public(user):
    return {k: user[k] for k in PUBLIC_FIELDS}


def lock(db):
    transaction_lock(db, "admin-accounts")


def init_auth():
    # Legacy tables stay empty after migration; old binaries must not authenticate
    # using a stale password if someone rolls the source back accidentally.
    with connect() as db:
        if getattr(db, "postgres", False):
            db.execute("SELECT pg_advisory_xact_lock(7105012)")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS admin_account (
          id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL, password_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS admin_sessions (
          token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS login_failures (address TEXT NOT NULL, stamp REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS login_failure_time ON login_failures(stamp);
        """)
        lock(db)
        old = db.execute(
            "SELECT username,password_hash FROM admin_account LIMIT 1"
        ).fetchone()
        if old and not db.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone():
            stamp = now()
            db.execute(
                "INSERT INTO admin_users VALUES (?,?,?,?,?,1,1,?,?)",
                (
                    "legacy-1",
                    old["username"],
                    old["username"].lower(),
                    old["password_hash"],
                    "owner",
                    stamp,
                    stamp,
                ),
            )
            audit(
                db,
                "admin-user",
                "legacy-1",
                None,
                {"username": old["username"], "role": "owner"},
                "升级单用户账号；密码摘要原样迁移",
            )
        db.execute("DELETE FROM admin_account")
        db.execute("DELETE FROM admin_sessions")
        if db.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone():
            db.execute("DELETE FROM admin_setup")


def initialized():
    return bool(one("SELECT 1 FROM admin_users LIMIT 1"))


def setup_token():
    token = secrets.token_urlsafe(32)
    with connect() as db:
        lock(db)
        if db.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone():
            raise AccountError(
                "已有用户，初始化入口已关闭；请登录管理账号或使用本机恢复命令"
            )
        db.execute(
            "INSERT INTO admin_setup VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET token_hash=excluded.token_hash,expires=excluded.expires",
            (hashlib.sha256(token.encode()).hexdigest(), time.time() + 1800),
        )
    return token


def require_owner(db, actor_id):
    actor = db.execute("SELECT * FROM admin_users WHERE id=?", (actor_id,)).fetchone()
    if not actor or not actor["enabled"] or actor["role"] != "owner":
        raise AccountError("仅账号管理员可以管理用户", 403)
    return actor


def insert(db, username, digest, role):
    if db.execute(
        "SELECT 1 FROM admin_users WHERE username_key=?", (username.lower(),)
    ).fetchone():
        raise AccountError("用户名已存在")
    uid, stamp = uuid.uuid4().hex, now()
    db.execute(
        "INSERT INTO admin_users VALUES (?,?,?,?,?,1,1,?,?)",
        (uid, username, username.lower(), digest, role, stamp, stamp),
    )
    return dict(db.execute("SELECT * FROM admin_users WHERE id=?", (uid,)).fetchone())


def create(username, password, *, role="owner", actor_id=None, token=None):
    if settings.backoffice_owner_id:
        raise AccountError("本部署仅允许指定的后台账号", 403)
    digest = password_hash(password)
    with connect() as db:
        lock(db)
        if actor_id:
            actor = require_owner(db, actor_id)
            reason = "创建用户；操作者=" + actor["username"]
        else:
            if db.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone():
                raise AccountError("系统已初始化，请登录后台")
            if token is not None:
                saved = db.execute("SELECT * FROM admin_setup WHERE id=1").fetchone()
                if (
                    not saved
                    or saved["expires"] <= time.time()
                    or not hmac.compare_digest(
                        saved["token_hash"], hashlib.sha256(token.encode()).hexdigest()
                    )
                ):
                    raise AccountError("初始化码无效或已过期，请在服务器重新生成", 403)
            role, reason = "owner", "创建首位账号管理员"
        user = insert(db, username, digest, role)
        db.execute("DELETE FROM admin_setup")
        audit(db, "admin-user", user["id"], None, public(user), reason)
        return public(user)


def change(
    uid,
    *,
    version=None,
    username=None,
    password="",
    role=None,
    enabled=None,
    actor_id=None,
    current_password=None,
    recovery=False,
):
    if settings.backoffice_owner_id and not recovery and current_password is None:
        raise AccountError("本部署仅允许指定的后台账号", 403)
    digest = password_hash(password) if password else None
    with connect() as db:
        lock(db)
        if not recovery and current_password is None:
            actor = require_owner(db, actor_id)
        else:
            actor = None
        account = db.execute("SELECT * FROM admin_users WHERE id=?", (uid,)).fetchone()
        if not account:
            raise AccountError("用户不存在", 404)
        if current_password is not None and (
            not account["enabled"]
            or not verify(current_password, account["password_hash"])
        ):
            raise AccountError("当前密码不正确", 403)
        if version is not None and version != account["version"]:
            raise AccountError("账号已被其他管理员修改，请刷新后重试")
        next_role = role if role is not None else account["role"]
        next_enabled = int(enabled) if enabled is not None else account["enabled"]
        if (
            account["enabled"]
            and account["role"] == "owner"
            and (not next_enabled or next_role != "owner")
        ):
            owners = db.execute(
                "SELECT count(*) FROM admin_users WHERE enabled=1 AND role='owner'"
            ).fetchone()[0]
            if owners <= 1:
                raise AccountError("必须保留至少一位启用的账号管理员")
        name = username or account["username"]
        duplicate = db.execute(
            "SELECT id FROM admin_users WHERE username_key=? AND id<>?",
            (name.lower(), uid),
        ).fetchone()
        if duplicate:
            raise AccountError("用户名已存在")
        db.execute(
            "UPDATE admin_users SET username=?,username_key=?,password_hash=?,role=?,enabled=?,version=version+1,updated_at=? WHERE id=?",
            (
                name,
                name.lower(),
                digest or account["password_hash"],
                next_role,
                next_enabled,
                now(),
                uid,
            ),
        )
        db.execute("DELETE FROM admin_user_sessions WHERE user_id=?", (uid,))
        updated = db.execute("SELECT * FROM admin_users WHERE id=?", (uid,)).fetchone()
        reason = (
            "本机账号恢复"
            if recovery
            else "更新账号；操作者="
            + (actor["username"] if actor else account["username"])
        )
        audit(
            db,
            "admin-user",
            uid,
            public(account),
            public(updated),
            reason + ("；密码已更改" if password else ""),
        )
        return public(updated)
