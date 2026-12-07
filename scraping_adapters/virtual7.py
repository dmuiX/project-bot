"""
virtual7 Scraping Adapter

Adapter for discovering and scraping job postings from https://virtual7.de/jobs/.
Parses both the HTML job listing page and individual job detail pages
(preferring Schema.org JobPosting JSON-LD with HTML fallback).
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from parse_html import HEADERS
from scraping_adapters.base import BaseAdapter

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = {"virtual7.de", "www.virtual7.de"}
DEFAULT_COMPANY = "virtual7 GmbH"
_DETAIL_LINE_PATTERNS = {
    "ort": re.compile(r"^Projektstandort\s*:\s*(.+)$", re.IGNORECASE),
    "laufzeit": re.compile(r"^Zeitraum\s*:\s*(.+)$", re.IGNORECASE),
    "einsatzart": re.compile(r"^Arbeitsmix\s*:\s*(.+)$", re.IGNORECASE),
}


_SKIP_TAGS = {"script", "style", "noscript", "svg"}


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _html_fragment_to_markdown(html_fragment: str) -> str:
    """Convert a JobPosting HTML description fragment to clean Markdown."""
    if not html_fragment or not html_fragment.strip():
        return ""

    soup = BeautifulSoup(html_fragment, "lxml")
    root = soup.body or soup
    blocks: List[str] = []

    def _inline_text(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        if node.name.lower() in _SKIP_TAGS:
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
            if name in _SKIP_TAGS:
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


def _is_allowed_virtual7_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and parsed.netloc.lower() in ALLOWED_HOSTS


def _is_job_detail_url(url: str) -> bool:
    if not _is_allowed_virtual7_url(url):
        return False
    path = urlparse(url).path.rstrip("/")
    if not path.startswith("/jobs/"):
        return False
    slug = path[len("/jobs/") :]
    return bool(slug) and "/" not in slug and slug != "feed"


def _canonicalize_job_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}/"


class Virtual7Adapter(BaseAdapter):
    """Scraping adapter for virtual7 GmbH jobs (https://virtual7.de/jobs/)."""

    supports_listing_fetch: bool = True

    def get_provider_name(self) -> str:
        return self.config.get("name", DEFAULT_COMPANY)

    def fetch_entries(
        self,
        listing_url: str,
        limit: int = 100,
        max_age_days: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        Fetch the virtual7 jobs listing page and return feed-compatible entries.

        Args:
            listing_url: URL of the virtual7 jobs page (e.g. https://virtual7.de/jobs/)
            limit: Maximum number of entries to return (0 = unlimited)
            max_age_days: Unused (listing page does not include publish dates)

        Returns:
            List of entry dicts compatible with EmailAgent.fetch_rss_feed().
        """
        del max_age_days  # Listing HTML does not expose publish timestamps.
        if not _is_allowed_virtual7_url(listing_url):
            raise ValueError(f"Unsupported virtual7 listing URL: {listing_url!r}")
        logger.info(
            "Fetching virtual7 jobs listing",
            extra={"listing_url": listing_url, "limit": limit},
        )
        response = requests.get(listing_url, headers=HEADERS, timeout=20)
        response.raise_for_status()
        entries = self.parse_listing_html(
            response.text, base_url=listing_url, limit=limit
        )
        logger.info(
            "Fetched virtual7 jobs listing",
            extra={"listing_url": listing_url, "entries_found": len(entries)},
        )
        return entries

    def parse_listing_html(
        self,
        html: str,
        base_url: str = "https://virtual7.de/jobs/",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Parse the virtual7.de/jobs/ listing HTML into normalized feed entries."""
        soup = BeautifulSoup(html, "lxml")
        container = soup.find("div", class_="results_list_wrapper") or soup

        allowed_types = {
            t.strip().lower()
            for t in (self.config.get("employment_types") or [])
            if isinstance(t, str) and t.strip()
        }

        entries: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()

        for anchor in container.find_all("a", href=True):
            href = urljoin(base_url, anchor["href"].strip())
            if not _is_job_detail_url(href):
                continue

            canonical = _canonicalize_job_url(href)
            if canonical in seen_urls:
                continue

            paragraphs = [
                _normalize_ws(p.get_text(" ", strip=True))
                for p in anchor.find_all("p")
                if _normalize_ws(p.get_text(" ", strip=True))
            ]

            title = ""
            employment_type = ""
            title_tag = anchor.find("p", class_=lambda c: c and "text-cursive" in c)
            if title_tag is not None:
                title = _normalize_ws(title_tag.get_text(" ", strip=True))
                other_ps = [p for p in paragraphs if p != title]
                employment_type = other_ps[0] if other_ps else ""
            elif len(paragraphs) >= 2:
                employment_type = paragraphs[0]
                title = paragraphs[-1]
            elif len(paragraphs) == 1:
                title = paragraphs[0]
            else:
                title = _normalize_ws(anchor.get_text(" ", strip=True))

            if not title:
                continue

            if allowed_types and employment_type.lower() not in allowed_types:
                continue

            seen_urls.add(canonical)
            entries.append(
                {
                    "title": title,
                    "link": canonical,
                    "published": None,
                    "summary": employment_type,
                    "company": DEFAULT_COMPANY,
                    "id": canonical,
                }
            )

            if limit and limit > 0 and len(entries) >= limit:
                break

        return entries

    def parse(self, url: str) -> Dict[str, Any]:
        """Fetch and parse an individual virtual7.de/jobs/<slug>/ page."""
        if not _is_job_detail_url(url):
            raise ValueError(f"Unsupported virtual7 job URL: {url!r}")
        response = requests.get(url, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return self.parse_job_html(url, response.text)

    def parse_job_html(self, url: str, html: str) -> Dict[str, Any]:
        """Parse a virtual7 job detail HTML document into the unified project schema."""
        soup = BeautifulSoup(html, "lxml")
        job_ld = _extract_job_posting_jsonld(soup) or {}

        h1 = soup.find("h1")
        h1_title = _normalize_ws(h1.get_text(" ", strip=True)) if h1 else ""
        title = _normalize_ws(str(job_ld.get("title") or "")) or h1_title

        ld_url = _normalize_ws(str(job_ld.get("url") or ""))
        canonical_url = (
            _canonicalize_job_url(ld_url) if _is_job_detail_url(ld_url) else url
        )
        parsed_url = urlparse(canonical_url)
        slug = parsed_url.path.rstrip("/").rsplit("/", 1)[-1] or None

        if not title and slug:
            title = slug.replace("-", " ").title()

        org = job_ld.get("hiringOrganization")
        company = (
            _normalize_ws(str(org.get("name") or ""))
            if isinstance(org, dict)
            else ""
        ) or DEFAULT_COMPANY

        description = _html_fragment_to_markdown(str(job_ld.get("description") or ""))
        if not description:
            main = soup.find("main") or soup
            description = _html_fragment_to_markdown(str(main))

        details: Dict[str, str] = {}

        # Employment type eyebrow text directly above <h1> (e.g. "Freiberuflich", "Vollzeit")
        vertragsart = ""
        if h1 is not None and h1.parent is not None:
            parent_texts = [
                _normalize_ws(s)
                for s in h1.parent.stripped_strings
                if _normalize_ws(s) and _normalize_ws(s) != h1_title
            ]
            if parent_texts:
                vertragsart = parent_texts[0]
        if not vertragsart and job_ld.get("employmentType"):
            emp_type = job_ld["employmentType"]
            if isinstance(emp_type, list):
                vertragsart = ", ".join(str(x) for x in emp_type if x)
            else:
                vertragsart = str(emp_type)
        if vertragsart:
            details["vertragsart"] = vertragsart

        # Extract structured lines from description (Projektstandort, Zeitraum, Arbeitsmix)
        for line in description.splitlines():
            clean_line = re.sub(r"\*+", "", line.lstrip("- ")).strip()
            for field_name, pattern in _DETAIL_LINE_PATTERNS.items():
                if field_name in details:
                    continue
                match = pattern.match(clean_line)
                if match:
                    value = _normalize_ws(match.group(1))
                    if value:
                        details[field_name] = value

        # Fallback location from JobPosting JSON-LD if not found in description
        if "ort" not in details:
            job_loc = job_ld.get("jobLocation")
            loc_items = job_loc if isinstance(job_loc, list) else [job_loc]
            for loc in loc_items:
                if not isinstance(loc, dict):
                    continue
                addr = loc.get("address")
                if isinstance(addr, dict):
                    locality = _normalize_ws(str(addr.get("addressLocality") or ""))
                    if locality:
                        details["ort"] = locality
                        break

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
