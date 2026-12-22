"""Tests for environment-driven settings."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from xmpp_mcp.config import Settings, adopt_env_prefix, load_settings

_BASE = {"xmpp_jid": "bot@example.com", "xmpp_password": "secret"}


def _settings(**overrides: object) -> Settings:
    # _env_file=None keeps tests isolated from any real .env on disk.
    return Settings(_env_file=None, **{**_BASE, **overrides})  # type: ignore[arg-type]


def test_required_fields_have_defaults() -> None:
    s = _settings()
    assert s.xmpp_jid == "bot@example.com"
    assert s.xmpp_port == 5222
    assert s.xmpp_tls_insecure is False
    assert s.xmpp_nick == "xmpp-mcp"


def test_missing_required_field_raises() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, xmpp_jid="bot@example.com")  # type: ignore[call-arg]


def test_openfire_disabled_without_base_url() -> None:
    assert _settings(openfire_secret_key="k").openfire_enabled is False


def test_openfire_enabled_with_secret_key() -> None:
    s = _settings(openfire_base_url="http://of:9090", openfire_secret_key="k")
    assert s.openfire_enabled is True


def test_openfire_enabled_with_basic_auth() -> None:
    s = _settings(
        openfire_base_url="http://of:9090",
        openfire_admin_user="admin",
        openfire_admin_password="pw",
    )
    assert s.openfire_enabled is True


def test_openfire_disabled_with_partial_basic_auth() -> None:
    s = _settings(openfire_base_url="http://of:9090", openfire_admin_user="admin")
    assert s.openfire_enabled is False


def test_settings_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XMPP_JID", "env@example.com")
    monkeypatch.setenv("XMPP_PASSWORD", "envpw")
    monkeypatch.setenv("XMPP_PORT", "5269")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.xmpp_jid == "env@example.com"
    assert s.xmpp_port == 5269


# --- agent identity / channel settings --------------------------------------


def test_jid_template_is_expanded() -> None:
    s = _settings(
        xmpp_jid="{agent}.{host}@example.com",
        xmpp_agent_name="Reviewer",
        xmpp_agent_host="host1",
    )
    assert s.xmpp_jid == "reviewer.host1@example.com"


def test_jid_template_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XMPP_JID", "{agent}@{host}")
    monkeypatch.setenv("XMPP_PASSWORD", "pw")
    monkeypatch.setenv("XMPP_AGENT_NAME", "myagent")
    monkeypatch.setenv("XMPP_AGENT_HOST", "host1.foo")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.xmpp_jid == "myagent@host1.foo"


def test_jid_template_without_agent_name_fails() -> None:
    with pytest.raises(ValidationError, match="XMPP_AGENT_NAME"):
        _settings(xmpp_jid="{agent}@example.com")


@pytest.mark.parametrize("bad", ["example.com", "{agnet}@example.com", "a@b@c"])
def test_invalid_jid_fails(bad: str) -> None:
    with pytest.raises(ValidationError):
        _settings(xmpp_jid=bad, xmpp_agent_name="x")


def test_nick_defaults_to_agent_name() -> None:
    s = _settings(xmpp_agent_name="Reviewer")
    assert s.xmpp_nick == "Reviewer"


def test_explicit_nick_beats_agent_name(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(xmpp_agent_name="Reviewer", xmpp_nick="rev").xmpp_nick == "rev"
    monkeypatch.setenv("XMPP_NICK", "from-env")
    assert _settings(xmpp_agent_name="Reviewer").xmpp_nick == "from-env"


def test_agent_id_falls_back_to_claude_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-123")
    assert _settings().xmpp_agent_id == "sess-123"
    monkeypatch.setenv("XMPP_AGENT_ID", "explicit")
    assert _settings().xmpp_agent_id == "explicit"


def test_display_name_precedence() -> None:
    assert _settings().display_name == "bot"  # localpart
    assert _settings(xmpp_agent_name="Rev").display_name == "Rev"
    assert _settings(xmpp_agent_name="Rev", xmpp_display_name="Code Reviewer").display_name == (
        "Code Reviewer"
    )


def test_channel_off_by_default() -> None:
    assert _settings().xmpp_channel is False


def test_channel_allow_defaults_to_own_domain() -> None:
    assert _settings().channel_allow_patterns == ["*@example.com"]


def test_channel_allow_is_split() -> None:
    s = _settings(xmpp_channel_allow=" alice@example.com, *@partner.org ,,alice@example.com")
    assert s.channel_allow_patterns == ["alice@example.com", "*@partner.org"]


def test_auto_join_rooms_split() -> None:
    s = _settings(xmpp_auto_join="agents@conf.example.com, ops@conf.example.com")
    assert s.auto_join_rooms == ["agents@conf.example.com", "ops@conf.example.com"]
    assert _settings().auto_join_rooms == []


def test_load_settings_overrides_win_and_ignore_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from xmpp_mcp.config import load_settings

    monkeypatch.setenv("XMPP_JID", "env@example.com")
    monkeypatch.setenv("XMPP_PASSWORD", "pw")
    monkeypatch.setenv("XMPP_CHANNEL", "true")
    monkeypatch.chdir("/")  # keep any developer .env out of it
    s = load_settings(xmpp_jid="cli@example.com", xmpp_channel=None)
    assert s.xmpp_jid == "cli@example.com"
    assert s.xmpp_channel is True  # None override must not mask the env var


def test_nick_explicitness_survives_defaulting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defaulting the nick must not make it look configured.

    pydantic v2 counts a validator's own assignment as "set", so
    model_fields_set can't answer this after validation — which once meant
    room nicks never followed a rename.
    """
    assert _settings(xmpp_agent_name="Rev").nick_is_explicit is False
    assert _settings(xmpp_agent_name="Rev", xmpp_nick="rev").nick_is_explicit is True
    monkeypatch.setenv("XMPP_NICK", "from-env")
    assert _settings(xmpp_agent_name="Rev").nick_is_explicit is True


# --- a second account (--env-prefix) -----------------------------------------


def test_env_prefix_takes_its_own_settings_and_nothing_of_the_first() -> None:
    env = {"PATH": "/bin", "XMPP_JID": "a@one.test", "XMPP_PASSWORD": "one",
           "XMPP_CHANNEL_ALLOW": "*@one.test", "OPENFIRE_SECRET_KEY": "k",
           "XMPP_CLAUDE_SESSION": "off", "XMPP_MCP_TRANSPORT": "stdio",
           "XMPP2_JID": "a@two.test", "XMPP2_HOST_KEY_FILE": "/two.key"}
    adopt_env_prefix("XMPP2_", env)
    assert {k: v for k, v in env.items() if not k.startswith("XMPP2_")} == {
        "PATH": "/bin", "XMPP_CLAUDE_SESSION": "off", "XMPP_MCP_TRANSPORT": "stdio",
        "XMPP_JID": "a@two.test", "XMPP_HOST_KEY_FILE": "/two.key"}


def test_env_prefix_ignores_case_as_the_settings_do(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", dict(os.environ) | {
        "xmpp_password": "one", "Xmpp_Host": "one.host", "xmpp_host_key_file": "/one.key",
        "xmpp_channel_allow": "*@one.test", "openfire_secret_key": "k",
        "xmpp2_jid": "a@two.test", "XMPP2_PASSWORD": "two"})
    adopt_env_prefix("XMPP2_")
    got = load_settings(_env_file=False)
    assert (got.xmpp_jid, got.xmpp_password) == ("a@two.test", "two")
    assert (got.xmpp_host, got.xmpp_host_key_file, got.xmpp_channel_allow,
            got.openfire_secret_key) == (None, None, None, None)


@pytest.mark.parametrize("prefix", ["", "XMPP2", "xmpp2_", "XMPP_", "XMPP_B_", "OPENFIRE_"])
def test_env_prefix_refuses_an_ambiguous_prefix(prefix: str) -> None:
    env = {"XMPP_JID": "a@one.test", f"{prefix}JID": "b@two.test"}
    before = dict(env)
    with pytest.raises(ValueError, match="--env-prefix"):
        adopt_env_prefix(prefix, env)
    assert env == before


def test_env_prefix_without_a_jid_never_falls_back_to_the_first_account() -> None:
    env = {"XMPP_JID": "a@one.test", "XMPP_PASSWORD": "one"}
    with pytest.raises(ValueError, match="XMPP2_JID is not set"):
        adopt_env_prefix("XMPP2_", env)


def test_dotenv_is_not_read_for_a_second_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("XMPP_JID=a@one.test\nXMPP_PASSWORD=one\n")
    monkeypatch.chdir(tmp_path)
    assert load_settings().xmpp_jid == "a@one.test"
    monkeypatch.setenv("XMPP_JID", "a@two.test")
    with pytest.raises(ValueError, match="XMPP_PASSWORD"):
        load_settings(_env_file=False)
