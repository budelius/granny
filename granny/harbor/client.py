"""Read-only client for the Harbor v2.0 REST API.

Direct access uses ``requests`` (a granny core dependency). Registries on a
private network that is only reachable through an SSH bastion without TCP
forwarding work with ``via_ssh``: requests then run as ``curl`` on the bastion
through :class:`locke.transport.SshCurlTransport`, with credentials passed on
stdin, never on a command line. That path needs Locke with ``locke.transport``.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import requests

API_PREFIX = "/api/v2.0"
DEFAULT_PAGE_SIZE = 100
#: Field names tried, in order, for the password when reading from OpenBao.
PASSWORD_FIELDS = ("password", "token", "secret")


class HarborError(RuntimeError):
    """Non-2xx response or transport failure."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:400]}" if status else body)
        self.status = status
        self.body = body


def _repo_segment(repository: str) -> str:
    """Encode a repository name for a URL path.

    Harbor expects nested repository names (``team/app``) double-encoded:
    ``team%252Fapp``.
    """
    return quote(quote(repository, safe=""), safe="")


class HarborClient:
    """Read-only Harbor client.

    ``username``/``password`` may be a user or a robot account (``robot$…``);
    both are optional because some endpoints (health, public projects) allow
    anonymous access.
    """

    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        *,
        via_ssh: str | None = None,
        ca_file: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not base_url:
            raise HarborError(0, "Harbor URL is not set (--url or HARBOR_URL)")
        if "://" not in base_url:
            base_url = f"https://{base_url}"
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.via_ssh = via_ssh
        self._headers = {"Accept": "application/json"}
        if username and password:
            raw = f"{username}:{password}".encode()
            self._headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        self._verified = False
        self._transport: Any = None
        self._session: requests.Session | None = None
        if via_ssh:
            try:
                from locke.transport import SshCurlTransport
            except ImportError as exc:  # pragma: no cover - depends on install
                raise HarborError(
                    0,
                    "--via-ssh needs Locke with locke.transport "
                    "(pip install 'locke @ git+https://github.com/budelius/locke.git"
                    "#subdirectory=python')",
                ) from exc
            self._transport = SshCurlTransport(host=via_ssh, ca_file=ca_file)
        else:
            self._session = requests.Session()
            if ca_file:
                self._session.verify = ca_file

    @classmethod
    def from_environment(
        cls,
        *,
        url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        via_ssh: str | None = None,
        ca_file: str | None = None,
    ) -> HarborClient:
        """Build a client; explicit arguments win over the environment.

        Environment: ``HARBOR_URL``, ``HARBOR_USERNAME``, ``HARBOR_PASSWORD``
        (also resolved through granny's credential chain), ``HARBOR_VIA_SSH``
        and ``HARBOR_CA_FILE``.
        """
        from granny.credentials import get_secret

        return cls(
            url or os.environ.get("HARBOR_URL", ""),
            username or os.environ.get("HARBOR_USERNAME") or None,
            password or get_secret("HARBOR_PASSWORD") or None,
            via_ssh=via_ssh or os.environ.get("HARBOR_VIA_SSH") or None,
            ca_file=ca_file or os.environ.get("HARBOR_CA_FILE") or None,
        )

    # ── HTTP plumbing ────────────────────────────────────────────────────

    def request(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        """Send one request below ``/api/v2.0`` and return the decoded JSON.

        With credentials, they are checked once first: some Harbor setups
        answer rejected Basic credentials as an anonymous request, which
        would silently show only public projects.
        """
        if path != "/health":
            self.verify_credentials()
        return self._send(method, path, params)

    def verify_credentials(self) -> None:
        """Raise :class:`HarborError` if the given credentials are rejected.

        ``GET /users/current`` returns 200 for a user, 412 for a robot account
        (no "current user"), and 401 for rejected credentials.
        """
        if self._verified or "Authorization" not in self._headers:
            return
        try:
            self._send("GET", "/users/current")
        except HarborError as exc:
            if exc.status == 412:
                pass
            elif exc.status == 401:
                raise HarborError(401, "Harbor rejected the credentials") from exc
            else:
                raise
        self._verified = True

    def _send(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        url = f"{self.base_url}{API_PREFIX}{path}"
        params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        if self._transport is not None:
            try:
                response = self._transport.request(
                    method,
                    url,
                    headers=self._headers,
                    params=params,
                    timeout=self.timeout,
                )
            except Exception as exc:  # locke.transport.TransportError and friends
                raise HarborError(0, str(exc)) from exc
            status, text = response.status_code, response.text
        else:
            assert self._session is not None
            try:
                response = self._session.request(
                    method,
                    url,
                    headers=self._headers,
                    params=params,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise HarborError(0, str(exc)) from exc
            status, text = response.status_code, response.text
        if status >= 400:
            raise HarborError(status, text)
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError as exc:
            raise HarborError(status, f"invalid JSON from {path}") from exc

    def _paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        limit: int | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> Iterator[dict[str, Any]]:
        """Yield items page by page until a short page (or ``limit``)."""
        page = 1
        yielded = 0
        while True:
            batch = self.request(
                "GET", path, {**(params or {}), "page": page, "page_size": page_size}
            )
            batch = batch or []
            for item in batch:
                yield item
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            if len(batch) < page_size:
                return
            page += 1

    # ── API ──────────────────────────────────────────────────────────────

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health") or {}

    def system_info(self) -> dict[str, Any]:
        return self.request("GET", "/systeminfo") or {}

    def list_projects(
        self, name: str | None = None, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return list(self._paginate("/projects", {"name": name}, limit=limit))

    def list_repositories(
        self, project: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        path = f"/projects/{quote(project, safe='')}/repositories"
        return list(self._paginate(path, limit=limit))

    def list_artifacts(
        self, project: str, repository: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        path = (
            f"/projects/{quote(project, safe='')}/repositories/"
            f"{_repo_segment(repository)}/artifacts"
        )
        return list(
            self._paginate(
                path,
                {"with_tag": "true", "with_scan_overview": "true"},
                limit=limit,
            )
        )

    def list_robots(
        self, project: str | None = None, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if project:
            info = self.request("GET", f"/projects/{quote(project, safe='')}")
            params["q"] = f"Level=project,ProjectID={info['project_id']}"
        return list(self._paginate("/robots", params, limit=limit))


def credentials_from_openbao(
    path: str,
    *,
    profile: str | None = None,
    username_field: str = "username",
    password_field: str | None = None,
    token: str | None = None,
) -> tuple[str | None, str]:
    """Read Harbor credentials from an OpenBao KV secret through Locke.

    ``profile`` is a Locke OpenBao profile (``[openbao_profiles.<name>]``);
    without one, Locke's ``LOCKE_OPENBAO_*`` environment is used. The password
    field defaults to the first of :data:`PASSWORD_FIELDS` present.
    """
    try:
        from locke.openbao import OpenBaoClient
    except ImportError as exc:  # pragma: no cover - depends on install
        raise HarborError(0, "--openbao-path needs Locke installed") from exc

    if profile:
        client = OpenBaoClient.from_profile(profile, token=token)
    else:
        if token:
            os.environ["LOCKE_OPENBAO_TOKEN"] = token
        client = OpenBaoClient.connect()
    data = client.read_data(path)
    fields = [password_field] if password_field else list(PASSWORD_FIELDS)
    for name in fields:
        if data.get(name):
            return (str(data[username_field]) if data.get(username_field) else None), str(
                data[name]
            )
    available = ", ".join(sorted(data)) or "none"
    raise HarborError(
        0, f"no password field ({', '.join(fields)}) at {path} (fields: {available})"
    )
