"""
Smoke-Tests: Alle Kernmodule müssen importierbar sein.

Diese Tests prüfen ausschließlich, ob die Module geladen werden können —
keine echten API-Aufrufe, keine Netzwerkverbindungen, keine Datenbankzugriffe.

Hintergrund (Phase 0): application_generator.py nutzte veraltete LangChain-APIs
(langchain.prompts.PromptTemplate, langchain.chains.LLMChain,
langchain.chat_models.ChatOpenAI), die in LangChain 1.x entfernt wurden.
Fix: Migration auf langchain_core.prompts und LCEL (prompt | llm).
"""

import importlib
import warnings
import pytest


# Module die ohne Konfiguration oder Credentials importierbar sein müssen
CORE_MODULES = [
    "state_manager",
    "dedupe_service",
    "scores",
    "application_generator",
    "email_agent",
    "evaluate_projects",
    "logging_config",
    "file_purger",
]


@pytest.mark.parametrize("module_name", CORE_MODULES)
def test_module_imports_without_error(module_name):
    """Jedes Kernmodul muss ohne ImportError ladbar sein."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        try:
            importlib.import_module(module_name)
        except ImportError as e:
            pytest.fail(f"Modul '{module_name}' nicht importierbar: {e}")


def test_application_generator_no_langchain():
    """application_generator.py soll direkt native SDKs statt LangChain nutzen."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "application_generator.py").read_text(encoding="utf-8")
    assert "langchain" not in src.lower(), (
        "application_generator.py enthält noch LangChain-Referenzen"
    )
    assert "from openai import OpenAI" in src
    assert "from anthropic import Anthropic" in src
    assert "from google import genai" in src
