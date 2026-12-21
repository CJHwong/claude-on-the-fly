"""Coverage for the preflight branches that refuse or warn at startup."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from claude_on_the_fly import cli_contract, preflight
from claude_on_the_fly.agent import AgentProfile
from claude_on_the_fly.preflight import check_slack

from .test_preflight import _make_slack_client


class TestStubBackend:
    def test_stub_backend_warns_and_checks_no_cli(self, caplog):
        profile = AgentProfile(backend="stub", mode="native", model="", effort="")
        with (
            patch.object(cli_contract, "check_cli_contract") as contract,
            patch.object(preflight, "check_claude_cli") as claude_check,
            caplog.at_level(logging.WARNING, logger="claude_on_the_fly.preflight"),
        ):
            preflight._check_agent_cli(profile)
        assert "stub agent backend" in caplog.text
        assert "Never run agent.backend=stub in production" in caplog.text
        contract.assert_not_called()
        claude_check.assert_not_called()


class TestContractCheckNeverBlocks:
    def test_contract_check_failure_is_swallowed(self):
        profile = AgentProfile(backend="claude", mode="native", model="", effort="")
        with (
            patch.object(
                cli_contract, "check_cli_contract", side_effect=RuntimeError("boom")
            ),
            patch.object(cli_contract, "check_live_shapes", return_value=[]),
            patch.object(preflight, "check_claude_cli") as claude_check,
        ):
            preflight._check_agent_cli(profile)  # must not raise
        # The mode check still ran after the contract probe blew up.
        claude_check.assert_called_once()

    def test_contract_failure_is_logged_at_debug_only(self, caplog):
        profile = AgentProfile(backend="claude", mode="native", model="", effort="")
        with (
            patch.object(
                cli_contract, "check_cli_contract", side_effect=RuntimeError("boom")
            ),
            patch.object(cli_contract, "check_live_shapes", return_value=[]),
            patch.object(preflight, "check_claude_cli"),
            caplog.at_level(logging.DEBUG, logger="claude_on_the_fly.preflight"),
        ):
            preflight._check_agent_cli(profile)
        records = [r for r in caplog.records if "contract check failed" in r.message]
        assert [r.levelno for r in records] == [logging.DEBUG]


class TestCheckSlackIdentityFields:
    @pytest.mark.parametrize("team_id", [None, 123], ids=["missing", "non-string"])
    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_no_team_id_refuses_to_start_under_enforce(
        self, mock_client_cls, monkeypatch, team_id
    ):
        """No team_id means no workspace binding; enforce (the default) is
        fail-closed, like a missing user_id."""
        monkeypatch.setenv("COTF_STRICT_CONFIG", "enforce")
        payload = {"ok": True, "user_id": "U1", "user": "u", "team": "t"}
        if team_id is not None:
            payload["team_id"] = team_id
        mock_client_cls.return_value = _make_slack_client(payload)
        with pytest.raises(SystemExit, match="no team_id"):
            await check_slack("xapp-valid", "xoxp-valid")

    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_an_org_wide_install_is_named_in_the_refusal(
        self, mock_client_cls, monkeypatch
    ):
        """An Enterprise Grid org-wide install answers with an enterprise_id
        and no team_id. The operator needs that cause, not only the switch."""
        monkeypatch.setenv("COTF_STRICT_CONFIG", "enforce")
        payload = {
            "ok": True,
            "user_id": "U1",
            "user": "u",
            "enterprise_id": "E0ORG",
            "is_enterprise_install": True,
        }
        mock_client_cls.return_value = _make_slack_client(payload)
        with pytest.raises(SystemExit, match=r"org-wide install.*E0ORG"):
            await check_slack("xapp-valid", "xoxp-valid")

    @pytest.mark.parametrize("team_id", [None, 123], ids=["missing", "non-string"])
    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_no_team_id_runs_unbound_under_warn(
        self, mock_client_cls, monkeypatch, caplog, team_id
    ):
        """`security.strict_config: warn` is the migration window: the old
        run-unbound behaviour, with the warning kept."""
        monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
        payload = {"ok": True, "user_id": "U1", "user": "u", "team": "t"}
        if team_id is not None:
            payload["team_id"] = team_id
        mock_client_cls.return_value = _make_slack_client(payload)
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.preflight"):
            identity = await check_slack("xapp-valid", "xoxp-valid")
        assert identity.team_id == ""
        assert "no team_id" in caplog.text

    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_non_string_bot_id_becomes_empty(self, mock_client_cls):
        mock_client_cls.return_value = _make_slack_client(
            {
                "ok": True,
                "user_id": "U1",
                "user": "u",
                "team": "t",
                "team_id": "T1",
                "bot_id": ["B1"],
            }
        )
        identity = await check_slack("xapp-valid", "xoxp-valid")
        assert identity.bot_id == ""
        assert identity.team_id == "T1"


def _bot_client(client_mod, info_json):
    """A client whose first POST is auth.test for a bot, second is bots.info."""
    from unittest.mock import AsyncMock, MagicMock

    auth = MagicMock()
    auth.json.return_value = {
        "ok": True,
        "user_id": "UBOT",
        "user": "bot",
        "team": "t",
        "team_id": "T1",
        "bot_id": "B1",
    }
    info = MagicMock()
    info.json.return_value = info_json
    client = AsyncMock()
    client.post = AsyncMock(side_effect=[auth, info])
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client_mod.return_value = client
    return client


class TestCheckSlackBotsInfo:
    APP_TOKEN = "xapp-1-A111-222-secret"  # gitleaks:allow

    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_bots_info_failure_is_fatal(self, mock_client_cls):
        _bot_client(mock_client_cls, {"ok": False, "error": "bot_not_found"})
        with pytest.raises(SystemExit, match=r"bots\.info failed.*bot_not_found"):
            await check_slack(self.APP_TOKEN, "xoxb-valid")

    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_bots_info_without_app_id_warns_and_proceeds(
        self, mock_client_cls, caplog
    ):
        _bot_client(mock_client_cls, {"ok": True, "bot": {}})
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.preflight"):
            identity = await check_slack(self.APP_TOKEN, "xoxb-valid")
        assert "bots.info returned no app_id" in caplog.text
        assert identity.bot_id == "B1"

    @pytest.mark.asyncio
    @patch("claude_on_the_fly.preflight.httpx.AsyncClient")
    async def test_mismatched_app_ids_refuse_startup(self, mock_client_cls):
        _bot_client(mock_client_cls, {"ok": True, "bot": {"app_id": "A999"}})
        with pytest.raises(SystemExit, match="different apps"):
            await check_slack(self.APP_TOKEN, "xoxb-valid")
