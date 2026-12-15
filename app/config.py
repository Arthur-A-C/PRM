from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.upload_limits import DEFAULT_FILE_MIB


class Settings(BaseSettings):
    """Configuração obtida do ambiente e do arquivo .env local."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="PRM_",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "PRM"
    supplier_storage_dir: str = "data/suppliers"
    # Central de Exportações: arquivos gerados em segundo plano, baixados só por quem pediu e apagados ao expirar.
    export_storage_dir: str = "data/exports/central"
    export_retention_hours: int = Field(default=24, ge=1, le=168)
    export_max_rows_per_dataset: int = Field(default=500_000, ge=1000, le=5_000_000)
    export_max_active_jobs_per_user: int = Field(default=2, ge=1, le=10)
    # Follow-up automático de fornecedores (worker de alertas). Prazos em dias corridos; ver app/services/supplier_followups.py.
    supplier_followup_inactive_days: int = Field(default=3, ge=1, le=90)
    supplier_waiting_reply_days: int = Field(default=5, ge=1, le=90)
    supplier_document_warning_days: tuple[int, ...] = (30, 7, 0)
    supplier_registration_grace_days: int = Field(default=2, ge=0, le=60)
    # Preencher fornecedor com IA: chave/modelo próprios, independentes da IA de reuniões e datasheets.
    supplier_ai_api_key: SecretStr = Field(default=SecretStr(""), repr=False)
    supplier_ai_allow_shared_key: bool = False
    supplier_ai_model: str = ""
    supplier_ai_effort: str = "low"
    supplier_ai_timeout_seconds: int = Field(default=60, ge=10, le=300)
    supplier_ai_max_retries: int = Field(default=2, ge=0, le=5)
    supplier_ai_max_output_tokens: int = Field(default=8000, ge=1024, le=32000)
    supplier_ai_max_input_chars: int = Field(default=60000, ge=5000, le=400000)
    supplier_ai_max_pages: int = Field(default=12, ge=1, le=20)
    supplier_ai_page_max_bytes: int = Field(default=1500000, ge=50000, le=5000000)
    supplier_ai_page_text_chars: int = Field(default=12000, ge=1000, le=50000)
    supplier_ai_fetch_timeout_seconds: int = Field(default=10, ge=2, le=30)
    supplier_ai_crawl_seconds: int = Field(default=45, ge=5, le=180)
    supplier_ai_max_document_pages: int = Field(default=30, ge=1, le=200)
    supplier_ai_max_images: int = Field(default=4, ge=0, le=10)
    supplier_ai_cache_minutes: int = Field(default=60, ge=0, le=1440)
    supplier_ai_max_runs_per_hour: int = Field(default=30, ge=1, le=500)
    environment: str = "development"
    database_url: str | None = Field(default=None, repr=False)
    session_cookie_name: str = "prm_session"
    csrf_cookie_name: str = "prm_csrf"
    session_cookie_secure: bool = False
    # Validade absoluta da sessão completa (login + 2FA): 168 h = 7 dias corridos; não é renovada pelo uso.
    session_ttl_hours: int = Field(default=168, ge=1, le=168)
    organization_name: str = "Organização PRM"
    organization_timezone: str = "America/Sao_Paulo"
    max_upload_mib: int = Field(default=20, ge=1, le=100)
    max_import_rows: int = Field(default=50_000, ge=1, le=500_000)
    catalog_upload_mib: int = Field(default=50, ge=1, le=1024)
    meeting_storage_dir: str = "data/meetings"
    meeting_text_max_bytes: int = Field(default=2097152, ge=1024)
    meeting_ai_provider: str = "anthropic"
    meeting_ai_model: str = ""
    meeting_ai_timeout_seconds: int = Field(default=120, ge=10, le=600)
    meeting_ai_max_retries: int = Field(default=1, ge=0, le=3)
    meeting_ai_max_output_tokens: int = Field(default=16000, ge=1024, le=64000)
    meeting_ai_max_input_tokens: int = Field(default=100000, ge=1000, le=1000000)
    meeting_enable_fixture: bool = False
    audio_max_bytes: int = Field(default=262144000, ge=1024)
    audio_max_duration_seconds: int = Field(default=14400, ge=1, le=86400)
    asr_python: str = ""
    asr_model: str = "small"
    asr_model_cache_dir: str = "data/meetings/models"
    asr_language: str = "pt"
    asr_timeout_seconds: int = Field(default=14400, ge=30)
    asr_memory_mib: int = Field(default=4096, ge=512, le=32768)
    meeting_retention_days: int = Field(default=365, ge=1)
    batch_storage_dir: str = "data/datasheet_batches"
    batch_upload_mib: int = Field(default=100, ge=1, le=1024)
    batch_expanded_mib: int = Field(default=500, ge=1, le=4096)
    batch_max_files: int = Field(default=1000, ge=2, le=10000)
    batch_max_products: int = Field(default=500, ge=1, le=5000)
    batch_max_ratio: int = Field(default=200, ge=1, le=1000)
    batch_concurrency: int = Field(default=1, ge=1, le=8)
    batch_timeout_seconds: int = Field(default=900, ge=30, le=7200)
    batch_max_attempts: int = Field(default=3, ge=1, le=5)
    batch_retention_days: int = Field(default=90, ge=1, le=3650)
    upload_storage_dir: str = "data/uploads"
    upload_max_mib: int = Field(default=2048, ge=1, le=20480)
    upload_max_file_mib: int = Field(default=DEFAULT_FILE_MIB, ge=1, le=DEFAULT_FILE_MIB)
    upload_max_files: int = Field(default=5000, ge=1, le=20000)
    upload_chunk_mib: int = Field(default=8, ge=1, le=64)
    upload_retention_hours: int = Field(default=24, ge=1, le=720)
    upload_max_open: int = Field(default=10, ge=1, le=100)
    # Pauta Semanal: read-only GitHub metadata (token stays in the backend; fine-grained, read-only scopes).
    github_token: SecretStr = Field(default=SecretStr(""), repr=False)
    github_repository: str = "Arthur-A-C/PRM"
    github_api_url: str = "https://api.github.com"
    github_timeout_seconds: int = Field(default=20, ge=5, le=120)
    # Commit running in production, set at deployment. Only this proves "implantado".
    deployed_commit: str = ""
    # Exposição na internet. A documentação interativa (/docs, /redoc, /openapi.json) lista todas as rotas
    # internas: fica desligada por padrão e só deve ser ligada em desenvolvimento.
    api_docs_enabled: bool = False
    # Nomes de host aceitos no cabeçalho Host, separados por vírgula (ex.: "prm.empresa.com.br"). Vazio = sem
    # verificação (uso local). 127.0.0.1/localhost são sempre aceitos para o healthcheck dentro do contêiner.
    allowed_hosts: str = ""
    # Limite de tentativas de login erradas dentro da janela (conta+IP, IP e conta de qualquer IP); ver login_throttle.
    login_window_minutes: int = Field(default=15, ge=1, le=1440)
    login_max_failures_per_account: int = Field(default=5, ge=1, le=100)
    login_max_failures_per_ip: int = Field(default=20, ge=1, le=1000)
    login_max_failures_global: int = Field(default=50, ge=5, le=10000)
    # Tamanho mínimo das senhas novas (contas existentes continuam entrando com a senha atual).
    password_min_length: int = Field(default=8, ge=8, le=128)
    # Contas antigas com senha abaixo do mínimo: o login correto não abre sessão e leva à troca obrigatória.
    enforce_password_policy_on_login: bool = True
    # Sessões: expiração por inatividade (0 = desligada); o limite máximo continua session_ttl_hours.
    # Desligada por padrão: o funcionário fica conectado até 7 dias no mesmo navegador (decisão de 01/12/2026).
    # Em computador compartilhado, use "Sair"; para voltar a exigir login após inatividade, defina minutos aqui.
    session_idle_minutes: int = Field(default=0, ge=0, le=10080)
    # --- Central de Segurança / 2FA (TOTP RFC 6238); ver docs/SEGURANCA_2FA.md ---------------------------------
    # Disponibiliza a ativação voluntária do 2FA. Desligar NÃO desativa o 2FA de quem já o ativou.
    mfa_enabled: bool = False
    # Piloto (fase 2): e-mails autorizados a ativar, separados por vírgula. Vazio = todos (quando mfa_enabled).
    mfa_pilot_emails: str = ""
    # Chaves AES-256-GCM dos segredos TOTP: "id:base64url(32 bytes)" separadas por vírgula; a primeira cifra, as
    # demais só decifram (rotação). Alternativa: arquivo (Docker secret) com o mesmo formato. Nunca no banco/Git.
    mfa_encryption_keys: SecretStr = Field(default=SecretStr(""), repr=False)
    mfa_encryption_keys_file: str = ""
    mfa_issuer: str = "PRM"
    mfa_cookie_name: str = "prm_mfa"
    mfa_enrollment_minutes: int = Field(default=10, ge=2, le=60)
    mfa_challenge_minutes: int = Field(default=5, ge=1, le=30)
    mfa_challenge_max_attempts: int = Field(default=5, ge=1, le=20)
    # Tolerância de relógio, em intervalos de 30 s para cada lado (1 = ±30 s).
    mfa_valid_window: int = Field(default=1, ge=0, le=2)
    # Códigos 2FA errados por conta (qualquer IP) dentro de PRM_LOGIN_WINDOW_MINUTES.
    mfa_max_failures: int = Field(default=10, ge=3, le=100)
    # Corpo máximo de POST/PUT/PATCH/DELETE sem sessão válida (login, 2FA): app/services/body_limit.py.
    anonymous_body_limit_kib: int = Field(default=1024, ge=16, le=65536)
    # Trava progressiva do 2º fator: N códigos errados desde o último login completo (em até 7 dias) bloqueiam o
    # 2FA da conta por mfa_lockout_hours a partir do último erro. Sem isso, 10 erros/15 min deixam ~960 palpites/dia.
    mfa_lockout_failures: int = Field(default=30, ge=10, le=500)
    mfa_lockout_hours: int = Field(default=24, ge=1, le=168)
    mfa_recovery_codes: int = Field(default=10, ge=5, le=20)
    # Reautenticação (senha + 2FA, se ativo) vale por este tempo para ações sensíveis.
    reauth_minutes: int = Field(default=10, ge=1, le=60)
    # Autenticação reforçada para operações nas lojas: off | audit (só registra) | enforce (exige e o worker confere).
    store_strong_auth: str = Field(default="audit", pattern="^(off|audit|enforce)$")
    # Validade da autorização persistente usada pelo worker (lotes grandes levam horas).
    store_authorization_hours: int = Field(default=12, ge=1, le=72)
    # Radar de Produtos: coleta pública limitada, sem busca geral/IA por padrão.
    radar_max_products: int = Field(default=50, ge=1, le=50)
    radar_fetch_timeout_seconds: int = Field(default=15, ge=3, le=60)
    radar_page_max_bytes: int = Field(default=2_000_000, ge=50_000, le=5_000_000)
    radar_sitemap_max_bytes: int = Field(default=5_000_000, ge=50_000, le=20_000_000)
    radar_max_rate_delay_seconds: int = Field(default=10, ge=0, le=60)
    # Fontes "catálogo de fabricante" (coleta completa do catálogo público de um fabricante, sem baixar arquivos).
    radar_catalog_max_products: int = Field(default=3000, ge=1, le=20000)
    radar_catalog_max_pages: int = Field(default=2500, ge=10, le=20000)
    radar_catalog_retries: int = Field(default=2, ge=0, le=5)
    radar_worker_poll_seconds: int = Field(default=5, ge=1, le=60)
    radar_ai_enabled: bool = False
    radar_ai_model: str = ""
    radar_ai_max_calls_per_search: int = Field(default=5, ge=0, le=20)
    radar_ai_max_output_tokens: int = Field(default=2000, ge=256, le=8000)
    radar_brave_api_key: SecretStr = Field(default=SecretStr(""), repr=False)
    # Descoberta automática (Radar 2.0): limites de custo e de cortesia. Cada consulta Brave é uma requisição paga.
    radar_brave_max_queries_per_search: int = Field(default=8, ge=1, le=30)
    radar_brave_daily_query_limit: int = Field(default=60, ge=0, le=2000)
    radar_brave_results_per_query: int = Field(default=20, ge=5, le=20)
    radar_brave_timeout_seconds: int = Field(default=15, ge=3, le=60)
    # Só para a estimativa exibida antes de iniciar (conferir o preço vigente no painel da Brave).
    radar_brave_cost_per_request_usd: float = Field(default=0.005, ge=0, le=1)
    radar_discovery_cache_seconds: int = Field(default=86_400, ge=0, le=604_800)
    radar_max_pages_per_domain: int = Field(default=4, ge=1, le=20)
    radar_max_domains_per_search: int = Field(default=25, ge=1, le=100)
    radar_max_search_seconds: int = Field(default=900, ge=60, le=3600)
    # Web Scraping de Concorrentes: cada coleta lê o site inteiro (todos os produtos publicados). Limites só de
    # segurança: um site com milhares de produtos e 3 s entre páginas leva horas; o worker do Radar fica ocupado.
    competitor_max_products: int = Field(default=20000, ge=50, le=60000)
    competitor_max_search_seconds: int = Field(default=8 * 3600, ge=600, le=24 * 3600)
    # Domínios nossos (lojas próprias) que nunca devem ser tratados como concorrentes; separados por vírgula.
    radar_excluded_domains: str = ""

    # PRM Intelligence (docs/PRM_INTELLIGENCE.md). Desligado por padrão: sem a flag, menu, página e API somem.
    intelligence_enabled: bool = False
    intelligence_provider: str = "anthropic"
    intelligence_api_key: SecretStr = Field(default=SecretStr(""), repr=False)
    intelligence_allow_shared_key: bool = False  # true = sem chave própria, usa ANTHROPIC_API_KEY
    # Modelo inicial de testes: Claude Haiku 5.5 (o mais barato). Trocar por claude-sonnet-5-5 / claude-opus-5-5 só aqui.
    intelligence_model: str = "claude-haiku-5-5"
    intelligence_effort: str = "medium"
    # Fallback do servidor quando o modelo recusa por segurança: desligado (nunca troca para um modelo mais caro).
    intelligence_fallbacks: bool = False
    # Preços em US$ por milhão de tokens, para a estimativa de custo. JSON opcional que substitui a tabela interna,
    # ex.: {"claude-haiku-5-5": {"input": 0.1, "output": 0.5}}.
    intelligence_prices_json: str = ""
    intelligence_timeout_seconds: int = Field(default=120, ge=10, le=600)
    intelligence_max_retries: int = Field(default=2, ge=0, le=5)
    intelligence_max_output_tokens: int = Field(default=16000, ge=1024, le=64000)
    # Limites por pergunta: rodadas modelo→ferramentas e chamadas de ferramenta (controle de custo e de laços).
    intelligence_max_tool_rounds: int = Field(default=8, ge=1, le=20)
    intelligence_max_tool_calls: int = Field(default=20, ge=1, le=60)
    intelligence_history_messages: int = Field(default=30, ge=0, le=80)
    intelligence_history_chars: int = Field(default=24000, ge=2000, le=200000)
    intelligence_daily_requests_per_user: int = Field(default=150, ge=1, le=5000)
    intelligence_max_message_chars: int = Field(default=8000, ge=200, le=50000)
    # Autonomia: true = toda alteração no PRM pede confirmação no chat; false = alterações internas simples executam direto.
    intelligence_confirm_writes: bool = True
    intelligence_confirmation_minutes: int = Field(default=15, ge=1, le=240)
    # Contatos de fornecedores (e-mail/telefone) não vão para o provedor externo, a menos que liberado.
    intelligence_share_contact_details: bool = False
    intelligence_retention_days: int = Field(default=180, ge=7, le=3650)
    # Anexos do chat (imagens, PDF, planilhas, documentos). Guardados fora do banco, apagados pela retenção.
    intelligence_storage_dir: str = "data/intelligence"
    intelligence_max_file_mb: int = Field(default=20, ge=1, le=50)
    intelligence_max_files_per_message: int = Field(default=5, ge=1, le=10)
    intelligence_file_text_chars: int = Field(default=60000, ge=2000, le=400000)
    # Microsoft Graph (permissões delegadas, cada funcionário conecta a própria conta). Ver docs/PRM_INTELLIGENCE.md.
    intelligence_ms_client_id: str = ""
    intelligence_ms_client_secret: SecretStr = Field(default=SecretStr(""), repr=False)
    intelligence_ms_tenant: str = "common"
    intelligence_ms_redirect_uri: str = ""
    intelligence_ms_scopes: str = "User.Read offline_access Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite"
    # Chave AES-256 (base64, 32 bytes) que cifra os tokens Microsoft. Sem ela, a conexão Microsoft fica indisponível.
    intelligence_token_key: SecretStr = Field(default=SecretStr(""), repr=False)
    # Memória individual persistente (somente contexto relevante é injetado por pergunta).
    intelligence_memory_max_items: int = Field(default=200, ge=10, le=1000)
    intelligence_memory_retrieve_limit: int = Field(default=8, ge=1, le=20)
    intelligence_memory_context_chars: int = Field(default=2400, ge=400, le=8000)
    # Negociações paradas (notificação inteligente na etapa de negociação).
    supplier_stalled_negotiation_days: int = Field(default=7, ge=1, le=90)
    # Endpoints de automação (n8n). Desligados por padrão; cada token age como um funcionário real.
    intelligence_automation_enabled: bool = False
    # Motor proativo e seleção dinâmica de capacidades (Fase 3).
    intelligence_proactive_enabled: bool = True
    intelligence_proactive_interval_seconds: int = Field(default=120, ge=30, le=3600)
    intelligence_proactive_ai_enabled: bool = True
    intelligence_proactive_ai_daily_limit: int = Field(default=30, ge=0, le=200)
    intelligence_max_selected_tools: int = Field(default=28, ge=8, le=60)

    @model_validator(mode="after")
    def _secure_cookie_in_production(self):
        # Sem PRM_SESSION_COOKIE_SECURE explícito, produção usa cookie Secure (só HTTPS). Desenvolvimento local
        # em HTTP continua funcionando; quem precisar de HTTP em produção define a variável como false.
        if "session_cookie_secure" not in self.model_fields_set and self.environment.strip().lower() in {"production", "prod"}:
            self.session_cookie_secure = True
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()

