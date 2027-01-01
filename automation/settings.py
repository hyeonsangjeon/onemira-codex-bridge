"""Non-secret user configuration. No user state is created on import."""

import json
import os
import re
import stat
import sys
from pathlib import Path
from uuid import UUID

CHECKOUT = Path(__file__).resolve().parents[1]
HOME = Path.home()
CONFIG = HOME / ".config/onemira-codex-bridge/config.json"
STATE = HOME / "Library/Application Support/OneMira-Codex-Bridge"
DEFAULTS = json.loads((CHECKOUT / "config.example.json").read_text())
if CONFIG.is_file():
    try:
        values = json.loads(CONFIG.read_text())
    except ValueError:
        raise SystemExit("Invalid JSON in the bridge configuration.") from None
else:
    values = {}


def path(name):
    return Path(values.get("paths", {}).get(name, DEFAULTS["paths"][name])).expanduser()


THREAD = values.get("thread_id", "")
LANGUAGE = values.get("summary_language", "English")
WORKSPACE = Path(values.get("workspace", DEFAULTS["workspace"])).expanduser().resolve()
CLI, MIRA, AZ = path("codex"), path("mira"), path("az")
WHISPER_CLI, WHISPER_MODEL = path("whisper_cli"), path("whisper_model")
MODE = values.get("stt")
AZURE = values.get("azure", {})
AZURE_HOST = AZURE.get("host", "")
AZURE_DEPLOYMENT = AZURE.get("deployment", "gpt-transcribe")


def validate():
    if not (3, 9) <= sys.version_info[:2] < (3, 13):
        raise ValueError("Use Python 3.9 through 3.12 with audioop.")
    if not CONFIG.is_file() or CONFIG.is_symlink():
        raise ValueError(
            "Copy config.example.json to ~/.config/onemira-codex-bridge/config.json first."
        )
    info = CONFIG.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("The configuration must belong to this user and have mode 600.")
    if MODE not in ("local", "azure"):
        raise ValueError("Set stt to local or azure.")
    if not Path(values.get("workspace", "")).expanduser().is_absolute() or not WORKSPACE.is_dir():
        raise ValueError("Create the configured absolute Codex workspace first.")
    if (
        WORKSPACE.is_relative_to(CHECKOUT)
        or WORKSPACE.is_relative_to(HOME / ".onemira")
        or WORKSPACE == HOME
    ):
        raise ValueError(
            "Use a dedicated notes directory outside the repository and the OneMira library."
        )
    if not re.fullmatch(r"[A-Za-z][A-Za-z -]{0,39}", LANGUAGE):
        raise ValueError("Use a language name such as English or Korean.")
    ids = [THREAD]
    if MODE == "azure":
        ids.extend([AZURE.get("subscription", ""), AZURE.get("tenant", "")])
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.openai\.azure\.com", AZURE_HOST):
            raise ValueError(
                "Use your Azure OpenAI resource hostname without a URL scheme or path."
            )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", AZURE_DEPLOYMENT):
            raise ValueError("Invalid deployment name.")
    for value in ids:
        try:
            if str(UUID(value)) != value.lower():
                raise ValueError()
        except (ValueError, AttributeError, TypeError):
            raise ValueError("Replace placeholder IDs with valid UUIDs.") from None
    for binary in [CLI, MIRA, AZ] if MODE == "azure" else [CLI]:
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("Check the executable path for " + binary.name)
    if not all(p.is_absolute() for p in (WHISPER_CLI, WHISPER_MODEL)):
        raise ValueError("Use absolute paths for Whisper.")


def routing():
    """Pin the workspace and Azure destination to the original installation."""
    return dict(
        workspace=str(WORKSPACE),
        thread=THREAD,
        stt=MODE,
        host=AZURE_HOST if MODE == "azure" else None,
        deployment=AZURE_DEPLOYMENT if MODE == "azure" else None,
        tenant=AZURE.get("tenant") if MODE == "azure" else None,
        subscription=AZURE.get("subscription") if MODE == "azure" else None,
    )
