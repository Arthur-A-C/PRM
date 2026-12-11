import hashlib
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from app.dependencies import CurrentAuth, DbSession, AppSettings
from app.models.identity import User
from app.models.suppliers import (Supplier, SupplierAIRun, SupplierContact, SupplierDeletionAudit,
                                  SupplierDocument, SupplierInteraction, SupplierTask)
from app.services import suppliers as service
from app.services import supplier_profile as profile
from app.services import supplier_followups as followups
from app.services import notifications
from app.services.access import MANAGERS
from app.services.security import secrets_match

def guard(auth: CurrentAuth, csrf: Annotated[str|None,Header(alias='X-CSRF-Token')]=None):
    service.active(auth.user)
    if not csrf or not secrets_match(auth.login_session.csrf_hash,csrf): raise HTTPException(403,'CSRF inválido.')

router=APIRouter(prefix='/api/v1/fornecedores',tags=['Fornecedores'])
WRITE=[Depends(guard)]

class Fields(BaseModel):
    model_config=ConfigDict(extra='forbid',str_max_length=4000)

class SupplierInput(Fields):
    name: str=Field(min_length=1,max_length=200)
    responsible_user_id: uuid.UUID|None=None
    stage: str='base_ativa'
    score: str='morno'
    legal_name: str=''
    trade_name: str=''
    cnpj: str=Field(default='',max_length=30)
    state_registration: str=''
    address: str=''
    number: str=''
    complement: str=''
    neighborhood: str=''
    city: str=''
    uf: str=Field(default='',max_length=2)
    cep: str=''
    website: str=''
    phone: str=''
    email: str=''
    segment: str=''
    category: str=''
    payment_terms: str=''
    average_lead_time: str=''
    carrier: str=''
    notes: str=''
    next_action: str=''
    next_action_date: date|None=None
    next_action_time: str=Field(default='',pattern=r'^$|^(?:[01]\d|2[0-3]):[0-5]\d$')
    primary_contact: str=''
    # Cadastro internacional / preenchimento com IA (opcionais; fornecedor antigo continua válido).
    country: str=''
    company_registration: str=''
    province: str=''
    mobile: str=''
    whatsapp: str=''
    email_commercial: str=''
    email_financial: str=''
    products: str=''
    currency: str=''
    social_links: str=''
    brands: str=''
    # Vínculo opcional com a pesquisa que encontrou o fornecedor (tarefa do Planner + produtos do concorrente).
    # Só vale na criação; não vira campo da ficha.
    origin_activity_id: uuid.UUID|None=None
    origin_radar_product_ids: list[uuid.UUID]=Field(default_factory=list,max_length=100)

ORIGIN_FIELDS={'origin_activity_id','origin_radar_product_ids'}
EXCLUDED={'name','stage','score','responsible_user_id',*ORIGIN_FIELDS}

class ContactInput(Fields):
    name: str=Field(min_length=1,max_length=200)
    role: str=''
    type: Literal['Comercial','Financeiro','Fiscal','Suporte','Logística','Diretoria','Outro']='Comercial'
    email: str=''
    phone: str=''
    whatsapp: str=''
    is_primary: bool=False
    notes: str=''

class InteractionInput(Fields):
    type: Literal['Ligação','E-mail','WhatsApp','Reunião','Interno','Documento recebido','Documento enviado','Negociação','Outro']='Interno'
    summary: str=Field(min_length=1,max_length=500)
    description: str=''
    next_step: str=''

class TaskInput(Fields):
    title: str=Field(min_length=1,max_length=300)
    description: str=''
    assignee_user_id: uuid.UUID|None=None
    due_date: date|None=None
    priority: Literal['baixa','normal','alta']='normal'
    status: Literal['pendente','concluida']='pendente'

class DocumentInput(Fields):
    category: str='Outros'
    description: str=''
    status: Literal['Vigente','Vencido','Substituído','Em revisão']='Em revisão'
    valid_until: date|None=None
    start_date: date|None=None
    version: str=''

class ArchiveInput(Fields):
    expected_updated_at: datetime
    reason: str=Field(default='',max_length=500)

class DeleteInput(Fields):
    expected_updated_at: datetime
    confirm_name: str=Field(min_length=1,max_length=200)
    reason: str=Field(default='',max_length=500)

def validate_supplier(db,user,body):
    if not body.name.strip(): raise HTTPException(422,'Informe nome da empresa.')
    if body.stage not in service.STAGES or body.score not in service.SCORES: raise HTTPException(422,'Etapa/score inválido.')
    identifier=body.responsible_user_id or user.id
    if user.role not in MANAGERS and identifier!=user.id: raise HTTPException(403,'Você pode atribuir apenas a si mesmo.')
    service.responsible(db,user,identifier)
    return identifier

@router.get('/config')
def config(db:DbSession,auth:CurrentAuth):
    service.active(auth.user)
    users=db.scalars(select(User).where(User.organization_id==auth.user.organization_id,User.active.is_(True)).order_by(User.name)).all()
    return {'stages':service.STAGES,'scores':service.SCORES,'categories':service.CATEGORIES,'user_id':str(auth.user.id),
            'manager':auth.user.role in MANAGERS,'can_delete':auth.user.role in MANAGERS,
            'analysis_stage':service.ANALYSIS_STAGE,'active_base':service.ACTIVE_BASE,'can_approve':auth.user.role in MANAGERS,
            'analysis_checks':service.ANALYSIS_CHECKS,'can_import':True,
            'users':[{'id':str(u.id),'name':u.name} for u in users],'commercial':commercial_vocabulary(db,auth.user)}

def commercial_vocabulary(db,user):
    """Listas da ficha comercial + valores já usados na organização (região, fase, classificação) como sugestão."""
    regions,phases,codes,sources=set(),set(),set(),set()
    for (data,) in db.execute(select(Supplier.data).where(Supplier.organization_id==user.organization_id)):
        c=(data or {}).get('commercial') or {}
        if c.get('region'):regions.add(c['region'])
        if c.get('phase'):phases.add(c['phase'])
        if c.get('classification'):codes.add(c['classification'])
        if c.get('source_event'):sources.add(c['source_event'])
    return profile.vocabulary(regions,phases,codes,sources)

@router.get('')
def listing(db:DbSession,auth:CurrentAuth,q:str='',responsible_user_id:uuid.UUID|None=None,stage:str='',score:str='',category:str='',city:str='',uf:str='',
            archive_status:Literal['active','archived','all']='active',country_code:Annotated[str,Query(max_length=2)]='',
            region:Annotated[str,Query(max_length=100)]='',bu:str='',importance:str='',relationship_status:str='',
            classification:Annotated[str,Query(max_length=10)]='',source_event:Annotated[str,Query(max_length=200)]=''):
    service.active(auth.user)
    query=select(Supplier).where(Supplier.organization_id==auth.user.organization_id).order_by(Supplier.updated_at.desc())
    if auth.user.role not in MANAGERS:query=query.where(Supplier.responsible_user_id==auth.user.id)
    if archive_status=='active':query=query.where(Supplier.archived_at.is_(None))
    elif archive_status=='archived':query=query.where(Supplier.archived_at.is_not(None))
    if responsible_user_id:query=query.where(Supplier.responsible_user_id==responsible_user_id)
    if stage:query=query.where(Supplier.stage==stage)
    if score:query=query.where(Supplier.score==score)
    if bu and bu not in profile.BUS:raise HTTPException(422,'BU inválida.')
    if relationship_status and relationship_status not in profile.STATUS:raise HTTPException(422,'Status do relacionamento inválido.')
    if importance and importance not in {str(k) for k in profile.IMPORTANCE}:raise HTTPException(422,'Grau de importância inválido.')
    commercial_filters={'country_code':country_code.upper(),'region':region,'bu':bu,'importance':importance,
                        'relationship_status':relationship_status,'classification':classification,'source_event':source_event}
    items=[s for s in db.scalars(query) if (not q or q.casefold() in (s.name+' '+s.data.get('cnpj','')).casefold())
           and (not category or category.casefold() in (s.data.get('category','')+' '+s.data.get('segment','')).casefold())
           and (not city or city.casefold() in s.data.get('city','').casefold()) and (not uf or uf.casefold()==s.data.get('uf','').casefold())
           and profile.matches(s,commercial_filters)]
    rows=[service.row(s) for s in items]
    # Internal supplier tasks only: no Planner/Activity writes or automatic alerts.
    pending=db.scalars(select(SupplierTask).where(SupplierTask.organization_id==auth.user.organization_id,
        SupplierTask.supplier_id.in_([s.id for s in items]))).all() if items else []
    for row in rows:
        tasks=sorted((t for t in pending if str(t.supplier_id)==row['id'] and t.data.get('status')=='pendente'),key=lambda t:t.data.get('due_date') or '9999')
        if tasks and not row['data'].get('next_action'):
            row['data']={**row['data'],'next_action':tasks[0].data['title'],'next_action_date':tasks[0].data.get('due_date')}
    upcoming=followups.upcoming(db,auth.user,items)
    for row in rows:row['upcoming']=upcoming.get(row['id'])
    return {'items':rows,'columns':{k:[str(s.id) for s in items if s.stage==k] for k in service.STAGES}}

@router.post('',dependencies=WRITE)
def create(body:SupplierInput,db:DbSession,auth:CurrentAuth):
    owner=validate_supplier(db,auth.user,body)
    stage=service.initial_stage(auth.user,body.stage)  # vendedor: sempre Em análise; só a aprovação leva à Base ativa
    supplier=Supplier(organization_id=auth.user.organization_id,responsible_user_id=owner,name=body.name.strip(),stage=stage,score=body.score,
                      data=body.model_dump(mode='json',exclude=EXCLUDED))
    if supplier.stage==service.ANALYSIS_STAGE:service.mark_analysis_start(supplier,auth.user)
    db.add(supplier);db.flush()
    if body.primary_contact:
        db.add(SupplierContact(supplier_id=supplier.id,organization_id=supplier.organization_id,actor_id=auth.user.id,
            data=ContactInput(name=body.primary_contact,is_primary=True).model_dump()))
    service.audit(db,supplier,auth.user,'supplier_created',{'name':supplier.name,'stage':supplier.stage})
    if body.origin_activity_id or body.origin_radar_product_ids:
        from app.services import commercial_flow
        commercial_flow.link_supplier_origin(db,auth.user,supplier,body.origin_activity_id,body.origin_radar_product_ids)
    db.commit();db.refresh(supplier)
    return service.row(supplier)

@router.get('/{identifier}')
def detail(identifier:uuid.UUID,db:DbSession,auth:CurrentAuth):
    supplier=service.scope(db,auth.user,identifier)
    result=service.row(supplier)
    for key,model in [('contacts',SupplierContact),('tasks',SupplierTask),('documents',SupplierDocument),('history',SupplierInteraction)]:
        result[key]=[service.row(x) for x in db.scalars(select(model).where(model.supplier_id==identifier,model.organization_id==auth.user.organization_id).order_by(model.created_at.desc()))]
    result['upcoming']=followups.upcoming(db,auth.user,[supplier]).get(str(supplier.id))
    result['planner_tasks']=planner_links(db,auth.user,supplier)
    result['commercial_hints']={'programming':profile.programming_hint(((supplier.data or {}).get('commercial') or {}).get('programming'))}
    return result

def planner_links(db,user,supplier):
    """Itens do Planner ligados a este fornecedor (vínculo real details.supplier_id), com a mesma visibilidade do Planner."""
    from sqlalchemy import inspect
    from app.models.meetings import Activity
    from app.services.meeting_activities import activity_query
    if not inspect(db.connection()).has_table('activities'):return []   # instalação sem Planner
    query=activity_query(user).where(Activity.details['supplier_id'].as_string()==str(supplier.id)).order_by(Activity.created_at.desc()).limit(50)
    return [{'id':str(a.id),'title':a.title,'kind':(a.details or {}).get('planner_kind') or a.kind,'status':a.status,'approval':a.approval,
             'due_date':a.due_date.isoformat() if a.due_date else (a.due_at.isoformat() if a.due_at else None),
             'assignee_user_id':str(a.assignee_user_id) if a.assignee_user_id else None,'created_at':a.created_at.isoformat()} for a in db.scalars(query)]

@router.get('/{identifier}/planner/candidatos')
def planner_candidates(identifier:uuid.UUID,db:DbSession,auth:CurrentAuth,q:Annotated[str,Query(max_length=120)]=''):
    """Tarefas abertas do Planner, visíveis para quem pede e ainda sem fornecedor, para associar a este fornecedor."""
    from app.models.meetings import Activity
    from app.services.meeting_activities import activity_query
    from app.services.planner_hub import OPEN_ACTIVITY
    service.scope(db,auth.user,identifier)
    query=activity_query(auth.user).where(Activity.kind=='task',Activity.status.in_(OPEN_ACTIVITY),Activity.approval=='published',
                                           Activity.details['supplier_id'].as_string().is_(None))
    if q.strip():query=query.where(Activity.title.ilike('%'+q.strip().replace('%','\\%').replace('_','\\_')+'%',escape='\\'))
    return {'items':[{'id':str(a.id),'title':a.title,'due_date':a.due_date.isoformat() if a.due_date else None}
                     for a in db.scalars(query.order_by(Activity.created_at.desc()).limit(30))]}

class PlannerLinkInput(Fields):
    activity_id: uuid.UUID

@router.post('/{identifier}/planner/vincular',dependencies=WRITE)
def planner_link(identifier:uuid.UUID,body:PlannerLinkInput,db:DbSession,auth:CurrentAuth):
    """Associa uma tarefa já existente do Planner a este fornecedor (vínculo real em details.supplier_id, auditado nos dois lados)."""
    from app.services.meeting_activities import audit as planner_audit, get_activity
    s=service.scope(db,auth.user,identifier,True)
    if s.archived_at:raise HTTPException(409,'Fornecedor arquivado; restaure-o antes de associar tarefas.')
    activity=get_activity(db,auth.user,body.activity_id,lock=True)
    linked=(activity.details or {}).get('supplier_id')
    if linked==str(s.id):return {'ok':True,'already_linked':True}
    if linked:raise HTTPException(409,'Esta tarefa já está ligada a outro fornecedor.')
    activity.details={**(activity.details or {}),'supplier_id':str(s.id),'supplier_name':s.name};activity.version+=1
    planner_audit(db,auth.user,activity,'supplier_linked','Associada a fornecedor',{'supplier_id':str(s.id),'supplier_name':s.name})
    service.audit(db,s,auth.user,'planner_task_linked',{'title':activity.title,'activity_id':str(activity.id)})
    service.touch(s);db.commit();return {'ok':True}

@router.put('/{identifier}',dependencies=WRITE)
def update(identifier:uuid.UUID,body:SupplierInput,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True);owner=validate_supplier(db,auth.user,body)
    if body.origin_activity_id or body.origin_radar_product_ids:raise HTTPException(422,'O vínculo com a pesquisa só é definido na criação do fornecedor.')
    service.check_transition(s,body.stage,auth.user)
    entering=s.stage!=service.ANALYSIS_STAGE and body.stage==service.ANALYSIS_STAGE
    for key,new,event in [('stage',body.stage,'stage_changed'),('score',body.score,'score_changed'),('responsible_user_id',owner,'responsible_changed')]:
        old=getattr(s,key)
        if old!=new:service.audit(db,s,auth.user,event,{'before':str(old),'after':str(new)})
        setattr(s,key,new)
    data=body.model_dump(mode='json',exclude=EXCLUDED)
    if any(s.data.get(k,'')!=data.get(k,'') for k in ('next_action','next_action_date','next_action_time')):service.audit(db,s,auth.user,'next_action_changed',{'title':body.next_action,'due_date':data['next_action_date'],'time':data['next_action_time']})
    for key in service.SYSTEM_KEYS:  # avaliação, aprovação, origem, importação e ficha comercial são do sistema: a ficha não as apaga
        if s.data.get(key):data[key]=s.data[key]
    profile.sync_country_text(data,s.data or {})
    s.name=body.name.strip();s.data=data
    if entering:service.mark_analysis_start(s,auth.user)
    service.audit(db,s,auth.user,'supplier_updated');service.touch(s);followups.refresh_supplier(db,s);db.commit();return service.row(s)

class QuickUpdate(Fields):
    stage: str|None=None
    expected_stage: str|None=None
    score: str|None=None
    responsible_user_id: uuid.UUID|None=None
    next_action: str|None=None
    next_action_date: date|None=None
    next_action_time: str|None=Field(default=None,pattern=r'^$|^(?:[01]\d|2[0-3]):[0-5]\d$')

@router.patch('/{identifier}',dependencies=WRITE)
def quick_update(identifier:uuid.UUID,body:QuickUpdate,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True)
    if body.expected_stage is not None and body.expected_stage!=s.stage:
        raise HTTPException(409,'A etapa foi alterada por outra pessoa. Atualize e tente novamente.')
    if 'stage' in body.model_fields_set and body.stage not in service.STAGES:raise HTTPException(422,'Etapa inválida.')
    entering=False
    if 'stage' in body.model_fields_set:
        service.check_transition(s,body.stage,auth.user)
        entering=s.stage!=service.ANALYSIS_STAGE and body.stage==service.ANALYSIS_STAGE
    if 'score' in body.model_fields_set and body.score not in service.SCORES:raise HTTPException(422,'Score inválido.')
    if 'responsible_user_id' in body.model_fields_set:
        if body.responsible_user_id is None:raise HTTPException(422,'Responsável obrigatório.')
        if auth.user.role not in MANAGERS and body.responsible_user_id!=auth.user.id:raise HTTPException(403,'Você pode atribuir apenas a si mesmo.')
        service.responsible(db,auth.user,body.responsible_user_id)
    for key,event in [('stage','stage_changed'),('score','score_changed'),('responsible_user_id','responsible_changed')]:
        if key in body.model_fields_set and getattr(s,key)!=getattr(body,key):
            service.audit(db,s,auth.user,event,{'before':str(getattr(s,key)),'after':str(getattr(body,key))})
            setattr(s,key,getattr(body,key))
    changed={k:v for k,v in body.model_dump(mode='json',exclude_unset=True).items() if k in {'next_action','next_action_date','next_action_time'}}
    if changed:
        if changed.get('next_action') is None and 'next_action' in changed:changed['next_action']=''
        if 'next_action_time' in changed and changed['next_action_time'] is None:changed['next_action_time']=''
        if changed.get('next_action')=='':changed.update(next_action_date=None,next_action_time='')  # concluir/remover limpa prazo e horário
        s.data={**s.data,**changed};service.audit(db,s,auth.user,'next_action_changed',changed)
    if entering:service.mark_analysis_start(s,auth.user)
    service.touch(s);followups.refresh_supplier(db,s);db.commit();return service.row(s)

class CommercialInput(BaseModel):
    """Ficha comercial: envio parcial (só os campos alterados). Vazio/null = ainda não avaliado."""
    model_config=ConfigDict(extra='forbid',str_max_length=4000)
    expected_updated_at: datetime
    country_code: str|None=Field(default=None,max_length=2)
    region: str|None=None
    target_bus: list[str]|None=Field(default=None,max_length=5)
    source_event: str|None=None
    source_ref: str|None=None
    classification: str|None=None
    importance: int|None=None
    giro_nicho: str|None=None
    software: str|None=None
    market_potential: str|None=None
    programming: str|None=None
    brazil_presence: str|None=None
    partner_score: float|None=None
    maturity: str|None=None
    relationship_status: str|None=None
    phase: str|None=None
    next_actions: str|None=None
    comments: str|None=None
    segment: str|None=None
    website: str|None=None
    email: str|None=None

@router.patch('/{identifier}/comercial',dependencies=WRITE)
def commercial(identifier:uuid.UUID,body:CommercialInput,db:DbSession,auth:CurrentAuth):
    """Atualiza a ficha comercial. Não muda etapa do Kanban, responsável, organização nem permissões."""
    s=service.scope(db,auth.user,identifier,True);service.version_check(s,body.expected_updated_at)
    if s.archived_at:raise HTTPException(409,'Fornecedor arquivado; restaure-o antes de editar.')
    sent={k:v for k,v in body.model_dump(exclude_unset=True).items() if k!='expected_updated_at'}
    if not sent:raise HTTPException(422,'Nada para atualizar.')
    if isinstance(sent.get('partner_score'),float) and sent['partner_score'].is_integer():sent['partner_score']=int(sent['partner_score'])
    if sent.get('country_code'):sent['country_code']=sent['country_code'].upper()
    values,top=profile.validate_changes(sent)
    changes=profile.apply(s,auth.user,values,top)
    if not changes:return service.row(s)
    service.audit(db,s,auth.user,'commercial_updated',profile.history_payload(changes))
    service.touch(s);db.commit();db.refresh(s);return service.row(s)

class AnalysisInput(Fields):
    info_reviewed: bool|None=None
    documents_reviewed: bool|None=None
    owner_confirmed: bool|None=None
    notes: str|None=Field(default=None,max_length=2000)

@router.patch('/{identifier}/analise',dependencies=WRITE)
def analysis(identifier:uuid.UUID,body:AnalysisInput,db:DbSession,auth:CurrentAuth):
    """Checklist da avaliação (quem enxerga o fornecedor pode marcar; aprovar é só para gestor/desenvolvedor)."""
    s=service.scope(db,auth.user,identifier,True)
    if s.stage!=service.ANALYSIS_STAGE:raise HTTPException(409,'O fornecedor não está em análise.')
    if s.archived_at:raise HTTPException(409,'Fornecedor arquivado.')
    changes={k:v for k,v in body.model_dump(exclude_unset=True).items() if v is not None}
    if not changes:raise HTTPException(422,'Nada para atualizar.')
    current=dict((s.data or {}).get('analysis') or {})
    before={k:current.get(k) for k in changes}
    current.update(changes);current['updated_at']=datetime.now(timezone.utc).isoformat();current['updated_by']=str(auth.user.id)
    s.data={**s.data,'analysis':current}
    service.audit(db,s,auth.user,'analysis_updated',{'before':None,'changes':changes,'previous':before})
    service.touch(s);db.commit();db.refresh(s);return service.row(s)

class ApprovalInput(Fields):
    expected_updated_at: datetime
    notes: str=Field(default='',max_length=2000)

@router.post('/{identifier}/aprovar',dependencies=WRITE)
def approve(identifier:uuid.UUID,body:ApprovalInput,db:DbSession,auth:CurrentAuth):
    """Aprovação explícita: Em análise -> Base ativa. Registra quem aprovou e quando; nunca automática."""
    if auth.user.role not in MANAGERS:raise HTTPException(403,'Somente gestores e desenvolvedores aprovam fornecedores para a Base ativa.')
    s=service.scope(db,auth.user,identifier,True);service.version_check(s,body.expected_updated_at)
    if s.archived_at:raise HTTPException(409,'Fornecedor arquivado; restaure-o antes de aprovar.')
    if s.stage!=service.ANALYSIS_STAGE:raise HTTPException(409,'Somente fornecedores em análise podem ser aprovados.')
    service.responsible(db,auth.user,s.responsible_user_id)  # responsável comercial precisa ser usuário ativo da organização
    state=service.analysis_state(s)
    if state['blocking']:raise HTTPException(422,{'code':'analysis_pending','message':'Conclua a avaliação antes de aprovar: '+', '.join(state['blocking'])+'.','pending':state['blocking']})
    now=datetime.now(timezone.utc).isoformat()
    approval={'approved_by':str(auth.user.id),'approved_by_name':auth.user.name,'approved_at':now,'notes':body.notes.strip(),
              'responsible_user_id':str(s.responsible_user_id),'analysis':(s.data or {}).get('analysis') or {}}
    service.audit(db,s,auth.user,'stage_changed',{'before':s.stage,'after':service.ACTIVE_BASE,'via':'approval'})
    service.audit(db,s,auth.user,'supplier_approved',{'approved_by':auth.user.name,'approved_at':now,'notes':approval['notes']})
    s.stage=service.ACTIVE_BASE;s.data={**s.data,'approval':approval}
    from app.services import commercial_flow
    commercial_flow.on_supplier_approved(db,auth.user,s)
    service.touch(s);followups.refresh_supplier(db,s);db.commit();db.refresh(s);return service.row(s)

@router.post('/{identifier}/archive',dependencies=WRITE)
def archive(identifier:uuid.UUID,body:ArchiveInput,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True);service.version_check(s,body.expected_updated_at)
    if s.archived_at is not None:raise HTTPException(409,'Fornecedor já está arquivado.')
    now=datetime.now(timezone.utc);service.audit(db,s,auth.user,'supplier_archived',{'reason':body.reason.strip()})
    s.archived_at=now;s.archived_by=auth.user.id;service.touch(s);followups.refresh_supplier(db,s);db.commit();db.refresh(s)
    return service.row(s)

@router.post('/{identifier}/restore',dependencies=WRITE)
def restore(identifier:uuid.UUID,body:ArchiveInput,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True);service.version_check(s,body.expected_updated_at)
    if s.archived_at is None:raise HTTPException(409,'Fornecedor não está arquivado.')
    service.audit(db,s,auth.user,'supplier_restored',{})
    s.archived_at=None;s.archived_by=None;service.touch(s);followups.refresh_supplier(db,s);db.commit();db.refresh(s)
    return service.row(s)

def child(db,user,supplier,model,identifier):
    obj=db.scalar(select(model).where(model.id==identifier,model.supplier_id==supplier.id,model.organization_id==user.organization_id))
    if obj is None:raise HTTPException(404,'Registro não encontrado.')
    return obj

@router.post('/{identifier}/contacts',dependencies=WRITE)
@router.put('/{identifier}/contacts/{contact_id}',dependencies=WRITE)
def contact(identifier:uuid.UUID,body:ContactInput,db:DbSession,auth:CurrentAuth,contact_id:uuid.UUID|None=None):
    s=service.scope(db,auth.user,identifier,True)
    if body.is_primary:
        for c in db.scalars(select(SupplierContact).where(SupplierContact.supplier_id==s.id,SupplierContact.organization_id==s.organization_id)):
            c.data={**c.data,'is_primary':False}
    c=child(db,auth.user,s,SupplierContact,contact_id) if contact_id else SupplierContact(supplier_id=s.id,organization_id=s.organization_id,actor_id=auth.user.id)
    c.data=body.model_dump();db.add(c);service.audit(db,s,auth.user,'contact_updated' if contact_id else 'contact_created',{'name':body.name});service.touch(s);db.commit();return service.row(c)

@router.post('/{identifier}/interactions',dependencies=WRITE)
def interaction(identifier:uuid.UUID,body:InteractionInput,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True);service.audit(db,s,auth.user,'interaction_created',body.model_dump())
    s.data={**s.data,'last_interaction':datetime.now(timezone.utc).isoformat()};service.touch(s);followups.refresh_supplier(db,s);db.commit();return {'ok':True}

@router.post('/{identifier}/tasks',dependencies=WRITE)
@router.put('/{identifier}/tasks/{task_id}',dependencies=WRITE)
def task(identifier:uuid.UUID,body:TaskInput,db:DbSession,auth:CurrentAuth,task_id:uuid.UUID|None=None):
    s=service.scope(db,auth.user,identifier,True)
    t=child(db,auth.user,s,SupplierTask,task_id) if task_id else SupplierTask(supplier_id=s.id,organization_id=s.organization_id,actor_id=auth.user.id)
    if task_id and body.assignee_user_id and body.assignee_user_id==t.assignee_user_id:  # editar sem trocar o responsável já definido
        owner=service.responsible(db,auth.user,body.assignee_user_id).id
    else:  # mesma regra do Planner: vendedor só atribui a si mesmo; gestor atribui a usuário ativo da organização
        from app.services.planner_hub import eligible_assignee
        owner=eligible_assignee(db,auth.user,body.assignee_user_id).id
    completed=(t.data or {}).get('completed_at') if (t.data or {}).get('status')=='concluida' else None
    t.assignee_user_id=owner;t.data=body.model_dump(mode='json',exclude={'assignee_user_id'})
    t.data['completed_at']=(completed or datetime.now(timezone.utc).isoformat()) if body.status=='concluida' else None
    db.add(t);service.audit(db,s,auth.user,'task_completed' if body.status=='concluida' else 'task_updated' if task_id else 'task_created',{'title':body.title});service.touch(s);followups.refresh_supplier(db,s)
    db.flush();notifications.sync_task_alerts(db,t,actor=auth.user)  # aviso a quem recebeu a tarefa (central de notificações)
    db.commit();return service.row(t)

def storage(settings):
    root=Path(settings.supplier_storage_dir).resolve();root.mkdir(parents=True,exist_ok=True);return root

def document_path(settings,user,identifier,doc_id):
    return storage(settings)/str(user.organization_id)/str(identifier)/str(doc_id)

MIMES={'.pdf':'application/pdf','.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg',
       '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
       '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document', '.csv':'text/csv','.txt':'text/plain',
       '.xls':'application/vnd.ms-excel'}
OLE=b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'

def save_upload(file,path):
    """Validated streaming write (name, extension, signature, 20 MiB, SHA-256). Removes the file on any error.
    Shared by document upload and by the ficha of a supplier still being created with AI."""
    name=file.filename or ''
    if len(name)>200 or any(ord(c)<32 for c in name) or any(c in name for c in ('/','\\')) or name in {'.','..'}:raise HTTPException(422,'Nome de arquivo inválido.')
    suffix=Path(name).suffix.lower()
    if suffix not in MIMES:raise HTTPException(422,'Formato não permitido. Use PDF, PNG, JPG, XLSX, XLS, DOCX, CSV ou TXT.')
    path.parent.mkdir(parents=True,exist_ok=True)
    digest=hashlib.sha256();size=0;head=b''
    try:
        with path.open('xb') as out:
            while chunk:=file.file.read(1024*1024):
                size+=len(chunk)
                if size>20*1024**2:raise HTTPException(413,'Documento acima de 20 MiB.')
                if not head:head=chunk[:1024]
                digest.update(chunk);out.write(chunk)
        from app.services.local_uploads import signature_ok
        valid=head.startswith(OLE) if suffix=='.xls' else signature_ok('.zip' if suffix in {'.xlsx','.docx'} else '.csv' if suffix=='.txt' else suffix,head)
        if not size or not valid:raise HTTPException(422,'Conteúdo não corresponde ao formato.')
    except BaseException:
        path.unlink(missing_ok=True);raise
    finally:file.file.close()
    return {'original_name':name,'mime':MIMES[suffix],'size':size,'sha256':digest.hexdigest()}

@router.post('/{identifier}/documents',dependencies=WRITE)
def document(identifier:uuid.UUID,db:DbSession,auth:CurrentAuth,settings:AppSettings,
             file:Annotated[UploadFile,File()],category:Annotated[str,Form()]='Outros',description:Annotated[str,Form(max_length=4000)]=''):
    s=service.scope(db,auth.user,identifier,True)
    if category not in service.CATEGORIES:raise HTTPException(422,'Categoria inválida.')
    doc_id=uuid.uuid4();path=document_path(settings,auth.user,identifier,doc_id)
    meta=save_upload(file,path)
    try:
        doc=SupplierDocument(id=doc_id,supplier_id=s.id,organization_id=s.organization_id,actor_id=auth.user.id,
            data={**meta,'category':category,'description':description,'status':'Em revisão','valid_until':None,'start_date':None,'version':''})
        db.add(doc);service.audit(db,s,auth.user,'document_uploaded',{'name':meta['original_name'],'category':category});service.touch(s);followups.refresh_supplier(db,s);db.commit();return service.row(doc)
    except BaseException:
        db.rollback();path.unlink(missing_ok=True);raise

@router.put('/{identifier}/documents/{document_id}',dependencies=WRITE)
def organize(identifier:uuid.UUID,document_id:uuid.UUID,body:DocumentInput,db:DbSession,auth:CurrentAuth):
    s=service.scope(db,auth.user,identifier,True);doc=child(db,auth.user,s,SupplierDocument,document_id)
    if body.category not in service.CATEGORIES:raise HTTPException(422,'Categoria inválida.')
    doc.data={**doc.data,**body.model_dump(mode='json')};service.audit(db,s,auth.user,'document_updated',{'document_id':str(doc.id)});service.touch(s);followups.refresh_supplier(db,s);db.commit();return service.row(doc)

@router.get('/{identifier}/documents/{document_id}/download')
def download(identifier:uuid.UUID,document_id:uuid.UUID,db:DbSession,auth:CurrentAuth,settings:AppSettings):
    s=service.scope(db,auth.user,identifier);doc=child(db,auth.user,s,SupplierDocument,document_id)
    path=document_path(settings,auth.user,identifier,document_id)
    if not path.is_file():raise HTTPException(404,'Arquivo indisponível.')
    return FileResponse(path,media_type=doc.data['mime'],filename=doc.data['original_name'],headers={'X-Content-Type-Options':'nosniff','Cache-Control':'no-store'})

def quarantine_documents(settings,supplier):
    """Move exclusive files out of the authorized download tree; never silently destroy them."""
    root=storage(settings);origin=root/str(supplier.organization_id)/str(supplier.id)
    if not origin.exists():return None,None,0
    count=sum(1 for item in origin.rglob('*') if item.is_file())
    # Keep the quarantine path below the legacy Windows MAX_PATH limit while
    # retaining a sortable timestamp and enough random entropy for uniqueness.
    quarantine_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:12]
    destination=root/'_deleted'/str(supplier.organization_id)/str(supplier.id)/quarantine_id
    destination.parent.mkdir(parents=True,exist_ok=True);os.replace(origin,destination)
    return origin,destination,count

@router.delete('/{identifier}',dependencies=WRITE)
def delete_supplier(identifier:uuid.UUID,body:DeleteInput,db:DbSession,auth:CurrentAuth,settings:AppSettings):
    if auth.user.role not in MANAGERS:raise HTTPException(403,'Somente gestores e desenvolvedores podem excluir definitivamente.')
    s=service.scope(db,auth.user,identifier,True);service.version_check(s,body.expected_updated_at)
    if body.confirm_name.strip()!=s.name:raise HTTPException(422,'Digite exatamente o nome do fornecedor para confirmar.')
    contacts=list(db.scalars(select(SupplierContact).where(SupplierContact.supplier_id==s.id,SupplierContact.organization_id==s.organization_id)))
    tasks=list(db.scalars(select(SupplierTask).where(SupplierTask.supplier_id==s.id,SupplierTask.organization_id==s.organization_id)))
    documents=list(db.scalars(select(SupplierDocument).where(SupplierDocument.supplier_id==s.id,SupplierDocument.organization_id==s.organization_id)))
    history=list(db.scalars(select(SupplierInteraction).where(SupplierInteraction.supplier_id==s.id,SupplierInteraction.organization_id==s.organization_id)))
    runs=list(db.scalars(select(SupplierAIRun).where(SupplierAIRun.supplier_id==s.id,SupplierAIRun.organization_id==s.organization_id)))
    counts={'contacts':len(contacts),'tasks':len(tasks),'documents':len(documents),'history':len(history),'ai_runs_detached':len(runs)}
    origin=quarantine=None
    try:
        origin,quarantine,file_count=quarantine_documents(settings,s)
        followups.close_for_deleted_supplier(db,s,auth.user)  # cada item cancelado registra a própria auditoria
        for run in runs:
            run.supplier_id=None;run.status='supplier_deleted'
            run.data={**(run.data or {}),'supplier_deleted_at':datetime.now(timezone.utc).isoformat()}
        for item in (*contacts,*tasks,*documents,*history):db.delete(item)
        db.flush();db.delete(s);db.flush()
        db.add(SupplierDeletionAudit(organization_id=s.organization_id,actor_id=auth.user.id,supplier_id=s.id,supplier_name=s.name,
            data={**counts,'physical_files':file_count,'document_policy':'quarantined' if quarantine else 'no_physical_directory',
                  'quarantine_path':quarantine.relative_to(storage(settings)).as_posix() if quarantine else None,
                  'document_files':[{'id':str(d.id),'category':d.data.get('category'),'sha256':d.data.get('sha256')} for d in documents],
                  'stage':s.stage,'was_archived':s.archived_at is not None,'reason':body.reason.strip()}))
        db.commit()
    except BaseException:
        db.rollback()
        if quarantine is not None and quarantine.exists():
            origin.parent.mkdir(parents=True,exist_ok=True);os.replace(quarantine,origin)
        raise
    return {'ok':True,'supplier_id':str(identifier),'counts':counts,'document_policy':'quarantined' if quarantine else 'no_physical_directory'}
