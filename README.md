# OneMira Codex Bridge

Record a meeting on a OneMira C1. When the Mac finishes syncing, the bridge keeps the original recording and transcript, adds a second transcript from Azure GPT Transcribe, and saves meeting notes in a dedicated Codex conversation.

This is an independent macOS project. It runs after recording ends. OneMira continues to handle live captions.

```mermaid
flowchart TD
    A[C1 recording ends] --> B[OneMira finishes syncing]
    B --> C[Original recording and live transcript stay in OneMira]
    B --> D[Mac aligns microphone and system audio]
    D --> E[Azure GPT Transcribe]
    E --> F[Timestamped text file]
    F --> G[Separate OneMira transcript]
    F --> H[Dedicated Codex thread]
    H --> I[Markdown meeting notes]
    G -. optional lookup .-> J[Codex via OneMira MCP]
```

## What you get

| Where | Result |
| --- | --- |
| OneMira Desktop | The original session and a second entry named **Azure GPT Transcribe · YYYY-MM-DD HH:MM:SS** |
| Notes workspace | A text file under `Transcripts/` and a matching Markdown file under `Summaries/` |
| Codex | Key points, decisions, action items and open questions in one existing conversation |
| Optional OneMira MCP | Search and read the imported transcript from a compatible Codex session |

The second entry contains text. Play audio and check speaker labels in the original. Timestamps on the Azure copy mark processing windows of up to 220 seconds. They are approximate references for finding a passage.

## Before you install

**Azure mode sends new C1 audio to your Azure OpenAI resource, including any captured computer audio and other speakers. Both modes send transcript text to Codex.** Use recordings you have permission to process. Azure and Codex usage can incur charges. Nothing starts when you clone the repository.

- **Azure mode** uses Microsoft Entra ID through Azure CLI. The bridge does not need an API key. You need an existing transcription deployment.
- **Local STT mode** uses local Whisper or the original OneMira transcript. It skips Azure and the second OneMira entry. Codex still processes the text online.

The bridge targets one Mac, one C1 and one local Codex thread. It ignores recordings already present at setup, imported sessions and other devices. It does not switch the live transcription provider or edit the original OneMira session.

## Quick start

1. Complete one C1 recording in OneMira Desktop so the bridge can identify your device.
2. Create a private folder for notes and start a dedicated local Codex conversation in that folder.
3. Copy the sample configuration outside this checkout and follow the [setup guide](docs/setup.md) to fill in your own settings.
4. Run the preflight check. Install the two per-user launch agents only when the selected data flow is right for you.

```sh
mkdir -p "$HOME/OneMiraNotes" "$HOME/.config/onemira-codex-bridge"
cp -n config.example.json "$HOME/.config/onemira-codex-bridge/config.json"
chmod 600 "$HOME/.config/onemira-codex-bridge/config.json"
# Edit the private configuration first.
/usr/bin/python3 -IB automation/install.py check
/usr/bin/python3 -IB automation/install.py install
```

After installation, make a short non-sensitive recording. The agent checks every 20 seconds and waits for two stable observations. Long recordings take additional time. See [operation, recovery and removal](docs/operations.md).

## How it handles bilingual meetings

The bridge uses the local transcript to estimate the language of each audio window. It sends a language code when Korean or English clearly dominates. Mixed passages use automatic detection. An empty Azure response for a window with recognized words stops the job for review. It never inserts the local text under the Azure label.

## Tests

Run the offline suite from the repository root. It uses temporary directories, synthetic inputs and mocked cloud calls. It does not submit audio or create a Codex turn.

```sh
/usr/bin/python3 -IB -m unittest discover -s automation -p 'test*.py'
```

A separate opt-in test uses macOS speech synthesis and a local Whisper model. See [verification](docs/operations.md#verification).

## Compatibility

The original workflow was tested with OneMira Desktop 1.0.64 on a Mac and a 68-minute, two-track recording. It produced one additional session, and the MCP readback matched all 20 transcript windows. This checks transport and import integrity. Recognition accuracy varies by recording.

The implementation reads internal OneMira and Codex metadata in read-only mode. App updates can change those schemas. Check the setup guide for the expected versions and paths. No recordings, transcripts, credentials or user configuration are distributed here.
