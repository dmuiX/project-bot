from evaluate_projects import pre_evaluate_project


def _noop_log(_msg: str) -> None:
    return None


def test_target_score_decouples_denominator_from_total_weighted_tags():
    config = {
        "pre_evaluation": {
            "acceptance_threshold": 25,
            "target_score": 200,
            "weighted_tags": {
                "kubernetes": 30,
                "platform engineer": 30,
                "devops": 25,
                "linux": 25,
                "docker": 20,
                "terraform": 30,
                "ansible": 25,
                "k3s": 20,
                "longhorn": 15,
                "openbao": 20,
                "cloudnativepg": 15,
                "hetzner": 15,
                "cilium": 15,
            },
        }
    }
    content = """---
title: Platform Engineer – Service Mesh Security & Development
---
# Platform Engineer – Service Mesh Security & Development
Betrieb und Weiterentwicklung unserer Kubernetes-Plattform.
"""
    score, rationale = pre_evaluate_project(content, config, _noop_log)
    # 30 (kubernetes) + 30 (platform engineer) = 60 / 200 = 30%
    assert score == 30
    assert "kubernetes" in rationale
    assert "platform engineer" in rationale


def test_target_score_caps_at_100():
    config = {
        "pre_evaluation": {
            "target_score": 50,
            "weighted_tags": {
                "kubernetes": 30,
                "devops": 25,
                "terraform": 30,
            },
        }
    }
    content = "# DevOps Engineer\nKubernetes and Terraform"
    score, _ = pre_evaluate_project(content, config, _noop_log)
    assert score == 100


def test_legacy_denominator_preserved_when_target_score_omitted():
    config = {
        "pre_evaluation": {
            "weighted_tags": {
                "kubernetes": 30,
                "terraform": 30,
                "ansible": 40,
            },
        }
    }
    content = "# Kubernetes Engineer\nKubernetes only."
    score, _ = pre_evaluate_project(content, config, _noop_log)
    assert score == 30


def test_title_forbidden_tags_rejects_when_in_title_but_allows_body_mention():
    config = {
        "pre_evaluation": {
            "target_score": 100,
            "title_forbidden_tags": ["kotlin", "spring boot", "php", "c#", "c++"],
            "forbidden_tags": ["sap"],
            "weighted_tags": {
                "devops": 25,
                "kubernetes": 30,
            },
        }
    }

    # Body mentions Spring Boot / Kotlin / PHP as workloads -> MUST NOT reject
    devops_content = """---
title: DevOps Engineer CI/CD Platform (m/w/d)
---
# DevOps Engineer CI/CD Platform (m/w/d)
CI/CD Pipelines für Spring Boot, Kotlin und PHP Services auf Kubernetes.
"""
    score, _ = pre_evaluate_project(devops_content, config, _noop_log)
    assert score == 55

    # Title is actually a Kotlin/PHP/C# role -> MUST reject with -1
    kotlin_role = """---
title: Senior Kotlin Backend Developer (m/w/d)
---
# Senior Kotlin Backend Developer (m/w/d)
Kubernetes deployment experience is a plus.
"""
    score_k, rationale_k = pre_evaluate_project(kotlin_role, config, _noop_log)
    assert score_k == -1
    assert "kotlin" in rationale_k.lower()

    # Non-word punctuation tags like C# and C++ must still match in title
    csharp_role = "# Senior C# Backend Engineer\nKubernetes and DevOps"
    score_cs, rationale_cs = pre_evaluate_project(csharp_role, config, _noop_log)
    assert score_cs == -1
    assert "c#" in rationale_cs.lower()


def test_full_text_forbidden_tags_still_reject_in_body():
    config = {
        "pre_evaluation": {
            "forbidden_tags": ["sap", "s/4hana"],
            "weighted_tags": {"kubernetes": 30, "devops": 25},
        }
    }
    content = """---
title: Cloud Engineer (m/w/d)
---
# Cloud Engineer (m/w/d)
Migration von SAP S/4HANA Workloads mit Kubernetes und DevOps.
"""
    score, rationale = pre_evaluate_project(content, config, _noop_log)
    assert score == -1
    assert "sap" in rationale.lower()


def test_weighted_tags_use_token_boundaries():
    config = {
        "pre_evaluation": {
            "target_score": 100,
            "weighted_tags": {
                "sre": 25,
                "flux": 20,
                "kubernetes": 30,
            },
        }
    }
    content = """---
title: Backup Architect
---
# Backup Architect
Ausreichend Erfahrung mit InfluxDB und Kubernetes-Plattform.
"""
    score, rationale = pre_evaluate_project(content, config, _noop_log)
    # Only 'kubernetes' should match (not 'sre' in 'Ausreichend' or 'flux' in 'InfluxDB')
    assert score == 30
    assert "kubernetes" in rationale
    assert "sre" not in rationale
    assert "flux" not in rationale


def test_title_extraction_handles_inline_dashes_and_missing_frontmatter_title():
    config = {
        "pre_evaluation": {
            "target_score": 100,
            "title_forbidden_tags": ["kotlin", "php"],
            "weighted_tags": {"ansible": 25, "devops": 25},
        }
    }
    # Inline "---" in frontmatter title must not break YAML parsing
    with_dashes = """---
title: "DevOps Engineer (m/w/d) Ansible --- Remote"
---
# DevOps Engineer (m/w/d) Ansible --- Remote
Automatisierung von PHP und Kotlin Deployments mit Ansible.
"""
    score, _ = pre_evaluate_project(with_dashes, config, _noop_log)
    assert score == 50

    # Frontmatter without title must fall back to body H1, not YAML metadata
    no_fm_title = """---
provider_id: freelancermap
# comment line
---
# Senior Kotlin Developer
DevOps and Ansible mentioned.
"""
    score_k, _ = pre_evaluate_project(no_fm_title, config, _noop_log)
    assert score_k == -1


def test_unicode_umlaut_boundaries_and_bool_target_score():
    config = {
        "pre_evaluation": {
            "target_score": True,  # bool must be ignored -> falls back to max_score (100)
            "title_forbidden_tags": ["", None],  # empty/non-string must not reject
            "weighted_tags": {"rest": 50, "kubernetes": 50},
        }
    }
    content = "# Platform Engineer\nRestübernahme der Kubernetes-Plattform."
    score, rationale = pre_evaluate_project(content, config, _noop_log)
    # 'rest' must NOT match inside 'Restübernahme'; target_score=True falls back to max_score=100
    assert score == 50
    assert "kubernetes" in rationale
    assert "rest" not in rationale
