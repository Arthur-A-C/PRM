"""Redefine a senha de um usuário (uso administrativo no servidor) e revoga todas as sessões dele.

Uso: docker compose exec api python scripts/reset_user_password.py usuario@empresa.com.br
A senha é digitada sem eco (nunca por argumento, para não ficar no histórico do shell) e segue a política atual.
"""

import argparse
import logging
from datetime import datetime, timezone
from getpass import getpass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_engine
from app.models import LoginSession, User
from app.services.security import hash_password, normalize_email, validate_new_password


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("email")
    args = parser.parse_args()
    minimum = get_settings().password_min_length
    password = getpass(f"Nova senha (mínimo {minimum} caracteres): ")
    if password != getpass("Repita a senha: "):
        raise SystemExit("As senhas não coincidem.")
    try:
        validate_new_password(password, minimum)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    with Session(get_engine()) as db, db.begin():
        user = db.scalar(select(User).where(User.email == normalize_email(args.email)))
        if user is None:
            raise SystemExit("Usuário não encontrado.")
        user.password_hash = hash_password(password)
        db.execute(update(LoginSession).where(LoginSession.user_id == user.id, LoginSession.revoked_at.is_(None))
                   .values(revoked_at=datetime.now(timezone.utc)))
        user_id = user.id          # lido antes do commit: depois dele a instância expira e a sessão já fechou
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("prm.audit").info("password_reset_by_admin user=%s sessions_revoked=all", user_id)
    print("Senha redefinida e sessões revogadas.")


if __name__ == "__main__":
    main()
