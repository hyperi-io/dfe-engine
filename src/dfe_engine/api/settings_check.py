#  Project:      dfe-engine
#  File:         api/settings_check.py
#  Purpose:      Refuse settings the daemon can't start on, before anything binds or connects
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The start-up checks that need the settings and local files alone.

``dfe-engine config-check`` and ``dfe-engine run`` both make them, in the same words.
"""

from dfe_engine.api.middleware.forwarded_headers import TrustedProxies
from dfe_engine.api.server import api_ssl_context
from dfe_engine.auth.bootstrap import require_admin_password, require_hashable_passwords
from dfe_engine.bootstrap import pending_seed
from dfe_engine.fieldmap.registry import require_known_default_standard
from dfe_engine.settings import DFESettings, is_dev_posture

# One line a paragraph, because Typer keeps the line breaks inside one.
CONFIG_CHECK_HELP = (
    "Validate configuration and exit.\n\n"
    "Makes every check that 'run' makes from the settings and the files they name.\n\n"
    "Two checks stay with 'run'. With gitops on, the deploy repo says whether the local "
    "admin still needs a password. ClickHouse says whether a database in "
    "hunts.lookup_databases holds an organisation's rows."
)


def check_settings(settings: DFESettings) -> None:
    """Refuse settings the daemon can't start on, connecting to nothing.

    Args:
        settings: The loaded settings.

    Raises:
        ValueError: The trusted proxies, the default standard or the API's TLS files are
            unusable.
        DefaultCredentialsError: A configured password can't be used.
    """
    TrustedProxies.parse(settings.api.forwarded_allow_ips)
    require_known_default_standard(
        settings.fieldmap.default_standard,
        settings.fieldmap.fieldmaps_dir,
        seed=pending_seed(settings),
    )
    local = settings.auth.local
    require_hashable_passwords(local.admin_password, local.seed_accounts)
    # With a deploy repo the admin may be retired. A dev posture only warns, which start-up does.
    has_deploy_repo = settings.gitops.enabled and settings.gitops.local_path
    if not has_deploy_repo and not is_dev_posture(settings.env):
        require_admin_password(local.admin_password, settings.env)
    tls = settings.api.tls
    try:
        api_ssl_context(tls)
    except OSError as exc:
        # OpenSSL's own errors name no file.
        files = ", ".join(str(path) for path in (tls.cert_file, tls.key_file, *tls.ca_files))
        raise ValueError(f"api.tls can't load its files ({files}): {exc}") from exc
