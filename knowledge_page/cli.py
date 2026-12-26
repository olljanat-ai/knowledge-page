import ipaddress
import logging
from typing import Annotated

import typer

from . import config as settings
from . import store, users

app = typer.Typer(no_args_is_help=True, help="Self-hosted second brain.", pretty_exceptions_enable=False)
user_app = typer.Typer(no_args_is_help=True, help="Manage team logins.")
app.add_typer(user_app, name="user")
key_app = typer.Typer(no_args_is_help=True, help="Manage the API keys of kp mcp-http.")
app.add_typer(key_app, name="key")
log = logging.getLogger("knowledge_page")


def fail(message: object) -> typer.Exit:
    typer.echo(f"Error: {message}", err=True)
    return typer.Exit(1)


def load() -> settings.Config:
    try:
        return settings.load()
    except (OSError, ValueError) as error:
        raise fail(error)


def database(config: settings.Config):
    return store.connect(config.data / "knowledge.db")


@app.callback()
def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    logging.getLogger("instructor").setLevel(logging.CRITICAL)  # we log the same errors once


@app.command()
def sync(
    limit: Annotated[int | None, typer.Option(min=0, help="Analyse at most this many documents.")] = None,
) -> None:
    """Read new data, then embed and analyse it."""
    from . import knowledge, pipeline, privacy
    from .llm import Client

    config = load()
    db = database(config)
    ok = True
    strip_for = config.me if config.strip_personal_data else None
    if strip_for == [] and any(source.type in ("email", "teams") for source in config.source):
        log.warning("Set me = [...] in the config: until then, every message counts as written by others")
    if privacy.setting_changed(db, config.strip_personal_data, config.me):
        log.info("The personal data settings have changed: everything is read again")
    for source in config.source:
        name = f"{source.type} {source.path or source.space}"
        try:
            changed = pipeline.ingest_source(db, source, config.teams_cache, strip_for)
            log.info("%s: %d new or changed", name, changed)
        except Exception as error:
            log.error("%s: %s", name, error)
            ok = False
    if config.strip_personal_data:
        knowledge.prune_people(db)
        if left := privacy.left_behind(db):
            log.warning("%d messages still have names: their source is gone. Remove them with kp forget", left)
    llm = Client(config.llm)
    try:
        pipeline.embed_pending(db, llm)
    except Exception as error:
        log.error("Embedding stopped: %s", error)
        ok = False
    try:
        pipeline.analyse_pending(db, llm, config, limit)
        pipeline.embed_pending(db, llm)  # messages that the analysis took names out of
    except Exception as error:
        log.error("%s", error)
        ok = False
    if not ok:
        raise typer.Exit(1)


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    allow_anonymous: Annotated[
        bool,
        typer.Option(envvar="KP_ALLOW_ANONYMOUS", help="Serve other machines without a login."),
    ] = False,
) -> None:
    """Start the web page."""
    import uvicorn

    from .web import create_app

    config = load()
    if not (allow_anonymous or config.microsoft or is_loopback(host) or users.exist(database(config))):
        raise fail("Add a user first (kp user add), or everyone on the network can read your data")
    uvicorn.run(create_app(config), host=host, port=port)


@app.command()
def mcp(
    space: Annotated[
        list[str] | None, typer.Option(help="Show only this space, or add manager for sensitive topics. Repeat for more. Default: all spaces.")
    ] = None,
) -> None:
    """Serve AI tools on this machine, read-only, over standard input and output (MCP)."""
    from .mcp_server import create_server

    create_server(load(), (lambda _: space) if space else store.spaces).run("stdio")


@app.command()
def mcp_http(host: str = "127.0.0.1", port: int = 8001) -> None:
    """Serve MCP over HTTP with API keys, to try a cloud agent through a tunnel."""
    import uvicorn

    from . import api_keys

    config = load()
    if config.microsoft:
        raise fail("This server uses Microsoft sign-in: kp serve has MCP at /mcp")
    uvicorn.run(api_keys.create_app(config), host=host, port=port)


@app.command()
def teams_login() -> None:
    """Sign in to Microsoft Teams, so that sync can read your chats."""
    from .teams import Session

    config = load()
    source = next((source for source in config.source if source.type == "teams"), None)
    if source is None:
        raise fail("The config has no source of type teams")
    try:
        typer.echo(f"Signed in as {Session(source, config.teams_cache).login(typer.echo)}")
    except (RuntimeError, ValueError) as error:
        raise fail(error)


@app.command()
def forget(uri_prefix: str, space: Annotated[str | None, typer.Option()] = None) -> None:
    """Delete documents by the start of their URI. Remove their source from the config first."""
    if not uri_prefix:
        raise fail("The URI prefix is empty")
    typer.echo(f"Deleted {store.forget(database(load()), uri_prefix, space)} documents")


@user_app.command("add")
def user_add(
    name: str,
    space: Annotated[list[str], typer.Option(help="A space the user may see, or manager for sensitive topics. Repeat for more.")],
    password: Annotated[str, typer.Option(prompt=True, confirmation_prompt=True, hide_input=True)],
) -> None:
    """Add a user, or change the password and spaces of an existing one."""
    if not name or ":" in name:
        raise fail("The name must not be empty or contain a colon")
    if len(password) < 12:
        raise fail("The password must have at least 12 characters")
    config = load()
    if config.microsoft:
        raise fail("This server uses Microsoft sign-in: assign the app roles in Entra instead")
    users.save(database(config), name, password, space)
    typer.echo(f"{name} can log in and sees: {', '.join(space)}")


@user_app.command("remove")
def user_remove(name: str) -> None:
    """Remove a user."""
    try:
        users.remove(database(load()), name)
    except ValueError as error:
        raise fail(error)


@key_app.command("add")
def key_add(
    name: str,
    space: Annotated[list[str], typer.Option(help="A space the key opens, or manager for sensitive topics. Repeat for more.")],
) -> None:
    """Create an API key, or replace the one with this name. It is shown once."""
    from . import api_keys

    typer.echo(api_keys.add(database(load()), name, space))


@key_app.command("remove")
def key_remove(name: str) -> None:
    """Remove an API key. It stops working at once."""
    from . import api_keys

    if not api_keys.remove(database(load()), name):
        raise fail(f"No key {name}")
