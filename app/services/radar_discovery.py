"""Modular, bounded public-web discovery providers for Product Radar."""
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.services.radar_extract import canonical_url, extract_product, matches_criteria, page_links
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
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml,text/xml,text/plain"})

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

    def _sitemap_urls(self, client, source, robots):
        configured = list((source.config or {}).get("seed_urls") or [])[:250]
        if configured: return [canonical_url(url, source.base_url) for url in configured if canonical_url(url, source.base_url)]
        sitemap = canonical_url((source.config or {}).get("sitemap_url") or "/sitemap.xml", source.base_url)
        try:
            _, body, _ = client.get(sitemap, max_bytes=self.settings.radar_sitemap_max_bytes, allow_missing=True,
                                    allowed_site=site_host(urlsplit(source.base_url).hostname))
            if body:
                root = ET.fromstring(body)
                urls = [canonical_url(node.text or "", source.base_url) for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "loc"]
                urls = [url for url in urls if url and same_site(url, site_host(urlsplit(source.base_url).hostname))]
                if urls: return urls[:5000]
        except RateLimited:
            raise
        except (ET.ParseError, DiscoveryError, Blocked):
            pass
        if robots and not robots.can_fetch(USER_AGENT, source.base_url):
            return []
        try:
            final, body, _ = client.get(source.base_url, allowed_site=site_host(urlsplit(source.base_url).hostname))
            return [url for url in page_links(final, body) if same_site(url, site_host(urlsplit(final).hostname))]
        except RateLimited:
            raise
        except (DiscoveryError, Blocked):
            return []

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
            candidates = self._sitemap_urls(client, source, robots)
            # Concorrente (Web Scraping de Concorrentes): as URLs de catálogo informadas são listagens; os links de produto
            # dessas páginas entram na fila (um nível, mesmo site, mesmo orçamento de páginas, robots.txt em cada URL).
            follow = bool((source.config or {}).get("follow_links"))
            seeded = follow and bool((source.config or {}).get("seed_urls"))
            hints = [u for u in candidates if any(h in urlsplit(u).path.lower() for h in PRODUCT_PATH_HINTS)]
            candidates = candidates if seeded else (hints or candidates)
            seen = set()
            budget = min(250, max(20, limit * 6))
            queue = list(candidates[:budget])
            harvested = set()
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
                    result.discarded += 1; continue
                if robots and not robots.can_fetch(USER_AGENT, url):
                    result.discarded += 1; continue
                if result.pages and delay:
                    self.sleeper(delay)
                try:
                    final, body, _ = client.get(url, allowed_site=site_host(urlsplit(base).hostname))
                    result.pages += 1
                    if not same_site(final, site_host(urlsplit(base).hostname)):
                        result.discarded += 1; continue
                    product = extract_product(final, body, source.name)
                    if product and matches_criteria(product, criteria): result.products.append(product)
                    else: result.discarded += 1
                    if follow and not product and origin not in harvested:
                        host = site_host(urlsplit(base).hostname)
                        links = [u for u in page_links(final, body) if same_site(u, host) and u not in seen and u not in queue]
                        links.sort(key=lambda u: not any(h in urlsplit(u).path.lower() for h in PRODUCT_PATH_HINTS))
                        for link in links[:max(0, budget - len(queue))]:
                            queue.append(link); harvested.add(link)
                except RateLimited:
                    raise
                except (DiscoveryError, Blocked) as exc:
                    result.errors.append({"url": url, "error": str(exc)[:240]})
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
