from .runtime_config import value
import hashlib
import hmac
import secrets

from pymysql.err import IntegrityError

from .db import ident, tx


class UsernameTaken(ValueError):
    pass


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()


def create(username, password, *, session_token=None):
    if not 3 <= len(username) <= 64 or not 12 <= len(password) <= 256:
        raise ValueError("账号 3–64 字符，密码 12–256 字符")
    salt = secrets.token_bytes(16)
    owner_id = ident()
    stored_hash = salt.hex() + ":" + password_hash(password, salt)
    with tx() as cur:
        try:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,%s)", (owner_id, username, stored_hash))
        except IntegrityError as error:
            if error.args[0] == 1062:
                raise UsernameTaken("这个账号已存在，可以直接登录") from None
            raise
        from .priority_cache import stage_user
        stage_user(cur, owner_id, 0, 0)
        if session_token is not None:
            create_session(cur, owner_id, session_token)
    return owner_id


def create_session(cur, owner_id, token):
    cur.execute('SELECT message_priority,priority_version FROM accounts WHERE id=%s AND is_deleted=0', (owner_id,))
    row = cur.fetchone()
    if row:
        from .priority_cache import stage_user
        stage_user(cur, owner_id, row['message_priority'], row['priority_version'])
    cur.execute("INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES (%s,%s,NOW(6)+INTERVAL %s SECOND)",
                (token_hash(token), owner_id, value("LOGIN_SESSION_SECONDS")))


def verify(username, password):
    with tx() as cur:
        cur.execute("SELECT id,password_hash FROM accounts WHERE username=%s AND is_deleted=0", (username,))
        row = cur.fetchone()
    salt, expected = (row["password_hash"] if row else "00" * 16 + ":" + "0" * 128).split(":")
    calculated = password_hash(password, bytes.fromhex(salt))
    return row["id"] if row and hmac.compare_digest(expected, calculated) else None


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def cleanup_sessions():
    """Background bounded expiry cleanup; never on the login request path."""
    with tx() as cur:
        cur.execute('DELETE FROM login_sessions WHERE expires<=NOW(6) ORDER BY expires LIMIT 500')
        return cur.rowcount
