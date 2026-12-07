"""Tests for DefaultAdapter (HTML job listings, RSS auto-detection, JobPosting JSON-LD)."""

from unittest.mock import MagicMock, patch

import pytest

from email_agent import EmailAgent
from rss_feed_pipeline import SharedFeedRun
from scraping_adapters.default import DefaultAdapter


VIRTUAL7_LISTING_HTML = """<!doctype html>
<html lang="de-DE">
<body>
  <nav>
    <a href="https://virtual7.de/jobs/">Jobs</a>
    <a href="https://virtual7.de/unternehmen/jobs/">Unternehmen Jobs</a>
    <a href="https://virtual7.de/jobs/feed/">Feed</a>
    <a href="https://virtual7jobs.recruitee.com/o/initiativbewerbung">Initiativbewerbung</a>
    <a href="mailto:jobs@virtual7.de">Mail</a>
  </nav>
  <div class="results_list_wrapper">
    <a class="block" href="https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/?utm_source=test#top">
      <div><p class="text-body-s">Projektbasiert</p></div>
      <div><p class="text-cursive">Cloud DevSecOps Engineer (m/w/d)</p></div>
    </a>
    <a class="block" href="https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d">
      <div><p class="text-body-s">Projektbasiert</p></div>
      <div><p class="text-cursive">Cloud DevSecOps Engineer (m/w/d)</p></div>
    </a>
    <a class="block" href="https://virtual7.de/jobs/senior-platform-engineer-m-w-d/">
      <div><p class="text-body-s">Festanstellung</p></div>
      <div><p class="text-cursive">Senior Platform Engineer (m/w/d)</p></div>
    </a>
  </div>
</body>
</html>
"""

ACME_LISTING_HTML = """<!doctype html>
<html lang="de-DE">
<body>
  <header><a href="/karriere/ueber-uns/">Ueber uns</a></header>
  <section class="open-roles">
    <a href="/karriere/devops-platform-engineer/">
      <h3>DevOps &amp; Platform Engineer (m/w/d)</h3>
      <span>Remote</span>
    </a>
    <a href="/karriere/praktikum-marketing/">
      <h3>Praktikum Marketing</h3>
      <span>Muenchen</span>
    </a>
  </section>
</body>
</html>
"""

SAMPLE_JOB_JSONLD_HTML = r"""<!doctype html>
<html lang="de-DE">
<head>
  <script type="application/ld+json">{broken json</script>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "Cloud DevSecOps Engineer (m/w/d)",
    "description": "<p>Wir suchen Unterstuetzung im Bereich <strong>Kubernetes</strong>.</p><h3>DEINE MISSION</h3><ul><li>Betrieb von <em>GitOps</em>-Pipelines</li><li>Terraform &amp; Ansible</li></ul><p><strong>Projektstandort:</strong> Bonn, deutschlandweit</p><p>Zeitraum: 1. Januar bis 31. Dezember 2027</p><p>Arbeitsmix: 90% Remote</p><script>evil()<\/script>",
    "datePosted": "2026-11-26",
    "hiringOrganization": {"@type": "Organization", "name": "virtual7 GmbH"},
    "url": "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/"
  }
  </script>
</head>
<body>
  <main>
    <div>
      <p>Freiberuflich</p>
      <h1>Cloud DevSecOps Engineer (m/w/d)</h1>
    </div>
  </main>
</body>
</html>
"""

SAMPLE_FALLBACK_HTML = """<!doctype html>
<html lang="de-DE">
<body>
  <main>
    <nav><a href="/">Home</a></nav>
    <style>.hidden { display: none; }</style>
    <script>console.log("ignore")</script>
    <div>
      <p>Vollzeit</p>
      <h1>Senior Platform Engineer (m/w/d)</h1>
    </div>
    <section>
      <h2>Aufgaben</h2>
      <p>Aufbau und Betrieb von Cloud-Infrastruktur mit Kubernetes.</p>
    </section>
    <footer>Impressum</footer>
  </main>
</body>
</html>
"""


def test_parse_listing_default_heuristic_extracts_and_deduplicates():
    adapter = DefaultAdapter(
        "virtual7",
        {"name": "virtual7 GmbH", "feed_urls": ["https://virtual7.de/jobs/"]},
    )
    entries = adapter.parse_listing_html(
        VIRTUAL7_LISTING_HTML, base_url="https://virtual7.de/jobs/"
    )

    assert len(entries) == 2
    assert entries[0] == {
        "title": "Cloud DevSecOps Engineer (m/w/d)",
        "link": "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/",
        "published": None,
        "summary": "Projektbasiert",
        "company": "virtual7 GmbH",
        "id": "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/",
    }
    assert entries[1]["title"] == "Senior Platform Engineer (m/w/d)"
    assert entries[1]["summary"] == "Festanstellung"


def test_parse_listing_supports_selector_patterns_card_filters_and_limit():
    # Works for any arbitrary career site via config alone
    adapter = DefaultAdapter(
        "acme",
        {
            "company": "Acme Cloud GmbH",
            "feed_urls": ["https://acme.example/karriere/"],
            "link_selector": "section.open-roles a[href]",
            "exclude_card_text": ["Praktikum"],
        },
    )
    entries = adapter.parse_listing_html(
        ACME_LISTING_HTML, base_url="https://acme.example/karriere/"
    )
    assert len(entries) == 1
    assert entries[0]["title"] == "DevOps & Platform Engineer (m/w/d)"
    assert entries[0]["link"] == "https://acme.example/karriere/devops-platform-engineer/"
    assert entries[0]["company"] == "Acme Cloud GmbH"

    # include_card_text filter (e.g. only Projektbasiert)
    proj_only = DefaultAdapter(
        "virtual7",
        {
            "feed_urls": ["https://virtual7.de/jobs/"],
            "include_card_text": ["projektbasiert"],
        },
    ).parse_listing_html(VIRTUAL7_LISTING_HTML, base_url="https://virtual7.de/jobs/")
    assert [e["title"] for e in proj_only] == ["Cloud DevSecOps Engineer (m/w/d)"]

    limited = DefaultAdapter(
        "virtual7", {"feed_urls": ["https://virtual7.de/jobs/"]}
    ).parse_listing_html(
        VIRTUAL7_LISTING_HTML, base_url="https://virtual7.de/jobs/", limit=1
    )
    assert len(limited) == 1


def test_parse_job_html_extracts_jsonld_markdown_and_details():
    adapter = DefaultAdapter(
        "virtual7", {"feed_urls": ["https://virtual7.de/jobs/"]}
    )
    url = "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/"
    schema = adapter.parse_job_html(url, SAMPLE_JOB_JSONLD_HTML)

    assert schema["title"] == "Cloud DevSecOps Engineer (m/w/d)"
    assert schema["url"] == url
    assert schema["company"] == "virtual7 GmbH"
    assert schema["reference_id"] == "cloud-devsecops-engineer-m-w-d"
    assert schema["details"] == {
        "vertragsart": "Freiberuflich",
        "ort": "Bonn, deutschlandweit",
        "laufzeit": "1. Januar bis 31. Dezember 2027",
        "einsatzart": "90% Remote",
        "eingestellt": "2026-11-26",
    }
    assert "**Kubernetes**" in schema["description"]
    assert "### DEINE MISSION" in schema["description"]
    assert "- Betrieb von *GitOps*-Pipelines" in schema["description"]
    assert "evil()" not in schema["description"]


def test_parse_job_html_fallback_preserves_headings_and_strips_chrome():
    adapter = DefaultAdapter(
        "virtual7",
        {"name": "virtual7 GmbH", "feed_urls": ["https://virtual7.de/jobs/"]},
    )
    url = "https://virtual7.de/jobs/senior-platform-engineer-m-w-d/"
    schema = adapter.parse_job_html(url, SAMPLE_FALLBACK_HTML)

    assert schema["title"] == "Senior Platform Engineer (m/w/d)"
    assert schema["company"] == "virtual7 GmbH"
    assert schema["details"]["vertragsart"] == "Vollzeit"
    assert "### Aufgaben" in schema["description"]
    assert "Cloud-Infrastruktur mit Kubernetes" in schema["description"]
    assert "console.log" not in schema["description"]
    assert ".hidden" not in schema["description"]
    assert "Impressum" not in schema["description"]


def test_parse_job_html_handles_list_joblocation_remote_and_untrusted_url():
    html = """<!doctype html>
<html>
<head>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "SRE (m/w/d)",
    "url": "javascript:alert(1)",
    "employmentType": ["FULL_TIME", "CONTRACTOR"],
    "jobLocationType": "TELECOMMUTE",
    "jobLocation": [
      {"@type": "Place", "address": {"addressLocality": "Karlsruhe"}},
      {"@type": "Place", "address": {"addressLocality": "Berlin"}}
    ],
    "description": "<p>Kubernetes SRE</p>"
  }
  </script>
</head>
<body></body>
</html>
"""
    adapter = DefaultAdapter(
        "acme", {"feed_urls": ["https://acme.example/jobs/"]}
    )
    url = "https://acme.example/jobs/sre/"
    schema = adapter.parse_job_html(url, html)

    assert schema["url"] == url
    assert schema["details"]["vertragsart"] == "FULL_TIME, CONTRACTOR"
    assert schema["details"]["ort"] == "Karlsruhe, Berlin"
    assert schema["details"]["einsatzart"] == "Remote"


def test_rejects_off_domain_urls():
    adapter = DefaultAdapter(
        "virtual7", {"feed_urls": ["https://virtual7.de/jobs/"]}
    )
    with pytest.raises(ValueError):
        adapter.fetch_entries("https://example.com/jobs/")
    with pytest.raises(ValueError):
        adapter.parse("https://example.com/jobs/some-role/")


def test_email_agent_loads_career_page_for_arbitrary_provider_and_dedupes(tmp_path):
    config = {
        "providers": {
            "virtual7": {
                "enabled": True,
                "name": "virtual7 GmbH",
                "channels": {
                    "rss": {
                        "feed_urls": ["https://virtual7.de/jobs/"],
                        "limit": 100,
                        "max_age_days": 0,
                    }
                },
            }
        }
    }
    agent = EmailAgent(config)
    adapter = agent.load_adapter("virtual7", {"provider_id": "virtual7"})
    assert isinstance(adapter, DefaultAdapter)
    assert adapter.get_provider_name() == "virtual7 GmbH"

    def fake_get(url, headers=None, timeout=20):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if url.rstrip("/") == "https://virtual7.de/jobs":
            resp.text = VIRTUAL7_LISTING_HTML
        elif "cloud-devsecops" in url:
            resp.text = SAMPLE_JOB_JSONLD_HTML
        else:
            resp.text = SAMPLE_FALLBACK_HTML
        return resp

    output_dir = str(tmp_path / "projects")
    with patch("scraping_adapters.default.requests.get", side_effect=fake_get):
        first = agent.run_rss_ingestion("virtual7", output_dir=output_dir)
        second = agent.run_rss_ingestion("virtual7", output_dir=output_dir)

    assert first["errors"] == 0
    assert first["entries_found"] == 2
    assert first["projects_saved"] == 2
    assert first["urls_skipped_dedupe"] == 0

    assert second["errors"] == 0
    assert second["entries_found"] == 2
    assert second["projects_saved"] == 0
    assert second["urls_skipped_dedupe"] == 2


def test_shared_feed_run_delegates_to_career_page_adapter(tmp_path):
    agent = EmailAgent({"providers": {}})
    group_cfg = MagicMock()
    group_cfg.filters = {"include_terms": ["Kubernetes"], "include_min_matches": 1}
    group_cfg.get_rss_providers.return_value = ["virtual7"]

    run = SharedFeedRun(
        agent=agent,
        config={"rss_prefilter": {"title_exclude_terms": []}},
        groups={"infra": group_cfg},
        output_dir=str(tmp_path / "projects"),
        page_delay=0.0,
        max_page_requests=10,
    )

    mock_adapter = MagicMock()
    mock_adapter.supports_listing_fetch = True
    mock_adapter.fetch_entries.return_value = [
        {
            "title": "Cloud DevSecOps Engineer (m/w/d)",
            "link": "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/",
            "summary": "Projektbasiert",
        }
    ]
    mock_adapter.parse.return_value = DefaultAdapter(
        "virtual7", {"feed_urls": ["https://virtual7.de/jobs/"]}
    ).parse_job_html(
        "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/",
        SAMPLE_JOB_JSONLD_HTML,
    )
    mock_adapter.get_provider_name.return_value = "virtual7 GmbH"
    run._adapters["virtual7"] = mock_adapter

    run.process_feed(
        provider_id="virtual7",
        feed_url="https://virtual7.de/jobs/",
        group_ids=["infra"],
        limit=50,
        max_age_days=0,
    )

    mock_adapter.fetch_entries.assert_called_once_with(
        "https://virtual7.de/jobs/", limit=50, max_age_days=0
    )
    assert run.group_counts["infra"]["entries_found"] == 1
    assert run.group_counts["infra"]["projects_saved"] == 1


def test_default_adapter_auto_detects_rss_xml_feed():
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Jobs</title>
  <item>
    <title>Platform Engineer (m/w/d)</title>
    <link>https://acme.example/jobs/platform-engineer/</link>
    <description>Kubernetes &amp; GitOps</description>
  </item>
</channel></rss>"""
    adapter = DefaultAdapter("acme", {"feed_urls": ["https://acme.example/jobs/feed/"]})
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.headers = {"Content-Type": "application/rss+xml; charset=utf-8"}
    resp.text = rss_xml

    with patch("scraping_adapters.default.requests.get", return_value=resp):
        entries = adapter.fetch_entries("https://acme.example/jobs/feed/", limit=10)

    assert len(entries) == 1
    assert entries[0]["title"] == "Platform Engineer (m/w/d)"
    assert entries[0]["link"] == "https://acme.example/jobs/platform-engineer/"
