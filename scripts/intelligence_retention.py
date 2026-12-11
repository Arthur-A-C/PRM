"""Aplica a política de retenção do PRM Intelligence agora (o worker de alertas já faz isso a cada hora).

Uso: python scripts/intelligence_retention.py   (com PRM_DATABASE_URL apontando para o banco desejado)
"""
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_engine
from app.services.intelligence.retention import purge

if __name__ == "__main__":
    settings = get_settings()
    with Session(get_engine()) as db:
        print(purge(db, settings))
