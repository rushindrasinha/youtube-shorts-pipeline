"""Multi-provider research: anti-hallucination gate.

Supports:
- duckduckgo (default, free, no API key required)
- firecrawl (opt-in via FIRECRAWL_API_KEY, /v2/search and /v2/scrape)

Provider selection: explicit provider arg > RESEARCH_PROVIDER env var >
config.json > auto-detect (firecrawl if FIRECRAWL_API_KEY is set, else duckduckgo).
"""

import os
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

from .config import extract_keywords, get_firecrawl_key, load_config
from .log import log
from .retry import with_retry

FIRECRAWL_DEFAULT_BASE_URL = "https://api.firecrawl.dev"
FIRECRAWL_ORIGIN = "youtube-shorts-pipeline"
MAX_SNIPPET_CHARS = 300
MAX_SCRAPE_CHARS = 600
MAX_RESEARCH_ITEMS = 8

_BOUNDARY_RE = re.compile(
    r"---\s*(?:BEGIN|END)\s+RESEARCH\s+DATA[^-\n]*---",
    re.IGNORECASE,
)


def _normalize_provider(raw: str) -> str:
    name = raw.strip().lower()
    if name in ("ddg", "duckduckgo"):
        return "duckduckgo"
    if name == "firecrawl":
        return "firecrawl"
    raise ValueError(f"Unknown research provider: {raw}")


def get_research_provider(name: str | None = None) -> str:
    """Resolve which research provider to use.

    Priority: explicit name > RESEARCH_PROVIDER env > config.json > auto-detect.
    """
    if name and name.strip().lower() != "auto":
        return _normalize_provider(name)

    from_env = os.environ.get("RESEARCH_PROVIDER", "").strip()
    if from_env and from_env.lower() != "auto":
        return _normalize_provider(from_env)

    cfg = load_config()
    from_cfg = str(cfg.get("RESEARCH_PROVIDER", "") or "").strip()
    if from_cfg and from_cfg.lower() != "auto":
        return _normalize_provider(from_cfg)

    if get_firecrawl_key():
        return "firecrawl"

    return "duckduckgo"


def _sanitize_snippet(text: str, max_chars: int = MAX_SNIPPET_CHARS) -> str:
    """Collapse whitespace, strip prompt boundary markers, and truncate."""
    cleaned = _BOUNDARY_RE.sub("", text or "")
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_chars].strip()


def _validate_http_url(url: str) -> str:
    """Ensure a URL uses http or https and has a network host."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid URL (must use http or https): {url}")
    return cleaned


def _get_firecrawl_base_url(base_url: str | None = None) -> str:
    raw = base_url or os.environ.get("FIRECRAWL_BASE_URL") or FIRECRAWL_DEFAULT_BASE_URL
    return _validate_http_url(raw).rstrip("/")


@with_retry(max_retries=2, base_delay=2.0)
def _fetch_ddg(keywords: str) -> str:
    """Fetch search snippets from DuckDuckGo HTML endpoint."""
    url = "https://html.duckduckgo.com/html/"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; research-bot/1.0)"}
    r = requests.post(url, data={"q": keywords}, headers=headers, timeout=10)
    r.raise_for_status()
    return r.text


def _research_ddg(news: str) -> str:
    """Run DuckDuckGo HTML search and return sanitized snippets."""
    keywords = extract_keywords(news)
    html = _fetch_ddg(keywords)

    snippets = []

    class Parser(HTMLParser):
        def __init__(self):
            super().__init__()
            self._in = False
            self._text = []

        def handle_starttag(self, tag, attrs):
            d = dict(attrs)
            if tag == "a" and "result__snippet" in d.get("class", ""):
                self._in = True
                self._text = []

        def handle_endtag(self, tag):
            if self._in and tag == "a":
                snippets.append("".join(self._text).strip())
                self._in = False

        def handle_data(self, data):
            if self._in:
                self._text.append(data)

    p = Parser()
    p.feed(html)
    # Sanitize snippets: truncate each to limit prompt injection surface
    sanitized = [_sanitize_snippet(s, MAX_SNIPPET_CHARS) for s in snippets]
    sanitized = [s for s in sanitized if s]
    research = "\n".join(sanitized[:MAX_RESEARCH_ITEMS]) if sanitized else ""
    if research:
        log(f"Found {len(sanitized)} snippets.")
    return research


@with_retry(max_retries=2, base_delay=2.0)
def _fetch_firecrawl_search(
    query: str,
    api_key: str,
    limit: int = 5,
    scrape_content: bool = True,
    base_url: str | None = None,
) -> dict:
    """Call Firecrawl /v2/search endpoint and return parsed JSON response."""
    endpoint = f"{_get_firecrawl_base_url(base_url)}/v2/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict = {
        "query": query[:500],
        "limit": limit,
        "sources": ["web", "news"],
        "origin": FIRECRAWL_ORIGIN,
    }
    if scrape_content:
        payload["scrapeOptions"] = {
            "formats": ["markdown"],
            "onlyMainContent": True,
        }

    r = requests.post(endpoint, json=payload, headers=headers, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Firecrawl search API {r.status_code}: {r.text[:300]}")

    body = r.json()
    if not isinstance(body, dict) or body.get("success") is False:
        err = body.get("error", "unknown error") if isinstance(body, dict) else "invalid response"
        raise RuntimeError(f"Firecrawl search failed: {err}")
    return body


@with_retry(max_retries=2, base_delay=2.0)
def _fetch_firecrawl_scrape(
    url: str,
    api_key: str,
    base_url: str | None = None,
) -> dict:
    """Call Firecrawl /v2/scrape endpoint for one URL and return parsed JSON."""
    endpoint = f"{_get_firecrawl_base_url(base_url)}/v2/scrape"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "url": url,
        "formats": ["markdown"],
        "onlyMainContent": True,
        "origin": FIRECRAWL_ORIGIN,
    }

    r = requests.post(endpoint, json=payload, headers=headers, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Firecrawl scrape API {r.status_code}: {r.text[:300]}")

    body = r.json()
    if not isinstance(body, dict) or body.get("success") is False:
        err = body.get("error", "unknown error") if isinstance(body, dict) else "invalid response"
        raise RuntimeError(f"Firecrawl scrape failed: {err}")
    return body


def scrape_source_url(
    url: str,
    api_key: str | None = None,
    base_url: str | None = None,
    max_chars: int = MAX_SCRAPE_CHARS,
) -> str:
    """Scrape a single source URL into sanitized Markdown via Firecrawl /v2/scrape."""
    valid_url = _validate_http_url(url)
    key = api_key if api_key is not None else get_firecrawl_key()
    if not key:
        raise RuntimeError("FIRECRAWL_API_KEY not set")

    body = _fetch_firecrawl_scrape(valid_url, key, base_url=base_url)
    data = body.get("data")
    if not isinstance(data, dict):
        return ""

    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    title = str(metadata.get("title") or "").strip()
    markdown = str(data.get("markdown") or metadata.get("description") or "").strip()
    if not markdown and not title:
        return ""

    combined = f"{title}: {markdown}" if (title and markdown) else (markdown or title)
    return _sanitize_snippet(combined, max_chars=max_chars)


def _extract_firecrawl_snippets(
    body: dict,
    max_items: int = MAX_RESEARCH_ITEMS,
    max_chars: int = MAX_SNIPPET_CHARS,
) -> list[str]:
    """Extract deduplicated, sanitized research snippets from a Firecrawl search response."""
    data = body.get("data")
    raw_items: list[dict] = []
    if isinstance(data, dict):
        for bucket in ("news", "web"):
            entries = data.get(bucket)
            if isinstance(entries, list):
                raw_items.extend(item for item in entries if isinstance(item, dict))
    elif isinstance(data, list):
        raw_items.extend(item for item in data if isinstance(item, dict))

    snippets: list[str] = []
    seen_urls: set[str] = set()

    for item in raw_items:
        url = str(item.get("url") or "").strip()
        if url:
            norm_url = url.rstrip("/").lower()
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        title = str(item.get("title") or metadata.get("title") or "").strip()
        content = str(
            item.get("markdown")
            or item.get("description")
            or item.get("snippet")
            or metadata.get("description")
            or ""
        ).strip()

        if not title and not content:
            continue

        combined = f"{title}: {content}" if (title and content) else (content or title)
        snippet = _sanitize_snippet(combined, max_chars=max_chars)
        if snippet:
            snippets.append(snippet)
            if len(snippets) >= max_items:
                break

    return snippets


def _research_firecrawl(
    news: str,
    source_urls: list[str] | None = None,
    limit: int = 5,
) -> str:
    """Run Firecrawl search and optional source URL scraping."""
    api_key = get_firecrawl_key()
    if not api_key:
        raise RuntimeError("FIRECRAWL_API_KEY not set")

    snippets: list[str] = []

    if source_urls:
        for src_url in source_urls[:5]:
            try:
                scraped = scrape_source_url(
                    src_url,
                    api_key=api_key,
                    max_chars=MAX_SCRAPE_CHARS,
                )
                if scraped:
                    snippets.append(scraped)
            except Exception as e:
                log(f"Firecrawl source scrape failed for {src_url}: {e}")

    query = (news or "").strip()
    if query:
        body = _fetch_firecrawl_search(
            query,
            api_key=api_key,
            limit=limit,
            scrape_content=True,
        )
        remaining = max(0, MAX_RESEARCH_ITEMS - len(snippets))
        if remaining:
            snippets.extend(_extract_firecrawl_snippets(body, max_items=remaining))

    if snippets:
        log(f"Found {len(snippets)} snippets via Firecrawl.")
        return "\n".join(snippets[:MAX_RESEARCH_ITEMS])
    return ""


def research_topic(
    news: str,
    provider: str | None = None,
    source_urls: list[str] | None = None,
) -> str:
    """Research a topic via the configured provider for the anti-hallucination gate."""
    selected = get_research_provider(provider)

    if selected == "firecrawl":
        log("Researching topic via Firecrawl...")
        try:
            research = _research_firecrawl(news, source_urls=source_urls)
            if research:
                return research
            log("Firecrawl returned no snippets; falling back to DuckDuckGo.")
        except Exception as e:
            log(f"Firecrawl research failed: {e}; falling back to DuckDuckGo.")

    log("Researching topic via DuckDuckGo...")
    try:
        research = _research_ddg(news)
        if research:
            return research
    except Exception as e:
        log(f"Research failed: {e}; proceeding without.")

    return f"Topic: {news}\n(No live research available; script must stay general.)"
