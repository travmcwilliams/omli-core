"""The dashboard chat's model timeout can be raised for slow CPUs through OMLI_CHAT_TIMEOUT_S.

Unset (or invalid) keeps the provider default, so nothing changes for anyone who does not set it.
"""
import omli.mindmap.brain as brain
from omli.viz import chat


def _capture(monkeypatch):
    seen = {}

    def fake_mindmap_generate(registry_path, **kwargs):
        seen.update(kwargs)
        return lambda prompt: "ok"

    monkeypatch.setattr(brain, "mindmap_generate", fake_mindmap_generate)
    monkeypatch.setenv("OMLI_MINDMAP_MODEL", "example-model")
    return seen


def test_no_timeout_env_keeps_provider_default(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.delenv("OMLI_CHAT_TIMEOUT_S", raising=False)
    chat._default_generate()
    assert seen.get("timeout_s") is None


def test_timeout_env_is_passed_to_the_model(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setenv("OMLI_CHAT_TIMEOUT_S", "300")
    chat._default_generate()
    assert seen.get("timeout_s") == 300.0


def test_invalid_timeout_env_is_ignored(monkeypatch):
    seen = _capture(monkeypatch)
    for bad in ("", "abc", "0", "-5", "nan", "inf"):
        seen.clear()
        monkeypatch.setenv("OMLI_CHAT_TIMEOUT_S", bad)
        chat._default_generate()
        assert seen.get("timeout_s") is None, bad
