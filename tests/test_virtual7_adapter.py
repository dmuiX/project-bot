"""Tests for Virtual7Adapter and listing-based provider ingestion."""

from unittest.mock import MagicMock, patch

import pytest

from email_agent import EmailAgent
from rss_feed_pipeline import SharedFeedRun
from scraping_adapters.virtual7 import Virtual7Adapter


SAMPLE_LISTING_HTML = """<!doctype html>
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
    <a class="block" href="https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/">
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

SAMPLE_JOB_HTML = """<!doctype html>
<html lang="de-DE">
<head>
  <script type="application/ld+json">{broken json</script>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "Cloud DevSecOps Engineer (m/w/d)",
    "description": "<p>Wir suchen Unterstuetzung im Bereich <strong>Kubernetes</strong>.</p><h3>DEINE MISSION</h3><ul><li>Betrieb von <em>GitOps</em>-Pipelines</li><li>Terraform &amp; Ansible</li></ul><p>Projektstandort: Bonn, deutschlandweit</p><p>Zeitraum: 1. Januar bis 31. Dezember 2027</p><p>Arbeitsmix: 90% Remote</p>",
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

SAMPLE_FALLBACK_JOB_HTML = """<!doctype html>
<html lang="de-DE">
<body>
  <main>
    <div>
      <p>Vollzeit</p>
      <h1>Senior Platform Engineer (m/w/d)</h1>
    </div>
    <section>
      <h2>Aufgaben</h2>
      <p>Aufbau und Betrieb von Cloud-Infrastruktur mit Kubernetes.</p>
    </section>
  </main>
</body>
</html>
"""


def test_parse_listing_html_extracts_and_deduplicates_job_links():
    adapter = Virtual7Adapter("virtual7", {})
    entries = adapter.parse_listing_html(SAMPLE_LISTING_HTML)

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


def test_parse_listing_html_filters_by_employment_type_and_limit():
    adapter = Virtual7Adapter("virtual7", {"employment_types": ["projektbasiert"]})
    entries = adapter.parse_listing_html(SAMPLE_LISTING_HTML)
    assert [e["title"] for e in entries] == ["Cloud DevSecOps Engineer (m/w/d)"]

    limited = Virtual7Adapter("virtual7", {}).parse_listing_html(
        SAMPLE_LISTING_HTML, limit=1
    )
    assert len(limited) == 1


def test_parse_job_html_extracts_jsonld_markdown_and_details():
    adapter = Virtual7Adapter("virtual7", {})
    url = "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/"
    schema = adapter.parse_job_html(url, SAMPLE_JOB_HTML)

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


def test_parse_job_html_falls_back_when_jsonld_missing():
    adapter = Virtual7Adapter("virtual7", {})
    url = "https://virtual7.de/jobs/senior-platform-engineer-m-w-d/"
    schema = adapter.parse_job_html(url, SAMPLE_FALLBACK_JOB_HTML)

    assert schema["title"] == "Senior Platform Engineer (m/w/d)"
    assert schema["company"] == "virtual7 GmbH"
    assert schema["reference_id"] == "senior-platform-engineer-m-w-d"
    assert schema["details"]["vertragsart"] == "Vollzeit"
    assert "Cloud-Infrastruktur mit Kubernetes" in schema["description"]


def test_email_agent_loads_virtual7_adapter_and_ingests_with_dedupe(tmp_path):
    config = {
        "providers": {
            "virtual7": {
                "enabled": True,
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
    assert isinstance(adapter, Virtual7Adapter)
    assert adapter.get_provider_name() == "virtual7 GmbH"

    def fake_get(url, headers=None, timeout=20):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if url.rstrip("/") == "https://virtual7.de/jobs":
            resp.text = SAMPLE_LISTING_HTML
        elif "cloud-devsecops" in url:
            resp.text = SAMPLE_JOB_HTML
        else:
            resp.text = SAMPLE_FALLBACK_JOB_HTML
        return resp

    output_dir = str(tmp_path / "projects")
    with patch("scraping_adapters.virtual7.requests.get", side_effect=fake_get):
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


def test_shared_feed_run_delegates_to_adapter_fetch_entries(tmp_path):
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
    mock_adapter.parse.return_value = Virtual7Adapter("virtual7", {}).parse_job_html(
        "https://virtual7.de/jobs/cloud-devsecops-engineer-m-w-d/", SAMPLE_JOB_HTML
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


def test_virtual7_rejects_off_domain_urls():
    adapter = Virtual7Adapter("virtual7", {})
    with pytest.raises(ValueError):
        adapter.fetch_entries("https://example.com/jobs/")
    with pytest.raises(ValueError):
        adapter.parse("https://example.com/jobs/some-role/")
    with pytest.raises(ValueError):
        adapter.parse("https://virtual7.de/jobs/")


def test_parse_job_html_sanitizes_untrusted_jsonld_url_and_strips_scripts():
    html = r"""<!doctype html>
<html>
<head>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "DevOps Engineer (m/w/d)",
    "url": "javascript:alert(1)",
    "description": "<p><strong>Projektstandort:</strong> Bonn</p><script>evil()<\/script>",
    "jobLocation": [{"@type": "Place", "address": {"addressLocality": "Karlsruhe"}}]
  }
  </script>
</head>
<body>
  <main>
    <style>.hidden { display: none; }</style>
    <script>console.log("ignore")</script>
    <h2>Aufgaben</h2>
    <p>Kubernetes Betrieb</p>
  </main>
</body>
</html>
"""
    adapter = Virtual7Adapter("virtual7", {})
    url = "https://virtual7.de/jobs/devops-engineer-m-w-d/"
    schema = adapter.parse_job_html(url, html)

    assert schema["url"] == url
    assert schema["details"]["ort"] == "Bonn"
    assert "evil()" not in schema["description"]

    # Fallback path without JSON-LD preserves headings and strips script/style inside <main>
    fallback_html = html.replace("JobPosting", "WebPage")
    fallback = adapter.parse_job_html(url, fallback_html)
    assert "### Aufgaben" in fallback["description"]
    assert "Kubernetes Betrieb" in fallback["description"]
    assert "console.log" not in fallback["description"]
    assert ".hidden" not in fallback["description"]


def test_parse_listing_html_strips_query_and_fragment_from_job_urls():
    html = """<div class="results_list_wrapper">
      <a href="https://virtual7.de/jobs/cloud-engineer-m-w-d/?utm_source=test#top">
        <p class="text-body-s">Projektbasiert</p>
        <p class="text-cursive">Cloud Engineer (m/w/d)</p>
      </a>
    </div>"""
    entries = Virtual7Adapter("virtual7", {}).parse_listing_html(html)
    assert len(entries) == 1
    assert entries[0]["link"] == "https://virtual7.de/jobs/cloud-engineer-m-w-d/"

