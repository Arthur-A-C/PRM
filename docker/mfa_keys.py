"""Chaves do 2FA (AES-256-GCM dos segredos TOTP) guardadas como Docker secret.

Nunca imprime o valor de uma chave: só o ID e uma impressão digital curta (SHA-256 do valor), suficiente para
conferir que o cofre e o servidor têm a mesma chave.

  python docker/mfa_keys.py gerar     secrets/prm_mfa_keys          # primeira chave (k1); recusa sobrescrever
  python docker/mfa_keys.py rotacionar secrets/prm_mfa_keys         # nova chave na frente; as antigas só decifram
  python docker/mfa_keys.py impressao secrets/prm_mfa_keys          # IDs + impressões digitais
  python docker/mfa_keys.py remover   secrets/prm_mfa_keys k1       # tira uma chave antiga (só após conferir o banco)

No contêiner da API, para conferir que toda chave usada no banco está disponível:
  docker compose exec api python docker/mfa_keys.py conferir /run/secrets/prm_mfa_keys
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import sys
from pathlib import Path

KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def parse(text: str) -> list[tuple[str, str]]:
    items = []
    for raw in filter(None, (p.strip() for p in text.strip().split(","))):
        kid, _, value = raw.partition(":")
        key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if not KEY_ID.match(kid) or len(key) != 32:
            raise SystemExit(f"Chave inválida no arquivo (id {kid!r}).")
        items.append((kid, value))
    if len({kid for kid, _ in items}) != len(items):
        raise SystemExit("IDs de chave repetidos no arquivo.")
    return items


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def write(path: Path, items: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(",".join(f"{kid}:{value}" for kid, value in items) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o400)
    except OSError:
        pass
    if path.exists():
        os.chmod(path, 0o600)
    os.replace(tmp, path)


def new_value() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def show(items) -> None:
    for position, (kid, value) in enumerate(items):
        role = "cifra e decifra" if position == 0 else "só decifra"
        print(f"{kid}  impressão={fingerprint(value)}  ({role})")


def main(argv: list[str]) -> None:
    if len(argv) < 3:
        raise SystemExit(__doc__)
    command, path = argv[1], Path(argv[2])
    if command == "gerar":
        if path.exists():
            raise SystemExit("O arquivo já existe; use 'rotacionar' para adicionar uma chave.")
        write(path, [("k1", new_value())])
    elif command == "rotacionar":
        items = parse(path.read_text(encoding="utf-8"))
        number = max((int(k[1:]) for k, _ in items if re.fullmatch(r"k\d+", k)), default=0) + 1
        write(path, [(f"k{number}", new_value()), *items])
    elif command == "remover":
        items = parse(path.read_text(encoding="utf-8"))
        kid = argv[3]
        if len(items) == 1 or kid == items[0][0]:
            raise SystemExit("Não é possível remover a chave que cifra (a primeira) nem a única chave.")
        write(path, [item for item in items if item[0] != kid])
    elif command == "conferir":
        items = parse(path.read_text(encoding="utf-8"))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from sqlalchemy import func, select
        from sqlalchemy.orm import Session
        from app.db import get_engine
        from app.models import UserMFA
        with Session(get_engine()) as db:
            used = dict(db.execute(select(UserMFA.key_id, func.count()).group_by(UserMFA.key_id)).all())
        missing = sorted(set(used) - {kid for kid, _ in items})
        for kid, count in sorted(used.items()):
            print(f"banco: {count} segredo(s) com {kid}")
        if missing:
            raise SystemExit(f"FALTAM chaves usadas no banco: {', '.join(missing)} — restaure-as do cofre.")
        print("OK: todas as chaves usadas no banco estão disponíveis.")
    elif command != "impressao":
        raise SystemExit(__doc__)
    show(parse(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main(sys.argv)
