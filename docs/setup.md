# Set up the bridge on macOS

## 1. Prepare a private workspace

Use Python 3.9–3.12 with the standard library `audioop` module. The example commands use the Apple command-line tools interpreter. Use the same interpreter for installation, verification and removal.

Install OneMira Desktop in `/Applications` and sync a completed C1 recording. The worker expects exactly one identifiable device in the local history. Check that the CLI supports structured imports.

```sh
/usr/bin/python3 --version
"$HOME/.local/bin/mira" session import transcript --help
mkdir -p "$HOME/OneMiraNotes"
```

Choose a folder outside the checkout, the OneMira library and any automatically shared cloud directory. Open that folder as a local Codex project, create a dedicated conversation and send a short setup message. Keep that conversation unarchived.

Use its thread UUID for `thread_id`. If your app does not show it, this local query lists only thread identifiers associated with the example folder.

```sh
/usr/bin/python3 -IB - <<'PY'
from pathlib import Path
import sqlite3
home = Path.home()
db = home / ".codex/state_5.sqlite"
with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as con:
    for row in con.execute("SELECT id FROM threads WHERE archived=0 AND cwd=?",
                           (str((home / "OneMiraNotes").resolve()),)):
        print(row[0])
PY
```

If several IDs appear, verify which one belongs to your dedicated conversation before enabling summaries. Use the Codex executable that owns that local session database. Its CLI must support `exec resume`, `--ignore-user-config`, read-only execution and the feature flags in [summary.py](../automation/summary.py).

## 2. Choose a transcription mode

Follow the [README](../README.md#quick-start) to copy `config.example.json`. Edit the private file at `~/.config/onemira-codex-bridge/config.json`. Use absolute paths or paths starting with `~/`. Keep the file readable only by your account.

| Field | Value |
| --- | --- |
| `workspace` | Existing private notes folder matching the Codex thread's working directory |
| `thread_id` | UUID of the dedicated local conversation |
| `summary_language` | Language name in English, such as English or Korean. Section headings stay in English. |
| `stt` | `azure` or `local` |
| `azure.host` | Your Azure OpenAI hostname, without scheme, path or query |
| `azure.deployment` | Deployment name for the audio transcription model |
| `azure.subscription`, `azure.tenant` | Subscription and directory UUIDs for the intended Azure account |
| `paths` | Executables and local model paths on this Mac |

For Azure, sign in to the correct account using Azure CLI. Check the selected resource and confirm your account has inference access. Do not put an access token in the configuration.

```sh
az login --tenant YOUR_TENANT_ID
az account show --subscription YOUR_SUBSCRIPTION_ID --query '{name:name,state:state}'
```

The bridge calls the deployment-specific Azure OpenAI audio transcription endpoint using API version `2025-04-01-preview`. It accepts a single resource under `openai.azure.com`. It sends a short-lived bearer token to that resource over HTTPS and does not follow redirects. The preflight checks token acquisition. Only a successful recording test verifies inference access.

For local STT, set `stt` to `local`. The Azure fields are unused. Install a compatible `whisper-cli` and configure the Whisper Large v3 Turbo Q8 model path for microphone retranscription. The worker uses the native transcript when the local model is unavailable, a clip fails, or the system audio track is audible. It still sends transcript text to the configured Codex thread.

## 3. Start the background worker

```sh
/usr/bin/python3 -IB automation/install.py check
/usr/bin/python3 -IB automation/install.py install
/usr/bin/python3 -IB automation/worker.py status
```

The check reads local metadata and, in Azure mode, requests an Entra token. Installation records the current device, skips existing recordings, and enables the login and polling jobs. Keep the checkout at its installed path. The installer does not create an Azure resource, select a default subscription or install a second bridge over an existing deployment. Avoid running two workers against one device.

## 4. Optional MCP lookup

The automatic summary runs with tools restricted. MCP is for interactive searches in your other Codex conversations. Register the local server only if you want Codex to have access to OneMira's tools. The server also exposes editing and administrative tools.

```sh
codex mcp list
# If the server name mira is free, register it once.
codex mcp add mira -- "$HOME/.local/bin/mira" serve --mcp
codex mcp get mira
```

Use the same Codex installation and Mira executable configured above. Start a new conversation if the client has not refreshed its tool list. Ask it to find the most recent entry whose title begins with “Azure GPT Transcribe”. The bridge can also [verify the imported text](operations.md#verification) without printing meeting content.
