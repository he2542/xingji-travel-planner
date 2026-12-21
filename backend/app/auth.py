import hashlib
import hmac
import re
import secrets


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if not 3 <= len(email) <= 254 or not re.fullmatch(r'[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+', email):
        raise ValueError('邮箱格式不正确')
    return email


def generate_email_code() -> str:
    return f'{secrets.randbelow(1_000_000):06d}'


def hash_email_code(email: str, purpose: str, code: str) -> str:
    return hashlib.sha256(f'{purpose}:{normalize_email(email)}:{code.strip()}'.encode()).hexdigest()


def validate_password(password: str) -> str:
    if not 8 <= len(password) <= 128 or not password.strip():
        raise ValueError('密码须为 8–128 个字符且不能全为空白')
    return password


def default_username(email: str, username: str = '') -> str:
    return (username.strip() or email.partition('@')[0])[:40]


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _derive(validate_password(password), salt)
    return '$'.join(('scrypt', salt.hex(), digest.hex()))


def verify_password(password: str, password_hash: str | None) -> bool:
    if password_hash is None:
        # Keep the same scrypt cost when the email is unknown.
        _derive(password, secrets.token_bytes(16))
        return False
    try:
        scheme, salt_hex, digest_hex = password_hash.split('$')
        salt, digest = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
    except ValueError:
        return False
    if scheme != 'scrypt' or len(salt) != 16 or len(digest) != 32:
        return False
    return hmac.compare_digest(_derive(password, salt), digest)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()


def generate_session_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)
