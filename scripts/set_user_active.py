"""Desativa (ou reativa) qualquer usuário. Desativar corta o acesso na hora e revoga todas as sessões.

Uso: docker compose exec api python scripts/set_user_active.py usuario@empresa.com.br --desativar
     docker compose exec api python scripts/set_user_active.py usuario@empresa.com.br --reativar
"""

import argparse
import logging
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import LoginSession, User
from app.services.security import normalize_email


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("email")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--desativar", action="store_true")
    mode.add_argument("--reativar", action="store_true")
    args = parser.parse_args()
    with Session(get_engine()) as db, db.begin():
        user = db.scalar(select(User).where(User.email == normalize_email(args.email)))
        if user is None:
            raise SystemExit("Usuário não encontrado.")
        user.active = bool(args.reativar)
        if args.desativar:
            db.execute(update(LoginSession).where(LoginSession.user_id == user.id, LoginSession.revoked_at.is_(None))
                       .values(revoked_at=datetime.now(timezone.utc)))
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("prm.audit").info("user_%s user=%s", "deactivated" if args.desativar else "reactivated", user.id)
    print("Usuário desativado e sessões revogadas." if args.desativar else "Usuário reativado.")


if __name__ == "__main__":
    main()
