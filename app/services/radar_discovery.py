"""Modular, bounded public-web discovery providers for Product Radar."""
import html
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.services.radar_extract import canonical_url, clean, extract_product, matches_criteria, page_links
from app.services.supplier_web import Blocked, check_url, make_transport, same_site, site_host

USER_AGENT = "PRM-Radar/1.0 (inteligencia de mercado; metadados publicos)"
MAX_CRAWL_DELAY_SECONDS = 60          # a robots.txt Crawl-delay above this stops the source instead of crawling
DEFAULT_PAUSE_SECONDS = 15 * 60       # cooldown after HTTP 429/503 when the site gives no longer Retry-After
PRODUCT_PATH_HINTS = ("produto", "product", "p/", "item", "catalogo", "catalog", "loja")


class DiscoveryError(RuntimeError):
    pass


class RateLimited(DiscoveryError):
    """The site asked us to slow down (HTTP 429, or 503 with Retry-After): stop the source for this run."""
    def __init__(self, status, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status, self.retry_after = status, retry_after


def retry_after_seconds(value):
    """Retry-After as seconds (delta or HTTP date), bounded to one week; None when absent/invalid."""
    value = (value or "").strip()
    if value.isdigit(): return min(int(value), 7 * 24 * 3600)
    try:
        delta = parsedate_to_datetime(value) - datetime.now(timezone.utc)
        return max(0, min(int(delta.total_seconds()), 7 * 24 * 3600))
    except (TypeError, ValueError, IndexError):
        return None


@dataclass
class DiscoveryResult:
    products: list = field(default_factory=list)
    pages: int = 0
    discarded: int = 0
    errors: list = field(default_factory=list)
    limitations: list = field(default_factory=list)
    pause_seconds: int | None = None
    catalog: dict | None = None          # resumo da varredura de catálogo de fabricante (fontes com adaptador)
    reasons: dict = field(default_factory=dict)   # motivo do descarte -> {"count": n, "examples": [url, ...]}
    notes: list = field(default_factory=list)     # o que a coleta fez (sitemap lido, páginas na fila...), para a tela

    def drop(self, reason, url=""):
        """Conta um descarte com o motivo e até 3 URLs de exemplo (a tela mostra por que nada virou produto)."""
        self.discarded += 1
        entry = self.reasons.setdefault(reason, {"count": 0, "examples": []})
        entry["count"] += 1
        if url and len(entry["examples"]) < 3: entry["examples"].append(url[:300])


DROP_OTHER_SITE = "link para outro site"
DROP_ROBOTS = "bloqueada pelo robots.txt do site"
DROP_REDIRECT = "redirecionou para outro site"
DROP_NOT_PRODUCT = "página sem dados de produto (institucional ou sem ficha)"
DROP_LISTING = "listagem ou categoria: não é produto, os links de produto dela foram seguidos"
# Documentos, mídia e áreas de conta nunca são visitados (a coleta é de dados de produto, sem fotos nem arquivos).
NOT_CRAWLABLE = re.compile(r"\.(pdf|zip|rar|7z|dwg|dxf|step|stp|igs|iges|stl|exe|msi|dmg|jpe?g|png|gif|webp|svg|mp4|"
                           r"mov|avi|docx?|xlsx?|pptx?|csv|txt|xml|json)$|/(login|logout|register|signup|sign-up|cart|"
                           r"checkout|account|minha-conta|carrinho|wishlist|compare)(/|$)", re.I)


def crawlable(url, base):
    """Mesmo endereço do site (sem subdomínios de documentação) e não é arquivo, mídia ou página de conta."""
    parts, home = urlsplit(url), urlsplit(base)
    same_host = (parts.hostname or "").removeprefix("www.") == (home.hostname or "").removeprefix("www.")
    return same_host and not NOT_CRAWLABLE.search(parts.path or "")
DROP_CRITERIA = "produto fora da palavra-chave da coleta"
MAX_CHILD_SITEMAPS = 6          # pesquisa comum: poucos sitemaps filhos
MAX_CHILD_SITEMAPS_FULL = 60    # coleta do site inteiro (concorrente): todos os sitemaps de produto do idioma principal
MAX_SITEMAP_URLS = 5000
MAX_SITEMAP_URLS_FULL = 60000
LOCALE_PREFIX = re.compile(r"^/[a-z]{2}(?:[-_][a-z]{2})?/", re.I)


def is_localized(url):
    """/es/..., /pt-br/...: cópia traduzida do mesmo catálogo (Shopify Markets, WPML). Repetiria os produtos."""
    return bool(LOCALE_PREFIX.match(urlsplit(url).path))


def _read_response(response, max_bytes, deadline=None, clock=time.monotonic):
    """Lê o corpo limitado em bytes e, com deadline, também no tempo total (o timeout do httpx é por leitura)."""
    total, chunks = 0, []
    for chunk in response.iter_bytes():
        if deadline is not None and clock() > deadline:
            raise DiscoveryError("Tempo esgotado ao ler a resposta")
        total += len(chunk)
        if total > max_bytes:
            chunk = chunk[:max(0, max_bytes - (total - len(chunk)))]
        chunks.append(chunk)
        if total >= max_bytes: break
    return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")


class PublicClient:
    """No ambient proxies/cookies; every request and redirect is revalidated against SSRF."""
    def __init__(self, settings, transport=None, guard=check_url, clock=time.monotonic):
        self.settings, self.guard, self.clock = settings, guard, clock
        self.client = httpx.Client(transport=transport or make_transport(), follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(settings.radar_fetch_timeout_seconds),
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml,text/xml,text/plain", "Accept-Encoding": "identity"})

    def close(self): self.client.close()

    def get(self, url, *, max_bytes=None, allow_missing=False, allowed_site=None):
        max_bytes = max_bytes or self.settings.radar_page_max_bytes
        for _ in range(6):
            url = self.guard(url)
            if allowed_site and not same_site(url, allowed_site):
                raise Blocked("Redirecionamento para outro domínio foi bloqueado.")
            self.client.cookies.clear()
            try:
                with self.client.stream("GET", url) as response:
                    if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"]); continue
                    if response.status_code == 429 or (response.status_code == 503 and response.headers.get("retry-after")):
                        raise RateLimited(response.status_code, retry_after_seconds(response.headers.get("retry-after")))
                    if allow_missing and response.status_code in {401, 403, 404, 405, 410}:
                        return url, "", response.status_code
                    if response.status_code != 200:
                        raise DiscoveryError(f"HTTP {response.status_code}")
                    # prazo absoluto por resposta: 2x o timeout configurado, contra servidores "gota a gota"
                    deadline = self.clock() + 2 * self.settings.radar_fetch_timeout_seconds
                    return url, _read_response(response, max_bytes, deadline, self.clock), response.status_code
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                cause = exc.__cause__ or exc.__context__
                if isinstance(cause, Blocked): raise cause
                raise DiscoveryError("Falha de rede ou tempo esgotado") from None
        raise DiscoveryError("Redirecionamentos demais")

    def fetch_json(self, method, url, *, params=None, body=None, allowed_site=None, max_bytes=None):
        """Leitura de API pública (JSON). Sem redirecionamento: resposta diferente de 200 JSON vira None."""
        if method not in {"GET", "POST"}: raise ValueError("Método não permitido.")
        url = self.guard(url)
        if allowed_site and not same_site(url, allowed_site):
            raise Blocked("API em outro domínio foi bloqueada.")
        self.client.cookies.clear()
        headers = {"Accept": "application/json, text/plain, */*"}
        try:
            with self.client.stream(method, url, params=params, json=body, headers=headers) as response:
                if response.status_code == 429 or (response.status_code == 503 and response.headers.get("retry-after")):
                    raise RateLimited(response.status_code, retry_after_seconds(response.headers.get("retry-after")))
                if response.status_code != 200 or "json" not in response.headers.get("content-type", "").lower():
                    return None
                deadline = self.clock() + 2 * self.settings.radar_fetch_timeout_seconds
                text = _read_response(response, max_bytes or self.settings.radar_sitemap_max_bytes, deadline, self.clock)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            cause = exc.__cause__ or exc.__context__
            if isinstance(cause, Blocked): raise cause
            return None
        from app.services.radar_api import json_or_none
        return json_or_none(text)


SPA_MARKERS = ("__NUXT__", "__NEXT_DATA__", "/_nuxt/", "/_next/", "data-reactroot", 'id="app"', 'id="root"', "ng-version",
               'type="module"')


class ConfiguredSiteProvider:
    code = "configured_site"

    def __init__(self, settings, *, transport=None, guard=check_url, sleeper=time.sleep, clock=time.monotonic):
        self.settings, self.transport, self.guard, self.sleeper = settings, transport, guard, sleeper
        self.clock = clock

    def _robots(self, client, base_url):
        """RFC 9309: 4xx means no rules; unreachable (network error, 5xx, 429) means nothing may be crawled."""
        target = urljoin(base_url, "/robots.txt")
        try:
            final, body, status = client.get(target, max_bytes=250_000, allow_missing=True,
                                             allowed_site=site_host(urlsplit(base_url).hostname))
        except RateLimited:
            raise
        except (DiscoveryError, Blocked):
            return None, "unreachable"
        if status != 200 or not body: return None, "robots.txt não publicado."
        parser = RobotFileParser(); parser.set_url(final); parser.parse(body.splitlines())
        return parser, ""

    def _read_sitemap(self, client, url, source):
        """(tipo da raiz, URLs do mesmo site). Tipo: "urlset", "sitemapindex" ou "" quando não há sitemap legível."""
        _, body, _ = client.get(url, max_bytes=self.settings.radar_sitemap_max_bytes, allow_missing=True,
                                allowed_site=site_host(urlsplit(source.base_url).hostname))
        if not body: return "", []
        root = ET.fromstring(body)
        urls = [canonical_url(node.text or "", source.base_url) for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "loc"]
        return root.tag.rsplit("}", 1)[-1], [u for u in urls if u and same_site(u, site_host(urlsplit(source.base_url).hostname))]

    def _sitemap_urls(self, client, source, robots, notes=None, delay=0.0, full=False):
        notes = [] if notes is None else notes
        max_children = MAX_CHILD_SITEMAPS_FULL if full else MAX_CHILD_SITEMAPS
        max_urls = MAX_SITEMAP_URLS_FULL if full else MAX_SITEMAP_URLS
        configured = list((source.config or {}).get("seed_urls") or [])[:250]
        if configured:
            notes.append(f"{len(configured)} URL(s) de catálogo informada(s) no cadastro do concorrente.")
            return [canonical_url(url, source.base_url) for url in configured if canonical_url(url, source.base_url)]
        sitemap = canonical_url((source.config or {}).get("sitemap_url") or "/sitemap.xml", source.base_url)
        try:
            kind, urls = self._read_sitemap(client, sitemap, source)
            if kind == "sitemapindex" and urls:
                # Índice de sitemaps (Shopify, WordPress/Yoast, Magento...): as URLs são OUTROS sitemaps, não páginas.
                # Lê primeiro os de produto e os do idioma principal (caminho mais curto). Cópias traduzidas (/es/, /ru/)
                # ficam de fora quando existe o sitemap do idioma principal: seriam os mesmos produtos de novo.
                is_product = lambda u: any(h in u.lower() for h in ("product", "produto"))
                children = sorted(urls, key=lambda u: (not is_product(u), urlsplit(u).path.count("/"), u))
                if any(not is_localized(u) for u in children):
                    children = [u for u in children if not is_localized(u)]
                if full and any(is_product(u) for u in children):
                    children = [u for u in children if is_product(u)]   # site inteiro = todos os sitemaps de produto
                pages, known, read = [], set(), 0
                for child in children[:max_children]:
                    if robots and not robots.can_fetch(USER_AGENT, child): continue
                    if read and delay: self.sleeper(delay)
                    try:
                        child_kind, found = self._read_sitemap(client, child, source)
                    except (ET.ParseError, DiscoveryError, Blocked):
                        continue
                    read += 1
                    if child_kind == "urlset":
                        for u in found:
                            if u not in known: known.add(u); pages.append(u)
                    if len(pages) >= max_urls: break
                notes.append(f"Sitemap é um índice com {len(urls)} sitemap(s); {read} lido(s), produtos primeiro: "
                             f"{len(pages)} página(s) encontrada(s).")
                if pages: return pages[:max_urls]
            elif urls:
                notes.append(f"Sitemap lido: {len(urls)} página(s) encontrada(s).")
                return urls[:max_urls]
        except RateLimited:
            raise
        except (ET.ParseError, DiscoveryError, Blocked):
            pass
        if robots and not robots.can_fetch(USER_AGENT, source.base_url):
            notes.append("Sem sitemap utilizável e a página inicial é bloqueada pelo robots.txt.")
            return []
        try:
            final, body, _ = client.get(source.base_url, allowed_site=site_host(urlsplit(source.base_url).hostname))
            links = [url for url in page_links(final, body) if same_site(url, site_host(urlsplit(final).hostname))]
            notes.append(f"Sem sitemap utilizável: {len(links)} link(s) lido(s) da página inicial.")
            return links
        except RateLimited:
            raise
        except (DiscoveryError, Blocked):
            return []

    def _report(self, result, url, force=False):
        """Progresso ao vivo (callback opcional posto pelo radar_service), no máximo a cada 3 páginas."""
        progress = getattr(self, "progress", None)
        if progress and (force or result.pages % 3 == 0):
            try: progress(result, url)
            except Exception: pass

    def discover(self, source, criteria, limit, cancelled=lambda: False, deadline=None):
        """``deadline`` (relógio monotônico) é o orçamento total da pesquisa: ao estourar, a coleta para com resultado parcial."""
        result, client = DiscoveryResult(), PublicClient(self.settings, self.transport, self.guard, self.clock)
        try:
            base = self.guard(source.base_url)
            robots, limitation = self._robots(client, base)
            if limitation == "unreachable":
                result.limitations.append(f"{source.name}: robots.txt inacessível; por respeito às regras do site "
                                          "nenhuma página foi coletada.")
                return result
            if limitation: result.limitations.append(limitation)
            crawl_delay = 0.0
            if robots:
                rate = robots.request_rate(USER_AGENT)
                crawl_delay = max(float(robots.crawl_delay(USER_AGENT) or 0),
                                  (rate.seconds / rate.requests) if rate and rate.requests else 0)
            if crawl_delay > MAX_CRAWL_DELAY_SECONDS:
                result.limitations.append(f"{source.name}: robots.txt exige {crawl_delay:.0f}s entre páginas; coleta não realizada.")
                return result
            delay = max(min(source.rate_limit_seconds or 0, self.settings.radar_max_rate_delay_seconds), crawl_delay)
            adapter = (source.config or {}).get("catalog_adapter")
            if adapter:
                return self._catalog(client, source, criteria, limit, cancelled, robots, max(delay, 1.0), adapter, result,
                                     deadline)
            # Coleta do site inteiro (Web Scraping de Concorrentes): todos os produtos que o site publica, até o limite
            # de produtos e o tempo máximo da coleta; o rastreamento segue links por todo o site (não só um nível).
            full = bool((criteria or {}).get("full_site"))
            if full and not (source.config or {}).get("seed_urls"):
                # Antes do HTML: APIs públicas do próprio site (lojas WooCommerce/Shopify, sites montados por API).
                api_products = self._api_products(client, source, base, robots, delay, limit, cancelled, result)
                if api_products:
                    for product in api_products:
                        if matches_criteria(product, criteria): result.products.append(product)
                    self._report(result, "", force=True)
                    return result
            candidates = self._sitemap_urls(client, source, robots, result.notes, delay, full=full)
            # Concorrente (Web Scraping de Concorrentes): as URLs de catálogo informadas são listagens; os links de produto
            # dessas páginas entram na fila (um nível, mesmo site, mesmo orçamento de páginas, robots.txt em cada URL).
            follow = bool((source.config or {}).get("follow_links")) or full
            seeded = follow and bool((source.config or {}).get("seed_urls"))
            hints = [u for u in candidates if any(h in urlsplit(u).path.lower() for h in PRODUCT_PATH_HINTS)]
            if seeded: pass
            elif full:   # produtos primeiro, depois o resto; nunca documentos, mídia, conta ou subdomínio de documentação
                hint_set = set(hints)
                candidates = [u for u in hints + [u for u in candidates if u not in hint_set] if crawlable(u, base)] or candidates
            else: candidates = hints or candidates
            if full and not seeded:
                # Sitemap com produtos: só as páginas de produto (sem traduções). Sem sitemap: a página inicial é a
                # semente e o rastreamento percorre listagens, categorias e paginação atrás dos produtos.
                main = [u for u in candidates if not is_localized(u)]
                candidates = main or candidates
            seen = set()
            budget = max(len(candidates), limit * 3) if full else min(250, max(20, limit * 6))
            budget = min(budget, MAX_SITEMAP_URLS_FULL)
            queue = list(candidates[:budget])
            queued = set(queue)
            if candidates:
                result.notes.append(f"{len(queue)} página(s) na fila (limite de {budget} por coleta"
                                    + (f"; {len(hints)} com cara de produto" if hints and not seeded else "") + ").")
            self._report(result, "", force=True)
            harvested = set()
            card_pages = 0
            index = 0
            while index < len(queue):
                origin = queue[index]; index += 1
                if cancelled() or len(result.products) >= limit: break
                if deadline is not None and self.clock() > deadline:
                    result.limitations.append(f"{source.name}: tempo máximo da pesquisa atingido; coleta parcial.")
                    break
                url = canonical_url(origin)
                if not url or url in seen: continue
                seen.add(url)
                if not same_site(url, site_host(urlsplit(base).hostname)):
                    result.drop(DROP_OTHER_SITE, url); continue
                if robots and not robots.can_fetch(USER_AGENT, url):
                    result.drop(DROP_ROBOTS, url); continue
                if result.pages and delay:
                    self.sleeper(delay)
                try:
                    final, body, _ = client.get(url, allowed_site=site_host(urlsplit(base).hostname))
                    result.pages += 1
                    self._report(result, url)
                    if not same_site(final, site_host(urlsplit(base).hostname)):
                        result.drop(DROP_REDIRECT, url); continue
                    product = extract_product(final, body, source.name)
                    if product and matches_criteria(product, criteria): result.products.append(product)
                    # Listagem com cartões de produto sem página própria (ex.: "MS-36-12 / Tensão: 12 V / Corrente: 3 A").
                    cards = [] if product else self._cards(final, body, source.name)
                    for card in cards:
                        if matches_criteria(card, criteria) and len(result.products) < limit: result.products.append(card)
                    if cards: card_pages += 1
                    links = []
                    if follow and not product and (full or origin not in harvested):
                        host = site_host(urlsplit(base).hostname)
                        links = [u for u in page_links(final, body) if same_site(u, host) and u not in seen
                                 and u not in queued and not (full and is_localized(u)) and (not full or crawlable(u, base))]
                        links.sort(key=lambda u: not any(h in urlsplit(u).path.lower() for h in PRODUCT_PATH_HINTS))
                        for link in links[:max(0, budget - len(queue))]:
                            queue.append(link); queued.add(link); harvested.add(link)
                    if cards: continue
                    if not (product and matches_criteria(product, criteria)):
                        # Listagem = a página aponta para páginas "abaixo" dela (/hmi/ext2 -> /hmi/ext2/CM-eXT2-07-C-DF).
                        own = urlsplit(final).path.rstrip("/") + "/"
                        listing = not product and own != "/" and any(urlsplit(u).path.startswith(own) and crawlable(u, base)
                                                                     for u in page_links(final, body))
                        result.drop(DROP_CRITERIA if product else DROP_LISTING if listing else DROP_NOT_PRODUCT, url)
                except RateLimited:
                    raise
                except (DiscoveryError, Blocked) as exc:
                    result.errors.append({"url": url, "error": str(exc)[:240]})
            if card_pages:
                result.notes.append(f"{card_pages} página(s) de listagem com cartões de produto (sem página própria por "
                                    "produto): cada cartão virou um produto.")
            self._report(result, "", force=True)
            if not candidates:
                result.limitations.append("Nenhuma URL de produto foi encontrada no sitemap, nas sementes ou na página inicial.")
            return result
        except RateLimited as exc:
            result.pause_seconds = max(exc.retry_after or 0, DEFAULT_PAUSE_SECONDS)
            result.errors.append({"url": source.base_url, "error": str(exc)})
            result.limitations.append(f"{source.name}: o site pediu pausa ({exc}); coleta interrompida e fonte em espera "
                                      f"por {result.pause_seconds // 60} min.")
            return result
        finally:
            client.close()


    @staticmethod
    def _cards(url, body, company):
        from app.services.radar_cards import listing_cards
        match = re.search(r"<title[^>]*>(.*?)</title>", body[:300_000], re.I | re.S)
        try:
            return listing_cards(url, body, company, html.unescape(match[1]) if match else "")
        except Exception:      # HTML hostil: a página segue sem cartões
            return []

    def _api_products(self, client, source, base, robots, delay, limit, cancelled, result):
        """APIs públicas do próprio site (WooCommerce, Shopify, API de SPA). Lista vazia = segue o rastreamento de HTML."""
        from app.services import radar_api
        host = urlsplit(base).hostname
        domain = radar_api.registrable(host)
        robots_by_host = {site_host(host): robots}
        calls = [0]

        def allowed(url):
            target = site_host(urlsplit(url).hostname)
            if target not in robots_by_host:
                parsed, limitation = self._robots(client, url)
                robots_by_host[target] = False if limitation == "unreachable" else parsed
            rules = robots_by_host[target]
            return rules is not False and (rules is None or rules.can_fetch(USER_AGENT, url))

        def pace():
            if calls[0] and delay: self.sleeper(delay)
            calls[0] += 1

        def fetch(method, url, params=None, body=None):
            if not radar_api.same_domain(url, base) or not allowed(url): return None
            pace()
            try:
                return client.fetch_json(method, url, params=params, body=body, allowed_site=domain)
            except (DiscoveryError, Blocked):
                return None

        def get_text(url):
            if not radar_api.same_domain(url, base) or not allowed(url): return ""
            pace()
            try:
                return client.get(url, allowed_site=domain, max_bytes=3_000_000)[1]
            except (DiscoveryError, Blocked):
                return ""

        home = get_text(base)
        lowered = home.lower()
        found = []
        if "wp-json" in lowered or "woocommerce" in lowered:
            found = radar_api.woocommerce_products(fetch, base, source.name, limit, cancelled, result.notes)
        if not found and "shopify" in lowered:
            found = radar_api.shopify_products(fetch, base, source.name, limit, cancelled, result.notes)
        visible = len(re.sub(r"\s+", " ", re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", home, flags=re.S | re.I)))
        strong = any(m.lower() in lowered for m in SPA_MARKERS[:6])
        if not found and (strong or (any(m.lower() in lowered for m in SPA_MARKERS) and visible < 2000)):
            found = radar_api.spa_products(fetch, get_text, base, home, source.name, limit, cancelled, result.notes,
                                           clean(source.name, 120))
        if found: result.pages += calls[0]     # sem API reconhecida, as sondagens não contam como páginas lidas
        return found

    def _catalog(self, client, source, criteria, limit, cancelled, robots, delay, adapter, result, deadline=None):
        """Fonte "catálogo de fabricante": varre categorias, séries, paginação e páginas de modelo do próprio site."""
        from app.services.radar_catalogs import ADAPTERS, crawl_catalog
        if adapter not in ADAPTERS:
            result.limitations.append(f"{source.name}: adaptador de catálogo '{adapter}' não existe nesta versão.")
            return result
        run = crawl_catalog(adapter, client, host=urlsplit(source.base_url).hostname, robots=robots, user_agent=USER_AGENT,
                            delay=delay, limit=limit, max_pages=self.settings.radar_catalog_max_pages,
                            retries=self.settings.radar_catalog_retries, sleeper=self.sleeper, cancelled=cancelled,
                            max_bytes=self.settings.radar_page_max_bytes, deadline=deadline, clock=self.clock)
        full = bool((criteria or {}).get("full_catalog"))
        kept = [p for p in run.products if full or matches_criteria(p, criteria or {})]
        result.products = kept
        result.pages = run.pages
        result.discarded = len(run.duplicates) + (len(run.products) - len(kept))
        result.errors = run.errors
        result.limitations.extend(f"{source.name}: {x}" for x in run.limitations)
        result.catalog = {**run.summary(), "filtrados_pelos_criterios": len(run.products) - len(kept),
                          "duplicidades": run.duplicates[:50]}
        return result


class BraveProvider:
    """Optional adapter boundary. No request is made until a key and an implementation are enabled."""
    code = "brave"
    def __init__(self, settings): self.settings = settings
    @property
    def available(self): return bool(self.settings.radar_brave_api_key.get_secret_value())
    def discover(self, *_args, **_kwargs):
        raise DiscoveryError("Adaptador Brave preparado, mas a pesquisa geral ainda não foi habilitada nesta versão.")
