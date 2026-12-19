"""`python -m omli.integrity` help contract.

There was no help handling, so ``keygen --help`` ran the key ceremony and ``rotate --help``
retired the live key. ``-h``/``--help`` on the command or any subcommand must print usage,
exit 0, and touch nothing.

Everything runs against a temporary home (``OMLI_HOME``) with a temporary private-key path
(``OMLI_SEAL_KEY``); a real key and real logs are never reachable from here.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from omli.integrity.__main__ import main

PW = "test-passphrase-not-a-secret"
SUBCOMMANDS = ("seal", "verify", "keygen", "rotate", "revoke")


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A throwaway home and key location. Nothing outside tmp_path is reachable."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("OMLI_HOME", str(home))
    monkeypatch.setenv("OMLI_SEAL_KEY", str(tmp_path / "keys" / "seal.key"))
    monkeypatch.setenv("OMLI_SEAL_PASSPHRASE", PW)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _snapshot(root: Path) -> dict:
    """Every file under root -> sha256 of its bytes (detects create, change, delete)."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_top_level_help_prints_usage_and_exits_zero(root, capsys, flag):
    before = _snapshot(root)
    assert main([flag]) == 0
    out = capsys.readouterr().out
    assert "usage:" in out
    for cmd in SUBCOMMANDS:
        assert cmd in out
    assert _snapshot(root) == before


@pytest.mark.parametrize("flag", ["-h", "--help"])
@pytest.mark.parametrize("cmd", SUBCOMMANDS)
def test_subcommand_help_prints_usage_and_does_nothing(root, capsys, cmd, flag):
    before = _snapshot(root)
    assert main([cmd, flag]) == 0
    out = capsys.readouterr().out
    assert "usage:" in out and cmd in out
    assert _snapshot(root) == before


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_keygen_help_creates_no_key_file(root, flag):
    assert main(["keygen", flag]) == 0
    assert not (root / "keys" / "seal.key").exists()
    assert _snapshot(root) == {}


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_rotate_help_changes_no_key_file(root, flag):
    assert main(["keygen"]) == 0                      # a live key exists to be (not) rotated
    before = _snapshot(root)
    assert any(k.endswith("seal.key") for k in before)
    assert any(k.endswith("keyring.jsonl") for k in before)
    assert main(["rotate", flag]) == 0
    assert _snapshot(root) == before                  # private key, public key, keyring untouched


def test_help_wins_over_other_flags_and_args(root):
    before = _snapshot(root)
    assert main(["seal", "--no-sign", "x.jsonl", "--help"]) == 0
    assert main(["revoke", "abc", "-h"]) == 0
    assert _snapshot(root) == before


def test_unknown_command_still_exits_two(root):
    assert main(["bogus"]) == 2
    assert main([]) == 2
