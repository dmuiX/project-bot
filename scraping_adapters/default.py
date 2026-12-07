"""
Default Scraping Adapter for Project Bot

Used automatically for any provider without a dedicated portal adapter
(freelancermap, solcom, gulp, freelance). Supports:
- Discovering job links from HTML job listing pages (or RSS/Atom feeds automatically)
- Parsing job detail pages via Schema.org JobPosting JSON-LD with clean
  <main>/<article> HTML fallback
"""

from datetime import datetime, timedelta
import json
import logging
import re
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from parse_html import HEADERS
from scraping_adapters.base import BaseAdapter

logger = logging.getLogger(__name__)

_SKIP_TAGS = {"script", "style", "noscript", "svg"}
_FALLBACK_SKIP_TAGS = _SKIP_TAGS | {"nav", "footer", "header"}

_DEFAULT_DETAIL_LINE_PATTERNS: Dict[str, re.Pattern[str]] = {
    "ort": re.compile(
        r"^(?:Projektstandort|Standort|Einsatzort|Ort|Location)\s*:\s*(.+)$",
        re.IGNORECASE,
    ),
    "laufzeit": re.compile(
        r"^(?:Zeitraum|Laufzeit|Duration)\s*:\s*(.+)$",
        re.IGNORECASE,
    ),
    "einsatzart": re.compile(
        r"^(?:Arbeitsmix|Einsatzart|Remote|Work\s*Model)\s*:\s*(.+)$",
        re.IGNORECASE,
    ),
    "vertragsart": re.compile(
        r"^(?:Vertragsart|Anstellungsart|Employment\s*Type)\s*:\s*(.+)$",
        re.IGNORECASE,
    ),
}


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _canonicalize_url(url: str) -> str:
    """Normalize scheme/host and drop query/fragment for stable deduplication."""
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}/"


def _looks_like_feed(content_type: str, body: str) -> bool:
    ct = (content_type or "").lower()
    if any(token in ct for token in ("application/rss", "application/atom", "application/xml", "text/xml")):
        return True
    head = (body or "").lstrip()[:200].lower()
    return head.startswith("<?xml") or head.startswith("<rss") or head.startswith("<feed")


def _html_fragment_to_markdown(
    html_fragment: str, *, skip_chrome: bool = False
) -> str:
    """Convert an HTML job description fragment into clean Markdown."""
    if not html_fragment or not html_fragment.strip():
        return ""

    skip_tags = _FALLBACK_SKIP_TAGS if skip_chrome else _SKIP_TAGS
    soup = BeautifulSoup(html_fragment, "lxml")
    root = soup.body or soup
    blocks: List[str] = []

    def _inline_text(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        if node.name.lower() in skip_tags:
            return ""
        if node.name == "br":
            return "\n"
        inner = "".join(_inline_text(child) for child in node.children)
        if node.name in ("strong", "b"):
            stripped = inner.strip()
            return f"**{stripped}**" if stripped else ""
        if node.name in ("em", "i"):
            stripped = inner.strip()
            return f"*{stripped}*" if stripped else ""
        return inner

    def _walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, NavigableString):
                text = _normalize_ws(str(child))
                if text:
                    blocks.append(text)
                continue
            if not isinstance(child, Tag):
                continue

            name = child.name.lower()
            if name in skip_tags:
                continue
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                heading = _normalize_ws(child.get_text(" ", strip=True))
                if heading:
                    blocks.append(f"### {heading}")
            elif name == "p":
                raw = _inline_text(child)
                lines = [_normalize_ws(line) for line in raw.splitlines()]
                cleaned = "\n".join(line for line in lines if line)
                if cleaned:
                    blocks.append(cleaned)
            elif name in ("ul", "ol"):
                items = []
                for li in child.find_all("li", recursive=False):
                    item_text = _normalize_ws(_inline_text(li))
                    if item_text:
                        items.append(f"- {item_text}")
                if items:
                    blocks.append("\n".join(items))
            elif name in ("div", "section", "article", "main"):
                _walk(child)
            else:
                text = _normalize_ws(_inline_text(child))
                if text:
                    blocks.append(text)

    _walk(root)
    return "\n\n".join(blocks).strip()


def _extract_job_posting_jsonld(soup: BeautifulSoup) -> Optional[Dict[str, Any]]:
    """Find and parse the Schema.org JobPosting JSON-LD object if present."""
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        candidates: List[Dict[str, Any]] = []
        if isinstance(payload, dict):
            if isinstance(payload.get("@graph"), list):
                candidates.extend(
                    item for item in payload["@graph"] if isinstance(item, dict)
                )
            candidates.append(payload)
        elif isinstance(payload, list):
            candidates.extend(item for item in payload if isinstance(item, dict))

        for item in candidates:
            item_type = item.get("@type")
            if item_type == "JobPosting" or (
                isinstance(item_type, list) and "JobPosting" in item_type
            ):
                return item
    return None


def _host_variants(host: str) -> Set[str]:
    h = host.lower().strip()
    if not h:
        return set()
    if h.startswith("www."):
        return {h, h[4:]}
    return {h, f"www.{h}"}


class DefaultAdapter(BaseAdapter):
    """
    Default scraping adapter for providers without a portal-specific adapter.

    Auto-detects RSS/Atom feeds vs HTML job listings in fetch_entries(), and
    parses job detail pages via Schema.org JobPosting JSON-LD or HTML fallback.
    """

    supports_listing_fetch: bool = True

    def _allowed_hosts(self, reference_url: Optional[str] = None) -> Set[str]:
        hosts: Set[str] = set()
        for h in self.config.get("allowed_hosts") or []:
            if isinstance(h, str) and h.strip():
                hosts.update(_host_variants(h))

        if not hosts:
            for feed_url in self.config.get("feed_urls") or []:
                if isinstance(feed_url, str):
                    netloc = urlparse(feed_url).netloc
                    if netloc:
                        hosts.update(_host_variants(netloc))

        if not hosts and reference_url:
            netloc = urlparse(reference_url).netloc
            if netloc:
                hosts.update(_host_variants(netloc))

        return hosts

    def _is_allowed_url(
        self, url: str, allowed_hosts: Optional[Set[str]] = None
    ) -> bool:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = parsed.netloc.lower()
        if not host:
            return False
        hosts = allowed_hosts if allowed_hosts is not None else self._allowed_hosts()
        return not hosts or host in hosts

    def _compile_patterns(self, key: str) -> List[re.Pattern[str]]:
        raw = self.config.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        return [re.compile(p) for p in raw if isinstance(p, str) and p.strip()]

    def _matches_detail_url(
        self,
        url: str,
        base_url: str,
        allowed_hosts: Set[str],
        include_patterns: List[re.Pattern[str]],
        exclude_patterns: List[re.Pattern[str]],
    ) -> bool:
        if not self._is_allowed_url(url, allowed_hosts):
            return False

        for pattern in exclude_patterns:
            if pattern.search(url):
                return False

        if include_patterns:
            return any(pattern.search(url) for pattern in include_patterns)

        # Default heuristic: same-host single-segment subpath under listing path prefix,
        # excluding the listing page itself and RSS /feed endpoints.
        base_path = urlparse(base_url).path.rstrip("/")
        candidate_path = urlparse(url).path.rstrip("/")
        if not candidate_path or candidate_path == base_path:
            return False
        if base_path and not candidate_path.startswith(base_path + "/"):
            return False
        relative = candidate_path[len(base_path) + 1 :] if base_path else candidate_path.lstrip("/")
        if not relative or "/" in relative or relative.lower() == "feed":
            return False
        return True

    def _detail_patterns(self) -> Dict[str, re.Pattern[str]]:
        patterns = dict(_DEFAULT_DETAIL_LINE_PATTERNS)
        custom = self.config.get("detail_patterns") or {}
        if isinstance(custom, dict):
            for field_name, raw_regex in custom.items():
                if isinstance(field_name, str) and isinstance(raw_regex, str) and raw_regex.strip():
                    patterns[field_name] = re.compile(raw_regex, re.IGNORECASE)
        return patterns

    def _default_company(self, url: str) -> str:
        configured = self.config.get("company") or self.config.get("name")
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else (host or self.provider_id.title())

    def fetch_entries(
        self,
        listing_url: str,
        limit: int = 100,
        max_age_days: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        Fetch entries from either an RSS/Atom feed or an HTML job listing page.

        Args:
            listing_url: Feed or HTML job listing URL
            limit: Maximum number of entries to return (0 = unlimited)
            max_age_days: Age cutoff for RSS/Atom feeds (0 = no filter)

        Returns:
            List of entry dicts compatible with EmailAgent.fetch_rss_feed().
        """
        allowed_hosts = self._allowed_hosts(reference_url=listing_url)
        if not self._is_allowed_url(listing_url, allowed_hosts):
            raise ValueError(
                f"Unsupported source URL for {self.provider_id!r}: {listing_url!r}"
            )

        logger.info(
            "Fetching provider source",
            extra={
                "provider_id": self.provider_id,
                "listing_url": listing_url,
                "limit": limit,
            },
        )
        response = requests.get(listing_url, headers=HEADERS, timeout=20)
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "") if getattr(response, "headers", None) else ""
        if _looks_like_feed(content_type, response.text):
            entries = self._parse_feed_xml(
                response.text, limit=limit, max_age_days=max_age_days
            )
        else:
            entries = self.parse_listing_html(
                response.text, base_url=listing_url, limit=limit
            )

        logger.info(
            "Fetched provider source",
            extra={
                "provider_id": self.provider_id,
                "listing_url": listing_url,
                "entries_found": len(entries),
            },
        )
        return entries

    def _parse_feed_xml(
        self,
        xml_text: str,
        limit: int = 100,
        max_age_days: int = 0,
    ) -> List[Dict[str, Any]]:
        feed = feedparser.parse(xml_text)
        cutoff = datetime.now() - timedelta(days=max_age_days) if max_age_days else None
        raw_entries = feed.entries[:limit] if (limit and limit > 0) else feed.entries

        entries: List[Dict[str, Any]] = []
        for entry in raw_entries:
            entry_date = None
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                entry_date = datetime(*entry.published_parsed[:6])
            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                entry_date = datetime(*entry.updated_parsed[:6])
            if cutoff and entry_date and entry_date < cutoff:
                continue

            entries.append(
                {
                    "title": entry.get("title", "No Title"),
                    "link": entry.get("link", ""),
                    "published": entry.get("published_parsed"),
                    "summary": entry.get("summary", ""),
                    "company": (entry.get("company") or "").strip(),
                    "id": entry.get("id", entry.get("link", "")),
                }
            )
        return entries

    def parse_listing_html(
        self,
        html: str,
        base_url: str,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Parse an HTML job listing page into normalized feed entries."""
        soup = BeautifulSoup(html, "lxml")
        link_selector = self.config.get("link_selector")
        if isinstance(link_selector, str) and link_selector.strip():
            selected = soup.select(link_selector.strip())
            anchors: List[Tag] = []
            for el in selected:
                if el.name == "a" and el.has_attr("href"):
                    anchors.append(el)
                else:
                    anchors.extend(el.find_all("a", href=True))
        else:
            anchors = list(soup.find_all("a", href=True))

        allowed_hosts = self._allowed_hosts(reference_url=base_url)
        include_patterns = self._compile_patterns("link_pattern")
        exclude_patterns = self._compile_patterns("url_exclude_patterns")

        include_terms = [
            t.strip().lower()
            for t in (self.config.get("include_card_text") or [])
            if isinstance(t, str) and t.strip()
        ]
        exclude_terms = [
            t.strip().lower()
            for t in (self.config.get("exclude_card_text") or [])
            if isinstance(t, str) and t.strip()
        ]

        default_company = self._default_company(base_url)
        entries: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()

        for anchor in anchors:
            href = urljoin(base_url, str(anchor.get("href", "")).strip())
            if not self._matches_detail_url(
                href, base_url, allowed_hosts, include_patterns, exclude_patterns
            ):
                continue

            canonical = _canonicalize_url(href)
            if canonical in seen_urls:
                continue

            card_text = _normalize_ws(anchor.get_text(" ", strip=True))
            if not card_text:
                continue
            card_lower = card_text.lower()
            if include_terms and not any(term in card_lower for term in include_terms):
                continue
            if exclude_terms and any(term in card_lower for term in exclude_terms):
                continue

            title, summary = self._extract_card_title_and_summary(anchor, card_text)
            if not title:
                continue

            seen_urls.add(canonical)
            entries.append(
                {
                    "title": title,
                    "link": canonical,
                    "published": None,
                    "summary": summary,
                    "company": default_company,
                    "id": canonical,
                }
            )

            if limit and limit > 0 and len(entries) >= limit:
                break

        return entries

    @staticmethod
    def _extract_card_title_and_summary(anchor: Tag, fallback_text: str) -> tuple[str, str]:
        """Extract title and optional badge/summary text from a listing anchor."""
        heading = anchor.find(["h1", "h2", "h3", "h4"])
        if heading is not None:
            title = _normalize_ws(heading.get_text(" ", strip=True))
            other_texts = [
                _normalize_ws(s)
                for s in anchor.stripped_strings
                if _normalize_ws(s) and _normalize_ws(s) != title
            ]
            return title, " | ".join(other_texts[:3])

        paragraphs = [
            _normalize_ws(p.get_text(" ", strip=True))
            for p in anchor.find_all("p")
            if _normalize_ws(p.get_text(" ", strip=True))
        ]
        if len(paragraphs) >= 2:
            title = max(paragraphs, key=len)
            others = [p for p in paragraphs if p != title]
            return title, " | ".join(others[:3])
        if len(paragraphs) == 1:
            return paragraphs[0], ""
        return fallback_text, ""

    def parse(self, url: str) -> Dict[str, Any]:
        """Fetch and parse an individual job detail page."""
        allowed_hosts = self._allowed_hosts(reference_url=url)
        if not self._is_allowed_url(url, allowed_hosts):
            raise ValueError(
                f"Unsupported job URL for {self.provider_id!r}: {url!r}"
            )

        response = requests.get(url, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return self.parse_job_html(url, response.text)

    def parse_job_html(self, url: str, html: str) -> Dict[str, Any]:
        """Parse a job detail HTML document into the unified project schema."""
        soup = BeautifulSoup(html, "lxml")
        job_ld = _extract_job_posting_jsonld(soup) or {}
        allowed_hosts = self._allowed_hosts(reference_url=url)

        h1 = soup.find("h1")
        h1_title = _normalize_ws(h1.get_text(" ", strip=True)) if h1 else ""
        title = _normalize_ws(str(job_ld.get("title") or "")) or h1_title

        ld_url = _normalize_ws(str(job_ld.get("url") or ""))
        canonical_url = (
            _canonicalize_url(ld_url)
            if ld_url and self._is_allowed_url(ld_url, allowed_hosts)
            else url
        )
        slug = urlparse(canonical_url).path.rstrip("/").rsplit("/", 1)[-1] or None

        if not title and slug:
            title = slug.replace("-", " ").title()

        org = job_ld.get("hiringOrganization")
        company = (
            _normalize_ws(str(org.get("name") or ""))
            if isinstance(org, dict)
            else ""
        ) or self._default_company(canonical_url)

        description = _html_fragment_to_markdown(str(job_ld.get("description") or ""))
        if not description:
            content_root = soup.find("main") or soup.find("article") or soup
            description = _html_fragment_to_markdown(str(content_root), skip_chrome=True)

        details: Dict[str, str] = {}

        # Employment type: prefer JSON-LD employmentType, else short eyebrow text near <h1>
        emp_type = job_ld.get("employmentType")
        if isinstance(emp_type, list):
            vertragsart = ", ".join(_normalize_ws(str(x)) for x in emp_type if x)
        elif emp_type:
            vertragsart = _normalize_ws(str(emp_type))
        else:
            vertragsart = ""

        if not vertragsart and h1 is not None and h1.parent is not None:
            parent_texts = [
                _normalize_ws(s)
                for s in h1.parent.stripped_strings
                if _normalize_ws(s) and _normalize_ws(s) != h1_title and len(_normalize_ws(s)) <= 40
            ]
            if parent_texts:
                vertragsart = parent_texts[0]

        if vertragsart:
            details["vertragsart"] = vertragsart

        # Extract structured lines from description text
        detail_patterns = self._detail_patterns()
        for line in description.splitlines():
            clean_line = re.sub(r"\*+", "", line.lstrip("- ")).strip()
            for field_name, pattern in detail_patterns.items():
                if field_name in details:
                    continue
                match = pattern.match(clean_line)
                if match:
                    value = _normalize_ws(match.group(1))
                    if value:
                        details[field_name] = value

        # Fallback location from Schema.org jobLocation (dict or list)
        if "ort" not in details:
            job_loc = job_ld.get("jobLocation")
            loc_items = job_loc if isinstance(job_loc, list) else [job_loc]
            localities: List[str] = []
            for loc in loc_items:
                if not isinstance(loc, dict):
                    continue
                addr = loc.get("address")
                if isinstance(addr, dict):
                    locality = _normalize_ws(str(addr.get("addressLocality") or ""))
                    if locality and locality not in localities:
                        localities.append(locality)
            if localities:
                details["ort"] = ", ".join(localities)

        if "einsatzart" not in details:
            if str(job_ld.get("jobLocationType") or "").upper() == "TELECOMMUTE":
                details["einsatzart"] = "Remote"

        date_posted = _normalize_ws(str(job_ld.get("datePosted") or ""))
        if date_posted:
            details["eingestellt"] = date_posted

        return {
            "title": title,
            "url": canonical_url,
            "company": company,
            "reference_id": slug,
            "description": description,
            "schlagworte": [],
            "details": details,
        }
