"""Descoberta de URLs públicas por buscadores (Radar 2.0).

`SearchProvider` é a fronteira: o Radar só depende de `search(query, count) -> [SearchHit]`. A Brave Search API é o
primeiro provedor. O buscador apenas DESCOBRE URLs; quem abre as páginas continua sendo o coletor do Radar
(robots.txt, Crawl-delay, HTTP 429, SSRF, limites). Resultados do provedor não são persistidos: o cache é só em memória
do processo e expira (``radar_discovery_cache_seconds``); a chave nunca aparece em mensagens, logs ou respostas.
"""
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from app.services.radar_extract import canonical_url
from app.services.supplier_web import site_host

PRODUCT_PATH_HINTS = ("produto", "product", "/p/", "item", "loja", "shop", "catalogo", "comprar", ".html")
# Fontes que não são páginas de produto de empresas (redes sociais, vídeo, enciclopédia, reclamações, governo, ensino).
EXCLUDED_HOSTS = ("youtube.com", "youtu.be", "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
                  "tiktok.com", "pinterest.com", "wikipedia.org", "reclameaqui.com.br", "google.com", "bing.com",
                  "brave.com", "reddit.com", "scribd.com", "issuu.com", "slideshare.net", "blogspot.com", "medium.com")
EXCLUDED_SUFFIXES = (".gov.br", ".jus.br", ".leg.br", ".mil.br", ".edu.br", ".gov", ".edu")
EXCLUDED_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".jpg", ".jpeg",
                       ".png", ".gif", ".webp", ".svg", ".mp4", ".dwg", ".step", ".stp")


class SearchError(RuntimeError):
    """Falha do provedor. ``code``: missing_key, invalid_key, quota, rate_limited, timeout, unavailable, http, limit."""
    def __init__(self, code, message, retry_after=None):
        super().__init__(message)
        self.code, self.retry_after = code, retry_after


@dataclass
class SearchHit:
    url: str
    title: str = ""
    description: str = ""
    query: str = ""
    segment: str = ""
    rank: int = 0
    query_kind: str = ""          # "equivalence" (arquétipo técnico nosso) ou "discovery" (tipo/característica)
    anchor: dict = field(default_factory=dict)


class SearchProvider:
    code = "base"
    name = "Buscador"

    @property
    def available(self):
        return False

    def unavailable_reason(self):
        return "Nenhum provedor de busca configurado."

    def search(self, query, *, count=20):   # pragma: no cover - interface
        raise NotImplementedError


class _TTLCache:
    """Cache em memória (por processo) de respostas do provedor; evita pagar a mesma consulta duas vezes no dia."""
    def __init__(self, max_entries=500):
        self._data, self._lock, self.max_entries = {}, threading.Lock(), max_entries

    def get(self, key):
        with self._lock:
            value = self._data.get(key)
            if value and value[0] > time.monotonic():
                return value[1]
            self._data.pop(key, None)
            return None

    def put(self, key, value, ttl):
        if ttl <= 0: return
        with self._lock:
            if len(self._data) >= self.max_entries:
                self._data.pop(next(iter(self._data)))
            self._data[key] = (time.monotonic() + ttl, value)

    def clear(self):
        with self._lock: self._data.clear()


CACHE = _TTLCache()


class BraveSearchProvider(SearchProvider):
    """Brave Search API (web search). Documentação: https://api-dashboard.search.brave.com/app/documentation"""
    code = "brave"
    name = "Brave Search"
    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, settings, transport=None, cache=CACHE):
        self.settings, self.cache = settings, cache
        self._key = settings.radar_brave_api_key.get_secret_value().strip()
        self._transport = transport
        self.requests_made = 0     # consultas efetivamente enviadas (cobráveis); acertos de cache não contam

    @property
    def available(self):
        return bool(self._key)

    def unavailable_reason(self):
        return ("Chave da Brave Search API não configurada. Um administrador deve definir PRM_RADAR_BRAVE_API_KEY "
                "(ver docs/RADAR_DESCOBERTA.md).") if not self._key else ""

    def search(self, query, *, count=20):
        if not self._key:
            raise SearchError("missing_key", self.unavailable_reason())
        count = max(1, min(int(count), 20))
        cache_key = (self.code, query.strip().lower(), count)
        cached = self.cache.get(cache_key) if self.cache else None
        if cached is not None:
            return [SearchHit(**{**h.__dict__, "query": query}) for h in cached]
        params = {"q": query, "country": "BR", "search_lang": "pt-br", "ui_lang": "pt-BR", "count": count,
                  "safesearch": "moderate", "text_decorations": "false", "result_filter": "web"}
        headers = {"Accept": "application/json", "X-Subscription-Token": self._key}
        try:
            with httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(self.settings.radar_brave_timeout_seconds)) as client:
                self.requests_made += 1
                response = client.get(self.ENDPOINT, params=params, headers=headers)
        except httpx.TimeoutException:
            raise SearchError("timeout", "A Brave Search API não respondeu dentro do tempo limite.") from None
        except httpx.HTTPError:
            raise SearchError("unavailable", "Falha de rede ao consultar a Brave Search API.") from None
        status = response.status_code
        if status in (401, 403):
            raise SearchError("invalid_key", "A Brave Search API recusou a chave configurada (HTTP %d)." % status)
        if status == 402:
            raise SearchError("quota", "Plano/créditos da Brave Search API esgotados (HTTP 402).")
        if status == 429:
            reset = response.headers.get("retry-after") or (response.headers.get("x-ratelimit-reset") or "").split(",")[0]
            retry = int(reset) if str(reset).strip().isdigit() else None
            raise SearchError("rate_limited", "Limite de consultas da Brave Search API atingido (HTTP 429).", retry)
        if status >= 500:
            raise SearchError("unavailable", "Brave Search API indisponível (HTTP %d)." % status)
        if status != 200:
            raise SearchError("http", "Resposta inesperada da Brave Search API (HTTP %d)." % status)
        try:
            results = ((response.json() or {}).get("web") or {}).get("results") or []
        except ValueError:
            raise SearchError("http", "Resposta da Brave Search API não é JSON válido.") from None
        hits = [SearchHit(url=str(r.get("url") or ""), title=str(r.get("title") or "")[:300],
                          description=str(r.get("description") or "")[:500], query=query, rank=i)
                for i, r in enumerate(results) if isinstance(r, dict) and r.get("url")]
        if self.cache:
            self.cache.put(cache_key, hits, self.settings.radar_discovery_cache_seconds)
        return hits


def provider_for(settings):
    """Provedor configurado ou None (o Radar informa a ausência; nunca simula resultados)."""
    provider = BraveSearchProvider(settings)
    return provider if provider.available else None


def provider_status(settings):
    provider = BraveSearchProvider(settings)
    return {"code": provider.code, "name": provider.name, "configured": provider.available,
            "message": provider.unavailable_reason(),
            "max_queries_per_search": settings.radar_brave_max_queries_per_search,
            "daily_query_limit": settings.radar_brave_daily_query_limit}


def _excluded(host, path):
    host = (host or "").lower()
    if not host or any(host == h or host.endswith("." + h) for h in EXCLUDED_HOSTS): return True
    if host.endswith(EXCLUDED_SUFFIXES): return True
    return path.lower().endswith(EXCLUDED_EXTENSIONS)


@dataclass
class DomainBatch:
    host: str
    base_url: str
    urls: list = field(default_factory=list)
    hits: list = field(default_factory=list)
    score: float = 0.0


LISTING_PATH = re.compile(r"/(busca|buscar|search|pesquisa|resultado|resultados)(/|$)", re.I)
LISTING_QUERY = re.compile(r"(^|&)(q|s|k|search|busca|query|termo)=", re.I)


def is_listing(host, path, query):
    """Páginas de busca/listagem (ex.: lista.mercadolivre.com.br/painel-eletrico) não são páginas de produto."""
    return host.startswith(("lista.", "busca.", "search.")) or bool(LISTING_PATH.search(path or "")) or bool(
        LISTING_QUERY.search(query or ""))


def own_site(host, own_labels=(), excluded_domains=()):
    """Nossos próprios sites não são concorrentes: rótulo principal igual ao nome/código de uma fonte própria do catálogo
    (portwell.com.br ↔ fonte "Portwell") ou domínio listado em PRM_RADAR_EXCLUDED_DOMAINS."""
    host = site_host(host)
    if any(host == d or host.endswith("." + d) for d in excluded_domains if d): return True
    labels = {label for label in own_labels if label}
    first = host.split(".")[0]
    return first in labels or first.replace("-", "") in labels or any(part in labels for part in first.split("-"))


def group_candidates(hits, *, max_per_domain, max_domains, known_hosts=(), own_labels=(), excluded_domains=(),
                     seen_urls=()):
    """Normaliza, descarta o que não é página de empresa e agrupa por site; domínios .br e URLs de produto primeiro.
    A ordem final alterna segmentos, para que o teto de produtos não seja consumido por um único segmento.

    ``seen_urls``: páginas já lidas em pesquisas anteriores. Ficam por último (dentro do site e entre sites): o orçamento
    vai primeiro para o que ainda não foi descoberto. Um fornecedor conhecido continua elegível para páginas novas."""
    before = set(seen_urls)
    batches, seen, discarded = {}, set(), 0
    for hit in sorted(hits, key=lambda h: (canonical_url(h.url) in before, h.rank)):
        url = canonical_url(hit.url)
        parts = urlsplit(url) if url else None
        if not parts or parts.scheme not in ("http", "https") or parts.username or parts.password or parts.port not in (None, 80, 443):
            discarded += 1; continue
        host = site_host(parts.hostname)
        if (_excluded(host, parts.path) or url in seen or is_listing(host, parts.path, parts.query)
                or own_site(host, own_labels, excluded_domains)):
            discarded += 1; continue
        seen.add(url)
        batch = batches.get(host)
        if batch is None:
            batch = batches[host] = DomainBatch(host=host, base_url=f"{parts.scheme}://{parts.hostname}/")
            batch.score = (2.0 if host.endswith(".br") else 0.0) + (0.5 if host in known_hosts else 0.0)
        if len(batch.urls) >= max_per_domain:
            discarded += 1; continue
        product_like = any(h in parts.path.lower() for h in PRODUCT_PATH_HINTS)
        batch.urls.append(url); batch.hits.append(hit)
        if url in before:
            batch.score += 0.05          # já lida: só ocupa vaga que sobrar
        else:
            batch.score += (1.0 if product_like else 0.3) + max(0.0, 0.5 - hit.rank * 0.025)
    by_segment = {}
    for batch in sorted(batches.values(), key=lambda b: b.score, reverse=True):
        by_segment.setdefault(batch.hits[0].segment if batch.hits else "", []).append(batch)
    ordered, queues = [], list(by_segment.values())
    while any(queues):
        for queue in queues:
            if queue: ordered.append(queue.pop(0))
    return ordered[:max_domains], discarded + sum(len(b.urls) for b in ordered[max_domains:])


def is_brazilian(product, host):
    """Sinal verificável de mercado brasileiro: domínio .br, preço em BRL publicado ou página declarada em pt-BR."""
    host = (host or "").lower()
    if host.endswith(".br"): return True
    if host.endswith(".pt"): return False
    language = (product.get("language") or "").lower()
    if language.startswith("pt-br"): return True
    # O extrator assume BRL quando o JSON-LD omite a moeda; por isso BRL só conta sem idioma estrangeiro declarado.
    return (product.get("price") is not None and (product.get("currency") or "").upper() == "BRL"
            and (not language or language.startswith("pt")))
