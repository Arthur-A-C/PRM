import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError


_password_hasher = PasswordHasher()


def normalize_email(email: str) -> str:
    return email.strip().casefold()


def hash_password(password: str) -> str:
    if len(password) < 6:
        raise ValueError("A senha deve ter pelo menos 6 caracteres.")
    return _password_hasher.hash(password)


def validate_new_password(password: str, min_length: int) -> None:
    """Política para senhas novas (criação de contas e scripts); não afeta o login de contas existentes."""
    if not min_length <= len(password) <= 1024:
        raise ValueError(f"A senha deve ter entre {min_length} e 1024 caracteres.")
    if len(set(password)) < 4:
        raise ValueError("A senha é repetitiva demais.")


# Hash de uma senha aleatória descartada, usado só para igualar o tempo de resposta do login.
DUMMY_PASSWORD_HASH = _password_hasher.hash(secrets.token_urlsafe(32))


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def secrets_match(stored_hash: str, supplied_value: str) -> bool:
    return secrets.compare_digest(stored_hash, hash_secret(supplied_value))

