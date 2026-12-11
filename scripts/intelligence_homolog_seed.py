"""Dados FICTÍCIOS de homologação do PRM Intelligence (organização, 3 contas, fornecedores, tarefas e um catálogo pequeno).

Só roda num banco de homologação vazio: exige PRM_ENVIRONMENT contendo "homolog", a opção --confirmo-homologacao e
nenhuma outra organização no banco. Nunca use em produção. Todos os nomes terminam com "(teste)" e os e-mails usam
domínios reservados (@prm.local / @exemplo.com).

  python scripts/intelligence_homolog_seed.py --confirmo-homologacao

As senhas das contas de teste são geradas aqui e mostradas uma única vez.
"""
import argparse
import os
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import Organization, User
from app.models.suppliers import Supplier, SupplierContact
from app.services import suppliers as supplier_service
from app.services.security import hash_password

ORG = "PRM Homologação (teste)"
TODAY = datetime.now(ZoneInfo("America/Sao_Paulo")).date()


def guard(db):
    if "homolog" not in os.environ.get("PRM_ENVIRONMENT", "").lower():
        sys.exit("Recusado: PRM_ENVIRONMENT precisa indicar homologação.")
    names = set(db.scalars(select(Organization.name)))
    if names - {ORG}:
        sys.exit("Recusado: o banco já tem outras organizações (não é um banco de homologação vazio).")
    return ORG in names


def users(db, org):
    people, passwords = {}, {}
    for key, name, role in (("gestor", "Gestora Homologação (teste)", "gestor"), ("vendedor1", "Djerke Homologação (teste)", "vendedor"),
                            ("vendedor2", "Garratini Homologação (teste)", "vendedor")):
        password = secrets.token_urlsafe(14)
        passwords[f"homolog.{key}@prm.local"] = password
        people[key] = User(organization_id=org.id, name=name, email=f"homolog.{key}@prm.local", password_hash=hash_password(password),
                           role=role, active=True)
        db.add(people[key])
    db.flush()
    return people, passwords


def suppliers(db, org, p):
    rows = [
        ("SOMEH Máquinas (teste)", p["vendedor1"], "negociacao", "morno", "SPS", "someh-teste.exemplo.com",
         ("Ana Compras", "vendas@someh-teste.exemplo.com"), "Enviar contraproposta dos valores das máquinas", TODAY - timedelta(days=2)),
        ("BEA Sensors (teste)", p["vendedor2"], "contato_inicial", "frio", "Computex 2025", "bea-teste.exemplo.com",
         ("Li Wei", "sales@bea-teste.exemplo.com"), "Pedir catálogo de sensores", TODAY + timedelta(days=3)),
        ("Atlas Automação (teste)", p["gestor"], "aguardando", "quente", "Pesquisa", "atlas-teste.exemplo.com",
         ("Carlos Atlas", "carlos@atlas-teste.exemplo.com"), "Cobrar retorno da cotação de inversores", TODAY - timedelta(days=6)),
        ("Delta Válvulas (teste)", p["vendedor1"], "base_ativa", "frio", "SPS", "", ("Rita Delta", "rita@delta-teste.exemplo.com"), "", None),
    ]
    out = {}
    for name, owner, stage, score, source, site, contact, action, when in rows:
        data = {"website": site, "category": "Automação industrial", "city": "São Paulo", "uf": "SP",
                "commercial": {"source_event": source, "country_code": "BR", "relationship_status": "em_andamento"}}
        if action:
            data.update(next_action=action, next_action_date=when.isoformat())
        supplier = Supplier(organization_id=org.id, responsible_user_id=owner.id, name=name, stage=stage, score=score, data=data)
        db.add(supplier)
        db.flush()
        db.add(SupplierContact(organization_id=org.id, supplier_id=supplier.id, actor_id=owner.id,
                               data={"name": contact[0], "email": contact[1], "is_primary": True}))
        supplier_service.audit(db, supplier, owner, "supplier_created", {"name": name, "stage": stage})
        out[name] = supplier
    someh = out["SOMEH Máquinas (teste)"]
    supplier_service.audit(db, someh, p["vendedor1"], "interaction_created",
                           {"type": "Reunião", "summary": "Tratamos os valores das máquinas; pediram 5% de desconto", "description": "",
                            "next_step": "Enviar contraproposta"})
    supplier_service.audit(db, out["Atlas Automação (teste)"], p["gestor"], "interaction_created",
                           {"type": "E-mail", "summary": "Cotação de inversores enviada; aguardando retorno", "description": "", "next_step": ""})
    return out


def planner(db, p, out):
    from app.routers.meetings import PlannerItemInput
    from app.services import planner_hub
    for owner, title, days, supplier in ((p["vendedor1"], "Ligar para a SOMEH sobre o desconto", 1, "SOMEH Máquinas (teste)"),
                                         (p["vendedor1"], "Atualizar a ficha da Delta", -1, "Delta Válvulas (teste)"),
                                         (p["vendedor2"], "Enviar apresentação para a BEA", 4, "BEA Sensors (teste)"),
                                         (p["gestor"], "Revisar metas do comercial", 2, None)):
        planner_hub.create_item(db, owner, PlannerItemInput(type="task", title=title, date=TODAY + timedelta(days=days),
                                                            supplier_id=out[supplier].id if supplier else None,
                                                            origin="supplier" if supplier else "planner"))


def catalog(db, org):
    from app.models.refined_catalog import RefinedCatalogItem, RefinedCatalogRun
    run_id = "homolog" + uuid.uuid4().hex[:12]
    items = [("portwell", "Fonte chaveada 24V 10A trilho DIN (teste)", "PW-FT2410", "24", "10", "389,90"),
             ("portwell", "Inversor de frequência 2 CV 220V (teste)", "PW-INV2", "220", "7", "1.890,00"),
             ("portwell", "Relé de segurança 24Vcc (teste)", "PW-RS24", "24", "0,1", "699,00"),
             ("eco", "Fonte industrial 24V 10A DIN (teste)", "ECO-F24-10", "24", "10", "355,00"),
             ("eco", "Inversor 2CV monofásico 220V (teste)", "ECO-INV2M", "220", "7,5", "1.749,00"),
             ("eco", "Controlador de temperatura PID (teste)", "ECO-PID48", "24", "0,05", "289,00")]
    family = {"PW-FT2410": "fontes", "ECO-F24-10": "fontes", "PW-INV2": "inversores", "ECO-INV2M": "inversores", "PW-RS24": "seguranca",
              "ECO-PID48": "controladores"}
    counts = {s: {"received": 3, "accepted": 3, "public_catalog": 3, "with_attributes": 3, "unknown_family": 0, "conflicting_attributes": 0}
              for s in ("portwell", "eco")}
    families = {}
    for source, _, sku, *_ in items:
        f = families.setdefault(family[sku], {"label": family[sku].title(), "counts": {}, "public_counts": {}})
        f["counts"][source] = f["counts"].get(source, 0) + 1
        f["public_counts"][source] = f["public_counts"].get(source, 0) + 1
    manifest = {"run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat(), "counts": counts, "families": families,
                "matching_status": "not_evaluated", "rule_version": "homologacao",
                "source_registry": {"portwell": {"name": "Portwell (teste)", "kind": "own"}, "eco": {"name": "ECO (teste)", "kind": "competitor"}}}
    db.add(RefinedCatalogRun(id=run_id, organization_id=org.id, status="published", manifest=manifest, published_at=datetime.now(timezone.utc)))
    db.flush()
    for source, title, sku, volts, amps, price in items:
        item_id = str(uuid.uuid4())
        obs = [{"raw_name": "Tensão", "attribute_code": "power.voltage", "canonical_label": "Tensão", "configuration_scope": "", "unit": "V",
                "raw_value": volts, "normalized_value": volts, "knowledge_state": "declared"},
               {"raw_name": "Corrente", "attribute_code": "power.current", "canonical_label": "Corrente", "configuration_scope": "", "unit": "A",
                "raw_value": amps, "normalized_value": amps, "knowledge_state": "declared"}]
        db.add(RefinedCatalogItem(run_id=run_id, item_id=uuid.UUID(item_id), source_id=source, record_key=sku, title_search=title.lower(),
                                  family_id=family[sku], public_catalog=True,
                                  payload={"item_id": item_id, "source_id": source, "record_key": sku, "sku": sku, "title_search": title.lower(),
                                           "title_display": title, "brand_claimed": "Portwell" if source == "portwell" else "ECO",
                                           "attribute_count": 2, "quality_issues": [],
                                           "classification": {"family_id": family[sku], "family_label": family[sku].title()},
                                           "commercial": {"prices": [{"kind": "venda", "amount": price}]}, "attribute_observations": obs}))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--confirmo-homologacao", action="store_true", required=True)
    parser.parse_args()
    with Session(get_engine()) as db:
        if guard(db):
            sys.exit("Os dados de homologação já existem; nada foi alterado.")
        org = Organization(name=ORG)
        db.add(org)
        db.flush()
        people, passwords = users(db, org)
        out = suppliers(db, org, people)
        planner(db, people, out)
        catalog(db, org)
        db.commit()
        print(f"Homologação criada: {db.scalar(select(func.count()).select_from(Supplier))} fornecedores fictícios.")
        print("Contas de teste (senhas mostradas uma única vez):")
        for email, password in passwords.items():
            print(f"  {email}  {password}")


if __name__ == "__main__":
    main()
