"""
LLM provider chain and extraction provenance.

Found in Step C/D: when Groq hit its daily cap (HTTP 429), extraction silently
switched to a rule-based fallback and the record did not say so.
"""

import os
import unittest
import pytest

import src.medical_extractor as mx
from src.llm_client import LLMClient, LLMProviderChain, build_llm_chain

TRANSCRIPT = "Doctor: Take paracetamol 650 mg three times a day after food for five days."
GOOD = {"medications": [{"name": "Paracetamol", "strength": "650 mg", "frequency": "three times a day",
                         "duration": "5 days",
                         "source_text": "Take paracetamol 650 mg three times a day after food for five days."}],
        "tests": [], "instructions": [], "follow_up": {"time": None, "instructions": None},
        "warnings": [], "symptoms_mentioned": [], "uncertain_items": [], "requires_doctor_review": True}


def _client(provider, behaviour):
    c = LLMClient(provider=provider, model=f"{provider}-model", api_key="test-key")
    c.generate_json = behaviour
    return c


def _fail(**kw):
    raise RuntimeError("API Error (HTTP 429, daily quota)")


def test_chain_falls_back_and_reports_provider():
    chain = LLMProviderChain([_client("groq", _fail), _client("nvidia", lambda **kw: {"ok": 1})])
    data, meta = chain.generate_json_with_meta("sys", "user")
    assert data == {"ok": 1}
    assert meta["provider"] == "nvidia" and meta["model"] == "nvidia-model"
    assert meta["failed_providers"][0]["provider"] == "groq"


def test_chain_raises_when_all_fail():
    chain = LLMProviderChain([_client("groq", _fail), _client("nvidia", _fail)])
    with pytest.raises(RuntimeError, match="All LLM providers failed"):
        chain.generate_json("sys", "user")


def test_build_chain_adds_nvidia_only_when_key_set(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "primary")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    assert [c.provider for c in build_llm_chain().clients] == ["groq"]
    monkeypatch.setenv("NVIDIA_API_KEY", "nv")
    chain = build_llm_chain()
    assert [c.provider for c in chain.clients] == ["groq", "nvidia"]
    assert "integrate.api.nvidia.com" in chain.clients[1].base_url


def test_extraction_records_llm_provenance(monkeypatch):
    chain = LLMProviderChain([_client("groq", _fail), _client("nvidia", lambda **kw: GOOD)])
    monkeypatch.setattr(mx, "_LLM_CLIENT", chain)
    rec = mx.extract_medical_record(TRANSCRIPT)["medical_information"]
    assert rec["extraction_provenance"]["method"] == "llm"
    assert rec["extraction_provenance"]["provider"] == "nvidia"


def test_extraction_labels_rule_based_fallback(monkeypatch):
    chain = LLMProviderChain([_client("groq", _fail), _client("nvidia", _fail)])
    monkeypatch.setattr(mx, "_LLM_CLIENT", chain)
    rec = mx.extract_medical_record(TRANSCRIPT)["medical_information"]
    assert rec["extraction_provenance"]["method"] == "rule_based_fallback"
    assert rec["requires_doctor_review"] is True
    assert "rule-based fallback" in rec["uncertain_items"][0]


class NvidiaSettingsTests(unittest.TestCase):
    def _nvidia(self, env):
        from unittest.mock import patch
        from src.llm_client import build_llm_chain
        base = {"NVIDIA_API_KEY": "nv-test", "LLM_API_KEY": "gq-test", "LLM_PROVIDER": "groq"}
        with patch.dict(os.environ, {**base, **env}, clear=False):
            return [c for c in build_llm_chain().clients if c.provider == "nvidia"][0]

    def test_timeout_thinking_and_base_url_from_env(self):
        c = self._nvidia({"NVIDIA_TIMEOUT_SECONDS": "150", "NVIDIA_THINKING": "off",
                          "NVIDIA_BASE_URL": "https://example.invalid/v1/chat/completions",
                          "NVIDIA_MODEL": "qwen/qwen4-35b-a3b"})
        self.assertEqual(c.timeout, 150.0)
        self.assertEqual(c.extra_payload, {"chat_template_kwargs": {"enable_thinking": False}})
        self.assertEqual(c.base_url, "https://example.invalid/v1/chat/completions")

    def test_defaults_when_unset(self):
        from src.llm_client import DEFAULT_NVIDIA_MODEL, PROVIDER_URLS
        c = self._nvidia({"NVIDIA_TIMEOUT_SECONDS": "", "NVIDIA_THINKING": "", "NVIDIA_BASE_URL": "", "NVIDIA_MODEL": ""})
        self.assertEqual((c.model, c.base_url, c.timeout, c.extra_payload),
                         (DEFAULT_NVIDIA_MODEL, PROVIDER_URLS["nvidia"], 120.0, {}))

    def test_timeout_is_not_retried(self):
        import httpx
        from unittest.mock import patch
        from src.llm_client import LLMClient
        c = LLMClient(provider="nvidia", model="m", api_key="k", base_url="https://x.invalid", timeout=1)
        with patch("httpx.Client.post", side_effect=httpx.ReadTimeout("slow")) as post:
            with self.assertRaises(RuntimeError):
                c.generate_json("s", "u", max_retries=3)
        self.assertEqual(post.call_count, 1)
