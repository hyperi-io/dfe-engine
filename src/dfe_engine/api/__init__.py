"""DFE Engine API -- FastAPI application.

Usage::

    from dfe_engine.api import create_app
    app = create_app()

Or via the daemon entry point (uses scalo ServiceApp framework)::

    dfe-engine run          # start the API server
    dfe-engine version      # show version
    dfe-engine config-check # validate settings

``dfe-engine`` is the pure daemon dfe-infra runs in a k8s pod. It carries
only the scalo base subcommands (run / version / config-check). The
operator-facing offline commands (auth, gitops, governed-ops, sampler,
ch-cloud) live on the separate ``dfe`` CLI, not here.

The other console scripts on the engine image are plain Typer apps, so they call
:func:`init_scalo_logger` to get the logger ServiceApp gives the daemon.
"""

import logging
import os

from scalo.cli import CommonArgs
from scalo.config import get_config

from dfe_engine.api.app import create_app

# scalo reads its knobs and cascade keys as DFE_ENGINE_API_<KEY>, so every process on the image uses this.
ENV_PREFIX = "DFE_ENGINE_API"

# Each writes every request URL whole at INFO, and a directory lookup's URL carries the user's login.
HTTP_CLIENT_LOGGERS = ("httpx2", "httpcore2")


def cap_http_client_loggers() -> None:
    """Raise the HTTP client loggers to WARNING, leaving one already set higher alone.

    scalo's ``setup()`` caps neither, and Authlib's OIDC client sends with httpx2 too.
    """
    for name in HTTP_CLIENT_LOGGERS:
        library_logger = logging.getLogger(name)
        if library_logger.level < logging.WARNING:
            library_logger.setLevel(logging.WARNING)


def init_scalo_logger(service_name: str, *, otel_tracing: bool) -> None:
    """Install scalo's logger sinks for a console script that does not run on ServiceApp.

    The ``dfe-engine`` daemon gets this from ServiceApp's ``run``. A plain Typer app
    does not, so without this call every line goes through loguru's bare default
    handler: no scalo format, no secret scrubbing, no keyword fields. ``./.env``
    loads first, as ``ServiceApp.cli()`` loads it. Then ``LOG_LEVEL`` and
    ``LOG_FORMAT`` fill the slots the daemon's flags read them into, and the config
    cascade loads under the daemon's prefix.

    Args:
        service_name: ``service.name`` on exported spans.
        otel_tracing: Compose OTLP span export in. False for a one-shot command,
            which exits before an export interval elapses.

    Raises:
        scalo.cli.error.ConfigError: If the config cascade cannot be loaded.
        scalo.cli.error.LoggerError: If the logger cannot be initialised.
    """
    # Before the global prefix is set, so a bare DOTENV_CASCADE adds ~/.env as it does for the daemon.
    get_config(env_prefix=ENV_PREFIX)
    args = CommonArgs(
        log_level=os.environ.get("LOG_LEVEL"),
        log_format=os.environ.get("LOG_FORMAT"),
    )
    config = args.load_config(ENV_PREFIX)
    args.init_logger(config=config, service_name=service_name, otel_tracing=otel_tracing)
    cap_http_client_loggers()


class _DfeEngineApp:
    """Entry point adapter using scalo ServiceApp framework."""

    def _make_app(self):
        from scalo.cli import ServiceApp, VersionInfo

        class DfeEngineApp(ServiceApp):
            name = "dfe-engine"
            # Read by scalo's ServiceApp to load the config cascade, so vulture sees no reader.
            env_prefix = ENV_PREFIX  # noqa: V107
            # The API lifespan marks the engine ready once bootstrap finishes.
            manual_readiness = True  # noqa: V107

            # Called by scalo's ServiceApp for version and run, so vulture sees no caller.
            def version_info(self) -> VersionInfo:  # noqa: V105
                from dfe_engine import __version__

                return VersionInfo(self.name, __version__)

            # Called by scalo's ServiceApp when generate-artefacts runs, so vulture sees no caller.
            def deployment_contract(self):  # noqa: V105
                from dfe_engine.deployment_contract import engine_deployment_contract

                return engine_deployment_contract()

            # Called by scalo's ServiceApp as it builds the CLI, so vulture sees no caller.
            def register_commands(self, app) -> None:  # noqa: V105
                # Pure daemon: no offline command registrations. The
                # operator-facing commands (auth/gitops/governed-ops/
                # sampler/ch-cloud) live on the separate `dfe` CLI. The
                # daemon keeps only scalo's base run/version/config-check.
                from dfe_engine.api.settings_check import CONFIG_CHECK_HELP

                for command in app.registered_commands:
                    if command.name == "config-check":
                        # Read by Typer as it builds the command.
                        command.help = CONFIG_CHECK_HELP  # noqa: V101

            # Called by scalo's ServiceApp for config-check and run, so vulture sees no caller.
            def check_config(self, config) -> None:  # noqa: V105
                from dfe_engine.api.settings_check import check_settings
                from dfe_engine.settings import load_settings

                check_settings(load_settings())

            # Abstract on scalo's ServiceApp, which calls run_service_async instead.
            def run_service(self, config) -> None:  # noqa: V105
                pass

            # Called by scalo's ServiceApp when run starts the service, so vulture sees no caller.
            async def run_service_async(self, config) -> None:  # noqa: V105
                from dfe_engine.api.server import DaemonServer, exit_on_sigterm, server_config
                from dfe_engine.settings import load_settings

                # ServiceApp's logger init has run by now and left httpx2 uncapped.
                cap_http_client_loggers()
                settings = load_settings()
                # Share ServiceApp's OWN HealthManager -- the instance scalo's
                # observability server serves on 9090 /readyz. Without this the
                # lifespan sets ready on a DIFFERENT manager and the probe reads
                # an always-unready one. Its metrics manager, the one served on
                # 9090 /metrics, carries the engine's own counters for the same
                # reason.
                app = create_app(
                    settings=settings,
                    health_manager=self.health(),
                    metrics_manager=self._metrics,
                )
                server = DaemonServer(
                    server_config(
                        app,
                        host=settings.api.host,
                        port=settings.api.port,
                        tls=settings.api.tls,
                        metrics=self._metrics,
                    )
                )
                exit_on_sigterm()
                await server.serve()

        return DfeEngineApp()


def run_dev_server() -> None:
    """Entry point for the ``dfe-engine`` console script.

    Delegates to scalo ServiceApp CLI framework which provides:
    ``run``, ``version``, and ``config-check`` subcommands plus
    common flags (--config, --log-level, --verbose, --quiet).
    """
    _DfeEngineApp()._make_app().cli()


__all__ = [
    "ENV_PREFIX",
    "cap_http_client_loggers",
    "create_app",
    "init_scalo_logger",
    "run_dev_server",
]
