"""``granny harbor`` — read a Harbor container registry via its REST API.

Connection: ``--url`` / ``HARBOR_URL``; credentials from ``--username`` +
``--password-stdin``, ``HARBOR_USERNAME`` / ``HARBOR_PASSWORD``, or an OpenBao
KV secret through Locke (``--openbao-path``). ``--via-ssh HOST`` runs every
request as ``curl`` on an SSH bastion for registries that are only reachable
through one (requires Locke with ``locke.transport``).
"""

from __future__ import annotations

import json
import sys
from typing import Any

import click

from granny.harbor import HarborClient, HarborError, credentials_from_openbao


@click.group()
@click.option("--url", default=None, help="Harbor base URL (env HARBOR_URL)")
@click.option("--username", default=None, help="User or robot name (env HARBOR_USERNAME)")
@click.option(
    "--password-stdin",
    is_flag=True,
    default=False,
    help="Read the password or robot secret from the first line of stdin",
)
@click.option(
    "--via-ssh",
    default=None,
    metavar="HOST",
    help="Send requests from this SSH host by running curl there (env HARBOR_VIA_SSH)",
)
@click.option(
    "--ca-file",
    default=None,
    help="CA bundle (a path on the --via-ssh host when that is used; env HARBOR_CA_FILE)",
)
@click.option(
    "--openbao-path",
    default=None,
    help="Read credentials from this OpenBao KV path through Locke",
)
@click.option(
    "--openbao-profile",
    default=None,
    help="Locke OpenBao profile for --openbao-path (else LOCKE_OPENBAO_* env)",
)
@click.option(
    "--openbao-token-stdin",
    is_flag=True,
    default=False,
    help="Read the OpenBao token from the first line of stdin",
)
@click.option(
    "--username-field",
    default="username",
    show_default=True,
    help="Username field at --openbao-path (--username overrides it)",
)
@click.option(
    "--password-field",
    default=None,
    help="Password field at --openbao-path (default: first of password, token, secret)",
)
@click.pass_context
def harbor(
    ctx: click.Context,
    url: str | None,
    username: str | None,
    password_stdin: bool,
    via_ssh: str | None,
    ca_file: str | None,
    openbao_path: str | None,
    openbao_profile: str | None,
    openbao_token_stdin: bool,
    username_field: str,
    password_field: str | None,
) -> None:
    """Read a Harbor registry: projects, repositories, artifacts, robots."""
    if password_stdin and openbao_token_stdin:
        raise click.UsageError("use only one of --password-stdin and --openbao-token-stdin")
    if openbao_token_stdin and not openbao_path:
        raise click.UsageError("--openbao-token-stdin needs --openbao-path")
    ctx.obj = {
        "url": url,
        "username": username,
        "password_stdin": password_stdin,
        "via_ssh": via_ssh,
        "ca_file": ca_file,
        "openbao_path": openbao_path,
        "openbao_profile": openbao_profile,
        "openbao_token_stdin": openbao_token_stdin,
        "username_field": username_field,
        "password_field": password_field,
    }


def _stdin_line(what: str) -> str:
    value = sys.stdin.readline().strip()
    if not value:
        raise click.UsageError(f"{what} expected on stdin, got nothing")
    return value


def _client(ctx: click.Context) -> HarborClient:
    opts: dict[str, Any] = ctx.obj
    username = opts["username"]
    password = _stdin_line("password") if opts["password_stdin"] else None
    try:
        if opts["openbao_path"] and password is None:
            token = _stdin_line("OpenBao token") if opts["openbao_token_stdin"] else None
            bao_user, password = credentials_from_openbao(
                opts["openbao_path"],
                profile=opts["openbao_profile"],
                username_field=opts["username_field"],
                password_field=opts["password_field"],
                token=token,
            )
            username = username or bao_user
            if not username:
                raise HarborError(
                    0,
                    f"no '{opts['username_field']}' at {opts['openbao_path']}; "
                    "pass --username",
                )
        return HarborClient.from_environment(
            url=opts["url"],
            username=username,
            password=password,
            via_ssh=opts["via_ssh"],
            ca_file=opts["ca_file"],
        )
    except HarborError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:  # Locke errors (auth, missing secret, transport)
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


def _run(func: Any) -> Any:
    try:
        return func()
    except HarborError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


def _table(rows: list[list[str]], headers: list[str]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row)]
    click.echo("  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for row in rows:
        click.echo("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _size(num: Any) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


json_option = click.option(
    "--json", "as_json", is_flag=True, default=False, help="Print raw JSON"
)
limit_option = click.option(
    "--limit", type=int, default=None, help="Stop after this many items"
)


@harbor.command("health")
@json_option
@click.pass_context
def harbor_health(ctx: click.Context, as_json: bool) -> None:
    """Overall and per-component health."""
    client = _client(ctx)
    data = _run(client.health)
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    click.echo(f"status: {data.get('status', '?')}")
    _table(
        [[c.get("name", ""), c.get("status", "")] for c in data.get("components", [])],
        ["COMPONENT", "STATUS"],
    )
    if data.get("status") != "healthy":
        sys.exit(2)


@harbor.command("info")
@json_option
@click.pass_context
def harbor_info(ctx: click.Context, as_json: bool) -> None:
    """Version and registry settings (system info)."""
    client = _client(ctx)
    data = _run(client.system_info)
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    for key in ("harbor_version", "registry_url", "external_url", "auth_mode"):
        if key in data:
            click.echo(f"{key}: {data[key]}")


@harbor.command("projects")
@click.option("--name", default=None, help="Filter by (partial) project name")
@limit_option
@json_option
@click.pass_context
def harbor_projects(
    ctx: click.Context, name: str | None, limit: int | None, as_json: bool
) -> None:
    """List projects visible to the credentials."""
    client = _client(ctx)
    items = _run(lambda: client.list_projects(name, limit=limit))
    if as_json:
        click.echo(json.dumps(items, indent=2))
        return
    _table(
        [
            [
                p.get("name", ""),
                str(p.get("project_id", "")),
                "public" if (p.get("metadata") or {}).get("public") == "true" else "private",
                str(p.get("repo_count", "")),
            ]
            for p in items
        ],
        ["PROJECT", "ID", "ACCESS", "REPOS"],
    )


@harbor.command("repos")
@click.argument("project")
@limit_option
@json_option
@click.pass_context
def harbor_repos(
    ctx: click.Context, project: str, limit: int | None, as_json: bool
) -> None:
    """List repositories in PROJECT."""
    client = _client(ctx)
    items = _run(lambda: client.list_repositories(project, limit=limit))
    if as_json:
        click.echo(json.dumps(items, indent=2))
        return
    _table(
        [
            [
                r.get("name", ""),
                str(r.get("artifact_count", "")),
                str(r.get("pull_count", "")),
                str(r.get("update_time", ""))[:19],
            ]
            for r in items
        ],
        ["REPOSITORY", "ARTIFACTS", "PULLS", "UPDATED"],
    )


def _scan_summary(artifact: dict[str, Any]) -> str:
    overview = artifact.get("scan_overview") or {}
    for report in overview.values():
        severity = report.get("severity") or ""
        status = report.get("scan_status") or ""
        return severity or status
    return ""


@harbor.command("artifacts")
@click.argument("project")
@click.argument("repository")
@limit_option
@json_option
@click.pass_context
def harbor_artifacts(
    ctx: click.Context,
    project: str,
    repository: str,
    limit: int | None,
    as_json: bool,
) -> None:
    """List artifacts (tags, digests, scan status) of PROJECT/REPOSITORY.

    REPOSITORY is the name inside the project, e.g. ``api`` or ``team/api``.
    """
    client = _client(ctx)
    prefix = f"{project}/"
    if repository.startswith(prefix):
        repository = repository[len(prefix):]
    items = _run(lambda: client.list_artifacts(project, repository, limit=limit))
    if as_json:
        click.echo(json.dumps(items, indent=2))
        return
    _table(
        [
            [
                ",".join(t.get("name", "") for t in (a.get("tags") or [])) or "<none>",
                str(a.get("digest", ""))[:19],
                _size(a.get("size")),
                str(a.get("push_time", ""))[:19],
                _scan_summary(a),
            ]
            for a in items
        ],
        ["TAGS", "DIGEST", "SIZE", "PUSHED", "SCAN"],
    )


def _expiry(value: Any) -> str:
    if value in (-1, None, 0):
        return "never"
    try:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(int(value), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


@harbor.command("robots")
@click.option("--project", default=None, help="Only robots of this project")
@limit_option
@json_option
@click.pass_context
def harbor_robots(
    ctx: click.Context, project: str | None, limit: int | None, as_json: bool
) -> None:
    """List robot accounts (names and expiry; never secrets)."""
    client = _client(ctx)
    items = _run(lambda: client.list_robots(project, limit=limit))
    for item in items:
        item.pop("secret", None)
    if as_json:
        click.echo(json.dumps(items, indent=2))
        return
    _table(
        [
            [
                r.get("name", ""),
                r.get("level", ""),
                "disabled" if r.get("disable") else "enabled",
                _expiry(r.get("expires_at")),
            ]
            for r in items
        ],
        ["ROBOT", "LEVEL", "STATE", "EXPIRES_AT"],
    )
