"""Segurança de fornecedores: aprovação da análise, limite da IA, atribuição de tarefas, duplicidades e teto da IA de reuniões.
Sem rede real nem Anthropic (fixtures de test_supplier_ai: cliente falso, MockTransport, DNS falso)."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import Settings
from app.models.suppliers import Supplier, SupplierAIRun, SupplierTask
from app.routers import supplier_ai as ai_routes
from app.services import suppliers as service
from test_supplier_ai import H, setup  # noqa: F401  (fixture)
from test_store_removal_production import people  # noqa: F401
from test_meeting_pipeline import store, TEXT  # noqa: F401  (fixture)

API = '/api/v1/fornecedores'


def as_user(s, key):
    s.state.user = s.people.users[key]


def new_supplier(s, **values):
    r = s.client.post(API, headers=H, json={'name': 'Fornecedor X', 'website': 'https://www.sihovision.com/', **values})
    assert r.status_code == 200, r.text
    return r.json()


def patch(s, item, **values):
    return s.client.patch(f"{API}/{item['id']}", headers=H, json=values)


def runs(s):
    with s.people.session() as db:
        return db.scalars(select(SupplierAIRun).order_by(SupplierAIRun.created_at)).all()


# --- 1. Em análise não é contornada por vendedor --------------------------------------------------------

@pytest.mark.parametrize('stage', ['base_ativa', 'ativo', 'negociacao'])
def test_seller_creates_only_in_analysis(setup, stage):
    s = setup
    item = new_supplier(s, stage=stage)
    assert item['stage'] == 'em_analise' and item['analysis']['started_by'] == str(s.state.user.id)


def test_manager_still_chooses_initial_stage(setup):
    s = setup; as_user(s, 'ana')
    assert new_supplier(s, stage='ativo')['stage'] == 'ativo'


def test_seller_cannot_bypass_approval_via_frozen_or_discarded(setup):
    s = setup
    item = new_supplier(s)
    for detour in ('congelado', 'descartado'):
        assert patch(s, item, stage=detour).status_code == 200  # congelar/descartar continua livre
        for target in ('ativo', 'base_ativa', 'negociacao'):
            r = patch(s, item, stage=target)
            assert r.status_code == 409 and r.json()['detail']['code'] == 'approval_required'
        full = s.client.get(f"{API}/{item['id']}").json()
        body = {k: v for k, v in full['data'].items() if k not in service.SYSTEM_KEYS}
        r = s.client.put(f"{API}/{item['id']}", headers=H, json={**body, 'name': full['name'], 'stage': 'ativo', 'score': full['score'],
                                                                'responsible_user_id': full['responsible_user_id']})
        assert r.status_code == 409  # edição completa também não promove
    assert patch(s, item, stage='em_analise').status_code == 200  # voltar para a análise é permitido
    with s.people.session() as db:
        assert db.get(Supplier, uuid.UUID(item['id'])).stage == 'em_analise'


def test_approved_supplier_moves_freely_and_manager_unaffected(setup):
    s = setup
    item = new_supplier(s, next_action='Ligar', next_action_date='2026-12-01')
    url = f"{API}/{item['id']}"
    assert s.client.patch(url + '/analise', headers=H, json={'info_reviewed': True, 'documents_reviewed': True, 'owner_confirmed': True}).status_code == 200
    as_user(s, 'ana')
    current = s.client.get(url).json()
    r = s.client.post(url + '/aprovar', headers=H, json={'expected_updated_at': current['updated_at']})
    assert r.status_code == 200, r.text
    as_user(s, 'vera')
    for stage in ('congelado', 'negociacao', 'ativo'):
        assert patch(s, item, stage=stage).status_code == 200  # aprovado: congelar e voltar ao funil é livre
    # Reentrou em análise: a aprovação antiga não vale para a nova avaliação.
    assert patch(s, item, stage='em_analise').status_code == 200
    assert patch(s, item, stage='descartado').status_code == 200
    assert patch(s, item, stage='ativo').status_code == 409
    as_user(s, 'ana')
    assert patch(s, item, stage='ativo').status_code == 200  # gestor decide


def test_legacy_supplier_without_analysis_is_not_blocked(setup):
    s = setup
    with s.people.session() as db:
        legacy = Supplier(organization_id=s.people.org.id, responsible_user_id=s.state.user.id, name='Antigo', stage='congelado', score='morno', data={})
        db.add(legacy); db.commit(); identifier = str(legacy.id)
    assert patch(s, {'id': identifier}, stage='negociacao').status_code == 200


def test_ai_creation_by_seller_enters_analysis(setup):
    s = setup
    p = s.client.post(API + '/ai/analisar', headers=H, data={'url': 'https://www.sihovision.com/'}).json()
    assert p['defaults']['stage'] == 'em_analise'
    r = s.client.post(API + '/ai/criar', headers=H, json={'run_id': p['run_id'], 'name': 'Sihovision', 'stage': 'ativo'})
    assert r.status_code == 200, r.text
    with s.people.session() as db:
        created = db.get(Supplier, uuid.UUID(r.json()['id']))
        assert created.stage == 'em_analise' and created.data['analysis']['started_by'] == str(s.state.user.id)


# --- 2. Limite da IA: reserva antes da rede, falhas contam, uma análise por vez ----------------------------

def test_failures_count_towards_rate_limit(setup):
    s = setup; item = new_supplier(s)
    s.state.settings = s.state.settings.model_copy(update={'supplier_ai_max_runs_per_hour': 2})
    for _ in range(2):  # endereço interno: bloqueado antes de qualquer IA, mas a tentativa conta
        r = s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={'url': 'http://127.0.0.1/'})
        assert r.status_code == 422
    assert [r.status for r in runs(s)] == ['failed', 'failed']
    r = s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={})
    assert r.status_code == 429 and not s.state.fake.calls and len(s.state.site.requested) == 0


def test_fetch_error_and_ai_failure_also_count(setup):
    import httpx
    from test_supplier_ai import FakeAI
    s = setup; item = new_supplier(s)
    s.state.settings = s.state.settings.model_copy(update={'supplier_ai_max_runs_per_hour': 2})
    def boom(request):
        raise httpx.ReadTimeout('slow', request=request)
    home = s.state.site.pages['/']
    s.state.site.pages['/'] = (200, boom)
    assert s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={}).status_code == 502  # falha de coleta
    s.state.site.pages['/'] = home; s.state.fake = FakeAI(error=TimeoutError('timeout'))
    assert s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={}).status_code == 502  # falha da IA
    assert [r.status for r in runs(s)] == ['failed', 'failed'] and 'Tempo esgotado' in runs(s)[0].data['error']
    assert s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={}).status_code == 429


def test_success_uses_single_reserved_row(setup):
    s = setup; item = new_supplier(s)
    r = s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={})
    assert r.status_code == 200, r.text
    rows = runs(s)
    assert len(rows) == 1 and rows[0].status == 'ok' and str(rows[0].id) == r.json()['run_id'] and rows[0].source_hash


def test_one_concurrent_analysis_per_user(setup):
    s = setup; item = new_supplier(s)
    with s.people.session() as db:  # outra requisição da mesma pessoa ainda coletando/consultando a IA
        db.add(SupplierAIRun(organization_id=s.people.org.id, supplier_id=None, actor_id=s.state.user.id, source_type='website',
                             source_hash='', model='claude-haiku-5-5', status='pending', data={}))
        db.commit()
    r = s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={})
    assert r.status_code == 429 and 'em andamento' in r.json()['detail'] and not s.state.site.requested
    as_user(s, 'ana')  # outra pessoa não é bloqueada
    other = new_supplier(s, name='Outro fornecedor')
    assert s.client.post(f"{API}/{other['id']}/ai/analisar-site", headers=H, json={}).status_code == 200


def test_stale_pending_reservation_does_not_block_forever(setup):
    s = setup; item = new_supplier(s)
    with s.people.session() as db:
        db.add(SupplierAIRun(organization_id=s.people.org.id, supplier_id=None, actor_id=s.state.user.id, source_type='website',
                             source_hash='', model='m', status='pending', data={},
                             created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
        db.commit()
    assert s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={}).status_code == 200


def test_organization_hourly_cap(setup, monkeypatch):
    s = setup; item = new_supplier(s)
    monkeypatch.setattr(ai_routes, 'ORG_MAX_RUNS_PER_HOUR', 2)
    with s.people.session() as db:
        for key in ('ana', 'dev'):
            db.add(SupplierAIRun(organization_id=s.people.org.id, supplier_id=None, actor_id=s.people.users[key].id, source_type='website',
                                 source_hash='', model='m', status='ok', data={}))
        db.commit()
    r = s.client.post(f"{API}/{item['id']}/ai/analisar-site", headers=H, json={})
    assert r.status_code == 429 and 'organização' in r.json()['detail']


def test_new_supplier_analysis_reserves_before_network(setup):
    s = setup
    s.state.settings = s.state.settings.model_copy(update={'supplier_ai_max_runs_per_hour': 1})
    assert s.client.post(API + '/ai/analisar', headers=H, data={'url': 'http://10.1.2.3/'}).status_code == 422
    assert s.client.post(API + '/ai/analisar', headers=H, data={'url': 'https://www.sihovision.com/'}).status_code == 429
    assert not s.state.fake.calls


# --- 3. Tarefa do fornecedor: vendedor só atribui a si mesmo --------------------------------------------

def test_seller_cannot_assign_supplier_task_to_others(setup):
    s = setup; item = new_supplier(s); url = f"{API}/{item['id']}/tasks"
    ana = str(s.people.users['ana'].id)
    assert s.client.post(url, headers=H, json={'title': 'Cobrar', 'assignee_user_id': ana}).status_code == 403
    mine = s.client.post(url, headers=H, json={'title': 'Cobrar'})
    assert mine.status_code == 200 and mine.json()['assignee_user_id'] == str(s.state.user.id)
    assert s.client.put(f"{url}/{mine.json()['id']}", headers=H, json={'title': 'Cobrar', 'assignee_user_id': ana}).status_code == 403
    as_user(s, 'ana')  # gestor atribui a usuário ativo da organização
    delegated = s.client.post(url, headers=H, json={'title': 'Revisar', 'assignee_user_id': str(s.people.users['vera'].id)})
    assert delegated.status_code == 200
    given = s.client.post(url, headers=H, json={'title': 'Com a Ana', 'assignee_user_id': ana}).json()
    assert s.client.post(url, headers=H, json={'title': 'Fora', 'assignee_user_id': str(s.people.users['fora'].id)}).status_code == 403
    as_user(s, 'vera')  # vendedor edita tarefa já atribuída pelo gestor sem trocar o responsável
    r = s.client.put(f"{url}/{given['id']}", headers=H, json={'title': 'Com a Ana', 'assignee_user_id': ana, 'status': 'concluida'})
    assert r.status_code == 200 and r.json()['assignee_user_id'] == ana
    with s.people.session() as db:
        assert db.scalar(select(func.count()).select_from(SupplierTask)) == 3


# --- 4. Duplicidade não expõe fornecedor de outro responsável --------------------------------------------

def test_duplicates_hide_details_of_other_owners_suppliers(setup):
    s = setup; as_user(s, 'ana')
    theirs = new_supplier(s, name='Sihovision', stage='ativo')
    as_user(s, 'vera')
    p = s.client.post(API + '/ai/analisar', headers=H, data={'url': 'https://www.sihovision.com/'}).json()
    dup = next(d for d in p['duplicates'] if d['name'] == 'Sihovision')
    assert dup['id'] is None and dup['responsible'] == '' and dup['stage'] == '' and 'dominio' in dup['reasons']
    r = s.client.post(API + '/ai/criar', headers=H, json={'run_id': p['run_id'], 'name': 'Sihovision'})
    assert r.status_code == 409
    blocked = r.json()['detail']['duplicates'][0]
    assert blocked['id'] is None and blocked['responsible'] == '' and blocked['stage'] == ''
    as_user(s, 'ana')  # gestor continua vendo tudo
    with s.people.session() as db:
        full = service.find_duplicates(db, s.people.org.id, {'website': 'https://www.sihovision.com/'}, viewer=s.people.users['ana'])
    assert full[0]['id'] == theirs['id'] and full[0]['responsible'] == 'Ana' and full[0]['stage'] == 'Fornecedor ativo'


# --- 5. IA de reuniões: teto diário por pessoa ---------------------------------------------------------

def test_meeting_ai_daily_cap_per_user(store, monkeypatch):
    from app.routers import meetings
    from app.services.meeting_pipeline import add_revision
    engine, db, owner, seller, outsider, meeting, revision, run = store
    monkeypatch.setattr(meetings, 'MAX_AI_ANALYSES_PER_USER_DAY', 2)
    settings = Settings(_env_file=None)
    auth = SimpleNamespace(user=owner)

    def ask(text, provider='anthropic'):
        rev = add_revision(db, meeting, owner.id, text); db.commit()
        return meetings.analyze(meeting.id, meetings.AnalyzeInput(revision_id=rev.id, consent_to_send_text=True), auth, db, settings)

    first = ask(TEXT + '\n56:00 - Luiz Portwell\nUm.\n')
    ask(TEXT + '\n56:00 - Luiz Portwell\nDois.\n')
    assert db.get(meetings.MeetingRun, uuid.UUID(first['id'])).context['requested_by'] == str(owner.id)
    with pytest.raises(HTTPException) as exc:
        ask(TEXT + '\n56:00 - Luiz Portwell\nTres.\n')
    assert exc.value.status_code == 429
    meetings.ai_daily_limit(db, seller, settings)  # outra pessoa da organização não é afetada
