"""Unit tests for the Harbor client and CLI (no network)."""

from __future__ import annotations

import base64
import sys
import types
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from granny.cli.harbor import harbor
from granny.harbor import HarborClient, HarborError, credentials_from_openbao
from granny.harbor.client import _repo_segment


class FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status_code = status
        self.text = text


def _client(**kwargs: Any) -> HarborClient:
    return HarborClient("https://registry.example.test", "robot$ci", "s3cret", **kwargs)


def test_basic_auth_header_and_scheme_default() -> None:
    c = HarborClient("registry.example.test", "admin", "pw")
    assert c.base_url == "https://registry.example.test"
    expected = base64.b64encode(b"admin:pw").decode()
    assert c._headers["Authorization"] == f"Basic {expected}"


def test_anonymous_client_has_no_auth_header() -> None:
    assert "Authorization" not in HarborClient("https://r")._headers


def test_missing_url_is_an_error() -> None:
    with pytest.raises(HarborError, match="HARBOR_URL"):
        HarborClient("")


def test_nested_repository_is_double_encoded() -> None:
    assert _repo_segment("team/api") == "team%252Fapi"
    assert _repo_segment("api") == "api"


def test_request_raises_on_http_error() -> None:
    c = _client()
    with patch.object(c._session, "request", return_value=FakeResponse(401, "denied")):
        with pytest.raises(HarborError) as exc:
            c.request("GET", "/projects")
    assert exc.value.status == 401


def test_rejected_credentials_fail_instead_of_falling_back_to_anonymous() -> None:
    c = _client()
    replies = [FakeResponse(401, "unauthorized"), FakeResponse(200, "[]")]
    with patch.object(c._session, "request", side_effect=replies):
        with pytest.raises(HarborError, match="rejected the credentials"):
            c.request("GET", "/projects")


def test_robot_credentials_pass_verification_once() -> None:
    c = _client()
    replies = [
        FakeResponse(412, "get current user not available for robot"),
        FakeResponse(200, '[{"name": "apps"}]'),
        FakeResponse(200, "[]"),
    ]
    with patch.object(c._session, "request", side_effect=replies) as req:
        assert c.request("GET", "/projects") == [{"name": "apps"}]
        assert c.request("GET", "/projects") == []
    urls = [call.args[1] for call in req.call_args_list]
    assert urls[0].endswith("/api/v2.0/users/current")
    assert urls.count("https://registry.example.test/api/v2.0/users/current") == 1


def test_anonymous_and_health_skip_verification() -> None:
    c = HarborClient("https://r")
    with patch.object(c._session, "request", return_value=FakeResponse(200, "[]")) as req:
        c.request("GET", "/projects")
    assert req.call_count == 1
    authed = _client()
    with patch.object(
        authed._session, "request", return_value=FakeResponse(200, '{"status":"healthy"}')
    ) as req:
        authed.health()
    assert req.call_count == 1


def test_paginate_stops_on_short_page() -> None:
    c = _client()
    pages = [[{"name": f"p{i}"} for i in range(2)], [{"name": "p2"}]]
    with patch.object(c, "request", side_effect=pages) as req:
        items = list(c._paginate("/projects", page_size=2))
    assert [i["name"] for i in items] == ["p0", "p1", "p2"]
    assert req.call_args_list[1].args[2]["page"] == 2


def test_paginate_respects_limit() -> None:
    c = _client()
    with patch.object(c, "request", return_value=[{"n": 1}, {"n": 2}]) as req:
        items = list(c._paginate("/projects", limit=1, page_size=2))
    assert items == [{"n": 1}]
    assert req.call_count == 1


def test_list_artifacts_path_and_params() -> None:
    c = _client()
    with patch.object(c, "request", return_value=[]) as req:
        c.list_artifacts("apps", "team/api")
    method, path, params = req.call_args.args
    assert method == "GET"
    assert path == "/projects/apps/repositories/team%252Fapi/artifacts"
    assert params["with_tag"] == "true"


def test_list_robots_filters_by_project_id() -> None:
    c = _client()
    with patch.object(c, "request", side_effect=[{"project_id": 7}, []]) as req:
        c.list_robots("apps")
    assert req.call_args_list[0].args == ("GET", "/projects/apps")
    assert req.call_args_list[1].args[2]["q"] == "Level=project,ProjectID=7"


def test_via_ssh_uses_locke_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class FakeTransport:
        def __init__(self, host: str, ca_file: str | None = None) -> None:
            self.host = host
            self.ca_file = ca_file

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            calls.append({"method": method, "url": url, **kwargs})
            return FakeResponse(200, '{"status": "healthy", "components": []}')

    module = types.ModuleType("locke.transport")
    module.SshCurlTransport = FakeTransport  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "locke.transport", module)

    c = _client(via_ssh="bastion", ca_file="/etc/ssl/ca.pem")
    assert c.health()["status"] == "healthy"
    assert c._transport.host == "bastion"
    assert c._transport.ca_file == "/etc/ssl/ca.pem"
    assert calls[0]["url"] == "https://registry.example.test/api/v2.0/health"
    assert calls[0]["headers"]["Authorization"].startswith("Basic ")


def test_transport_failure_becomes_harbor_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom:
        def __init__(self, **_kwargs: Any) -> None: ...

        def request(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("ssh to bastion failed")

    module = types.ModuleType("locke.transport")
    module.SshCurlTransport = Boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "locke.transport", module)

    with pytest.raises(HarborError, match="ssh to bastion failed"):
        _client(via_ssh="bastion").health()


def _fake_openbao(monkeypatch: pytest.MonkeyPatch, data: dict[str, str]) -> list[Any]:
    seen: list[Any] = []

    class FakeBao:
        @classmethod
        def from_profile(cls, name: str, token: str | None = None) -> FakeBao:
            seen.append((name, token))
            return cls()

        def read_data(self, path: str) -> dict[str, str]:
            seen.append(path)
            return data

    module = types.ModuleType("locke.openbao")
    module.OpenBaoClient = FakeBao  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "locke.openbao", module)
    return seen


def test_credentials_from_openbao_prefers_password_then_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_openbao(monkeypatch, {"username": "robot$ci", "token": "t0k"})
    assert credentials_from_openbao("ci/robot", profile="internal", token="bao") == (
        "robot$ci",
        "t0k",
    )
    assert seen == [("internal", "bao"), "ci/robot"]


def test_credentials_from_openbao_reports_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_openbao(monkeypatch, {"admin_password": "x"})
    with pytest.raises(HarborError, match="fields: admin_password"):
        credentials_from_openbao("app/registry", profile="p")
    assert credentials_from_openbao(
        "app/registry", profile="p", password_field="admin_password"
    ) == (None, "x")


def test_cli_projects_table(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HARBOR_USERNAME", "HARBOR_VIA_SSH", "HARBOR_CA_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("granny.credentials.get_secret", lambda _name: None)
    projects = [
        {"name": "apps", "project_id": 2, "metadata": {"public": "false"}, "repo_count": 3}
    ]
    with patch.object(HarborClient, "list_projects", return_value=projects) as lp:
        result = CliRunner().invoke(
            harbor,
            ["--url", "https://r", "--username", "u", "--password-stdin", "projects"],
            input="pw\n",
        )
    assert result.exit_code == 0, result.output
    assert "apps" in result.output and "private" in result.output
    lp.assert_called_once()


def test_cli_openbao_credentials_with_username_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_openbao(monkeypatch, {"admin_password": "x"})
    monkeypatch.setattr("granny.credentials.get_secret", lambda _name: None)
    built: dict[str, Any] = {}
    real_init = HarborClient.__init__

    def spy(self: HarborClient, *args: Any, **kwargs: Any) -> None:
        built["args"] = args
        real_init(self, *args, **kwargs)

    with (
        patch.object(HarborClient, "__init__", spy),
        patch.object(HarborClient, "list_repositories", return_value=[]),
    ):
        result = CliRunner().invoke(
            harbor,
            [
                "--url",
                "https://r",
                "--username",
                "admin",
                "--openbao-profile",
                "internal",
                "--openbao-path",
                "app/registry",
                "--password-field",
                "admin_password",
                "--openbao-token-stdin",
                "repos",
                "apps",
            ],
            input="bao-token\n",
        )
    assert result.exit_code == 0, result.output
    assert built["args"] == ("https://r", "admin", "x")
    assert seen[0] == ("internal", "bao-token")


def test_cli_rejects_two_stdin_sources() -> None:
    result = CliRunner().invoke(
        harbor, ["--password-stdin", "--openbao-token-stdin", "projects"]
    )
    assert result.exit_code != 0
    assert "only one" in result.output


def test_cli_robots_never_prints_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("granny.credentials.get_secret", lambda _name: None)
    robots = [
        {"name": "robot$ci", "level": "project", "expires_at": -1, "secret": "leak"}
    ]
    with patch.object(HarborClient, "list_robots", return_value=robots):
        result = CliRunner().invoke(harbor, ["--url", "https://r", "robots", "--json"])
    assert result.exit_code == 0, result.output
    assert "leak" not in result.output
    assert "robot$ci" in result.output
