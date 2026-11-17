"""Single supplier scope check, reused by every read, mutation and download."""
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit
from fastapi import HTTPException
from sqlalchemy import select
from app.models.identity import User
from app.models.suppliers import Supplier, SupplierInteraction
from app.services.access import MANAGERS, ROLES

STAGES = dict(zip(('em_analise','base_ativa','contato_inicial','tratativa','documentacao','homologacao','negociacao','aguardando','ativo','congelado','descartado'),
                 ('Em análise','Base ativa','Contato inicial','Em tratativa','Documentação / Ficha cadastral','Homologação','Negociação','Aguardando retorno','Fornecedor ativo','Congelado','Descartado')))
# "Em análise" fica imediatamente antes da Base ativa: fornecedor em avaliação, ainda não considerado ativo.
# Sair dela para o funil (Base ativa ou adiante) só pela aprovação (gestor/desenvolvedor); congelar/descartar continua livre.
ANALYSIS_STAGE = 'em_analise'
ACTIVE_BASE = 'base_ativa'
ANALYSIS_EXITS_WITHOUT_APPROVAL = frozenset({'em_analise', 'congelado', 'descartado'})
ANALYSIS_CHECKS = {'info_reviewed': 'Informações cadastrais avaliadas', 'documents_reviewed': 'Documentos avaliados',
                   'owner_confirmed': 'Responsável comercial confirmado'}
# Chaves de `data` mantidas pelo sistema (avaliação, aprovação, origem, importação, ficha comercial): a edição geral não as apaga.
SYSTEM_KEYS = ('last_interaction', 'analysis', 'approval', 'origin', 'import', 'commercial')
SCORES = {'quente':'Quente','morno':'Morno','frio':'Frio','congelando':'Congelando'}
CATEGORIES = ['Ficha cadastral','Contratos','Certidões','Tabela de preços','Catálogos','Propostas','Documentos fiscais','Dados bancários','Outros']

def active(user):
    if not user.active or user.role not in ROLES: raise HTTPException(403,'Usuário sem acesso.')

def responsible(db, actor, identifier):
    user=db.scalar(select(User).where(User.id==identifier,User.organization_id==actor.organization_id,User.active.is_(True)))
    if user is None: raise HTTPException(422,'Responsável deve ser usuário ativo da sua organização.')
    return user

def scope(db, actor, identifier, lock=False):
    active(actor)
    query=select(Supplier).where(Supplier.id==identifier,Supplier.organization_id==actor.organization_id)
    if actor.role not in MANAGERS: query=query.where(Supplier.responsible_user_id==actor.id)
    if lock: query=query.with_for_update()
    supplier=db.scalar(query)
    if supplier is None: raise HTTPException(404,'Fornecedor não encontrado ou sem acesso.')
    return supplier

def audit(db, supplier, actor, event, data=None):
    db.add(SupplierInteraction(supplier_id=supplier.id,organization_id=supplier.organization_id,
                              actor_id=actor.id,event=event,data=data or {}))

def version_check(supplier, expected):
    """updated_at is the existing optimistic lock; normalize SQLite's naive test timestamps."""
    actual=supplier.updated_at
    if actual.tzinfo is not None:actual=actual.astimezone(timezone.utc).replace(tzinfo=None)
    if expected.tzinfo is not None:expected=expected.astimezone(timezone.utc).replace(tzinfo=None)
    if actual!=expected:raise HTTPException(409,'O fornecedor foi alterado por outra pessoa. Reabra o cadastro e confirme novamente.')

def touch(supplier):
    """Make the existing updated_at lock precise and include child-record mutations."""
    supplier.updated_at=datetime.now(timezone.utc)

def analysis_state(supplier):
    """Pendências da avaliação (só para quem está Em análise). A aprovação exige os três itens de ANALYSIS_CHECKS."""
    data = supplier.data or {}
    checks = (data.get('analysis') or {})
    blocking = [label for key, label in ANALYSIS_CHECKS.items() if not checks.get(key)]
    pending = list(blocking)
    if not data.get('next_action') or not data.get('next_action_date'):
        pending.append('Próxima ação com prazo')
    return {'pending': pending, 'blocking': blocking, 'ready': not blocking,
            'checks': {key: bool(checks.get(key)) for key in ANALYSIS_CHECKS},
            'notes': checks.get('notes', ''), 'started_at': checks.get('started_at'), 'started_by': checks.get('started_by'),
            'deadline': data.get('next_action_date')}


def pending_approval(supplier):
    """Nunca aprovado: está Em análise, ou passou pela análise e saiu sem aprovação (congelado/descartado).
    A aprovação guarda o checklist da análise aprovada; uma nova entrada em análise (novo started_at) exige nova aprovação.
    Fornecedor antigo que nunca passou pela análise segue livre."""
    if supplier.stage == ANALYSIS_STAGE:
        return True
    data = supplier.data or {}
    analysis = data.get('analysis') or {}
    if not analysis:
        return False
    approval = data.get('approval') or {}
    return not approval or (approval.get('analysis') or {}).get('started_at') != analysis.get('started_at')


def check_transition(supplier, new_stage, actor=None):
    """Fornecedor em análise não vira ativo por arrastar/editar: precisa da aprovação registrada.
    Congelar/descartar segue livre, mas quem nunca foi aprovado não volta ao funil por esse desvio:
    de Congelado/Descartado para Base ativa (ou adiante) só gestor/desenvolvedor."""
    if new_stage == supplier.stage or new_stage in ANALYSIS_EXITS_WITHOUT_APPROVAL:
        if supplier.stage == ANALYSIS_STAGE and new_stage != supplier.stage and actor is not None and not (supplier.data or {}).get('analysis'):
            mark_analysis_start(supplier, actor)  # registra a análise pendente para o bloqueio acompanhar o fornecedor
        return
    if supplier.stage == ANALYSIS_STAGE:
        raise HTTPException(409, {'code': 'approval_required',
                                  'message': 'Fornecedor em análise só passa para a Base ativa pela aprovação de um usuário autorizado.'})
    if pending_approval(supplier) and (actor is None or actor.role not in MANAGERS):
        raise HTTPException(409, {'code': 'approval_required',
                                  'message': 'Fornecedor ainda não aprovado: volte-o para Em análise e peça a aprovação de um gestor.'})


def initial_stage(actor, requested):
    """Etapa de um fornecedor novo: vendedor sempre começa Em análise (mesma regra da importação); gestor escolhe."""
    return requested if actor.role in MANAGERS else ANALYSIS_STAGE


def mark_analysis_start(supplier, actor):
    """Ao entrar em "Em análise", registra quando e por quem (uma vez por entrada; o checklist recomeça)."""
    data = supplier.data or {}
    supplier.data = {**data, 'analysis': {'started_at': datetime.now(timezone.utc).isoformat(), 'started_by': str(actor.id),
                                          **{key: False for key in ANALYSIS_CHECKS}, 'notes': ''}}


def row(item):
    result={'id':str(item.id),'created_at':item.created_at.isoformat(),'updated_at':item.updated_at.isoformat(),'data':item.data}
    if isinstance(item,Supplier):
        result.update(name=item.name,stage=item.stage,score=item.score,responsible_user_id=str(item.responsible_user_id),
                      archived_at=item.archived_at.isoformat() if item.archived_at else None,
                      archived_by=str(item.archived_by) if item.archived_by else None)
        if item.stage==ANALYSIS_STAGE:result['analysis']=analysis_state(item)
    else:
        result['actor_id']=str(item.actor_id)
        if hasattr(item,'event'):result['event']=item.event
        if hasattr(item,'assignee_user_id'):result['assignee_user_id']=str(item.assignee_user_id)
    return result

# --- duplicate detection (same organization; before creating a supplier) ----------------------------
LEGAL_WORDS = {'ltda','limitada','limited','ltd','co','company','cia','inc','corp','corporation','sa','s/a','me','epp','eireli',
               'gmbh','srl','spa','llc','plc','bv','ag','the','e','and','&'}
STRONG = ('cnpj','registro','dominio')

def normalized_name(value):
    text = unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode().casefold()
    words = [w for w in re.split(r'[^a-z0-9]+', text) if w and w not in LEGAL_WORDS]
    name = ' '.join(words)
    return name if len(name) >= 3 else ''

def site_domain(value):
    value = str(value or '').strip()
    if not value:
        return ''
    host = (urlsplit(value if '://' in value else 'https://' + value).hostname or '').casefold().rstrip('.')
    return host[4:] if host.startswith('www.') else host

def fiscal_digits(value):
    digits = re.sub(r'\D', '', str(value or ''))
    return digits if len(digits) >= 8 else ''

def registration_key(value):
    key = re.sub(r'[\W_]', '', str(value or '')).casefold()
    return key if len(key) >= 4 else ''

def find_duplicates(db, organization_id, values, viewer=None):
    """values: name, legal_name, trade_name, cnpj, company_registration, website. Strong reasons first.
    viewer: quem pergunta; sem ele (uso interno) o resultado vem completo."""
    wanted = {'cnpj': fiscal_digits(values.get('cnpj')), 'registro': registration_key(values.get('company_registration')),
              'dominio': site_domain(values.get('website')),
              'nome': {n for n in (normalized_name(values.get(k)) for k in ('name', 'legal_name', 'trade_name')) if n}}
    users = {u.id: u.name for u in db.scalars(select(User).where(User.organization_id == organization_id))}
    found = []
    for s in db.scalars(select(Supplier).where(Supplier.organization_id == organization_id)):
        reasons = []
        if wanted['cnpj'] and wanted['cnpj'] == fiscal_digits(s.data.get('cnpj')): reasons.append('cnpj')
        if wanted['registro'] and wanted['registro'] in {registration_key(s.data.get('company_registration')), registration_key(s.data.get('cnpj'))}: reasons.append('registro')
        if wanted['dominio'] and wanted['dominio'] == site_domain(s.data.get('website')): reasons.append('dominio')
        names = {n for n in (normalized_name(v) for v in (s.name, s.data.get('legal_name'), s.data.get('trade_name'))) if n}
        if wanted['nome'] & names: reasons.append('nome')
        if reasons:
            # Vendedor só vê detalhes (id, responsável, etapa) dos próprios fornecedores; dos demais, só que existe e o nome.
            visible = viewer is None or viewer.role in MANAGERS or s.responsible_user_id == viewer.id
            found.append({'id': str(s.id) if visible else None, 'name': s.name,
                          'responsible': users.get(s.responsible_user_id, '') if visible else '',
                          'stage': STAGES.get(s.stage, s.stage) if visible else '',
                          'reasons': reasons, 'strong': any(r in STRONG for r in reasons),
                          'created_at': s.created_at.isoformat() if s.created_at else None})
    return sorted(found, key=lambda d: (not d['strong'], d['name'].casefold()))
