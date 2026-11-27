"""Cifra dos segredos TOTP em repouso (AES-256-GCM, autenticada).

As chaves vêm de PRM_MFA_ENCRYPTION_KEYS ou de um arquivo (PRM_MFA_ENCRYPTION_KEYS_FILE, p. ex. Docker secret),
nunca do banco nem do repositório. Formato: "id:base64url(32 bytes)" separados por vírgula; a primeira chave cifra,
todas decifram (rotação sem recadastrar ninguém). O ID do usuário entra como dado associado (AAD): um segredo
copiado para outra conta não decifra.

Gerar uma chave:  python -c "import secrets,base64;print('k1:'+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
"""

from __future__ import annotations

import base64
import os
import re
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class KeysUnavailable(RuntimeError):
    pass


def _raw(settings) -> str:
    if settings.mfa_encryption_keys_file:
        try:
            return Path(settings.mfa_encryption_keys_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return settings.mfa_encryption_keys.get_secret_value().strip()


def keys(settings) -> list[tuple[str, bytes]]:
    parsed = []
    for item in filter(None, (p.strip() for p in _raw(settings).split(","))):
        kid, _, encoded = item.partition(":")
        try:
            key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except ValueError:
            raise KeysUnavailable("Chave de cifra do 2FA inválida.") from None
        if not KEY_ID.match(kid) or len(key) != 32:
            raise KeysUnavailable("Chave de cifra do 2FA inválida (use id:base64 de 32 bytes).")
        parsed.append((kid, key))
    return parsed


def available(settings) -> bool:
    try:
        return bool(keys(settings))
    except KeysUnavailable:
        return False


def _aad(user_id) -> bytes:
    return f"prm-totp:{user_id}".encode()


def encrypt(settings, user_id, secret: str) -> tuple[str, str]:
    current = keys(settings)
    if not current:
        raise KeysUnavailable("Chave de cifra do 2FA não configurada.")
    kid, key = current[0]
    nonce = os.urandom(12)
    blob = nonce + AESGCM(key).encrypt(nonce, secret.encode(), _aad(user_id))
    return kid, base64.urlsafe_b64encode(blob).decode()


def decrypt(settings, user_id, kid: str, token: str) -> str:
    key = dict(keys(settings)).get(kid)
    if key is None:
        raise KeysUnavailable("Chave de cifra do 2FA ausente para este cadastro.")
    blob = base64.urlsafe_b64decode(token)
    return AESGCM(key).decrypt(blob[:12], blob[12:], _aad(user_id)).decode()
