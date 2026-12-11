"""Tokens de automação do PRM Intelligence (n8n). O token age como o funcionário indicado, só nos escopos dados.

  python scripts/intelligence_service_token.py criar --email gestor@empresa --nome "n8n resumo diário" --escopos resumo,entregar
  python scripts/intelligence_service_token.py listar
  python scripts/intelligence_service_token.py revogar --id <uuid>

O token aparece UMA vez na criação; guarde-o como credencial no n8n (nunca no Git). No banco fica só o hash.
Escopos: tarefas, reunioes, negociacoes, resumo, emails, entregar.
"""
import argparse
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import User
from app.models.intelligence import IntelligenceServiceToken
from app.routers.intelligence_automation import SCOPES, token_hash


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    create = sub.add_parser("criar")
    create.add_argument("--email", required=True)
    create.add_argument("--nome", required=True)
    create.add_argument("--escopos", required=True)
    sub.add_parser("listar")
    revoke = sub.add_parser("revogar")
    revoke.add_argument("--id", required=True)
    args = parser.parse_args()
    with Session(get_engine()) as db:
        if args.cmd == "criar":
            scopes = {s.strip() for s in args.escopos.split(",") if s.strip()}
            if not scopes or scopes - SCOPES:
                raise SystemExit(f"Escopos válidos: {', '.join(sorted(SCOPES))}")
            user = db.scalar(select(User).where(User.email == args.email.strip().lower(), User.active.is_(True)))
            if user is None:
                raise SystemExit("Funcionário ativo não encontrado.")
            raw = "prmia_" + secrets.token_urlsafe(32)
            token = IntelligenceServiceToken(organization_id=user.organization_id, user_id=user.id, name=args.nome[:120],
                                             token_hash=token_hash(raw), scopes=" ".join(sorted(scopes)))
            db.add(token)
            db.commit()
            print(f"Token criado (id {token.id}) para {user.name}, escopos {token.scopes}.")
            print("Guarde agora; ele não será mostrado de novo:")
            print(raw)
        elif args.cmd == "listar":
            for t in db.scalars(select(IntelligenceServiceToken).order_by(IntelligenceServiceToken.created_at)):
                print(t.id, t.name, t.scopes, "revogado" if t.revoked_at else "ativo", t.last_used_at or "nunca usado")
        else:
            token = db.get(IntelligenceServiceToken, uuid.UUID(args.id))
            if token is None:
                raise SystemExit("Token não encontrado.")
            token.revoked_at = datetime.now(timezone.utc)
            db.commit()
            print("Token revogado.")


if __name__ == "__main__":
    main()
