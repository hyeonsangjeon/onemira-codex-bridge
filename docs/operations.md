# Operating the bridge

## Normal use

Leave the Mac signed in and awake. Use the C1 button as usual. The worker starts after OneMira has synced the recording, finalized a nonempty transcript and stopped changing its files. The user login agent opens OneMira. If you quit the app, reopen it to sync new recordings.

```sh
/usr/bin/python3 -IB automation/worker.py status
```

Each row contains a job ID, filename stem, state, optional error code, engine and last update. Completion requires a text file and a Markdown summary. Azure jobs also require a receipt for a second OneMira session.

| State | What to check |
| --- | --- |
| `settling` | The worker is waiting for two matching snapshots of the recording. |
| `transcribing` | Audio is being processed. Azure jobs keep a private per-window cache. |
| `importing` | The worker validates the structured transcript before applying it with the OneMira CLI. |
| `summarizing` | The worker resumes the dedicated thread. Long transcripts can take multiple turns. |
| `complete` | Repeated polls skip this job. |
| `retry` | A temporary issue interrupted the job. Delays increase up to 30 minutes. |
| `review` | Processing stopped to protect existing data or avoid a duplicate. Check the reason before intervening. |

## Verification

For a new installation, record a short synthetic example with a clear decision and an unresolved question. Check that the original still plays, the Azure entry has its own title, and the Markdown summary contains the four expected headings. With MCP configured, substitute the job ID shown by `status` below.

```sh
/usr/bin/python3 -IB automation/verify_mcp.py YOUR_JOB_ID
```

The verifier checks the local file digest, session receipt and all transcript windows in order. It ignores spacing, punctuation and case when comparing text. It prints counts without displaying the meeting.

For the optional local speech test, install the Yuna and Samantha voices, the Whisper CLI and the model from your configuration. This test uses generated speech.

```sh
ONEMIRA_TEST_WHISPER=1 /usr/bin/python3 -IB -m unittest discover -s automation -p 'test*.py'
```

## Pause and resume

```sh
/usr/bin/python3 -IB automation/worker.py pause
/usr/bin/python3 -IB automation/worker.py resume
```

Pause prevents new requests after the next checkpoint. It cannot recall in-flight requests. Recordings made while paused remain eligible after resume. If a meeting must stay off cloud services, do not record it with a device enrolled in this workflow.

## Recovery

Private state lives in `~/Library/Application Support/OneMira-Codex-Bridge/`. The jobs directory can contain incomplete transcripts and temporary summaries. Keep it private. Retain the receipts even after exporting notes.

- **Azure authentication**. Renew your Azure CLI login for the intended tenant, then run the preflight again. A token does not guarantee inference access.
- **Rate limits or interrupted uploads**. The bridge waits before trying again. A timed-out request may still incur usage charges. Cached windows are reused. Repeated uncertain uploads stop for review.
- **Import conflicts**. Find the matching title in OneMira and compare the import receipt. Avoid deleting job state or importing the same transcript manually while a job is pending.
- **Unexpected or missing text**. Check the source recording before accepting the transcript. The worker supports one continuous mono PCM16 track at 16 kHz per source. Unsupported layouts stop for review.
- **Busy or missing Codex session**. Finish the current turn, reopen the dedicated local conversation and verify that its workspace matches. The application database and event format are version-dependent.
- **Routing changed**. The worker pins the workspace, thread and Azure destination. Restore the original private configuration before resuming. For a fresh enrollment, uninstall the agents, archive the entire state directory securely, then install again. Existing recordings are excluded at enrollment.

## Removal

From the installed checkout, use the original interpreter. Allow any running job to finish first.

```sh
/usr/bin/python3 -IB automation/install.py uninstall
```

This removes the bridge's two matching launch agents. It preserves your notes, state, private configuration, OneMira sessions and Codex history. Reinstalling with retained state can process recordings made during the gap. If you added the optional MCP server solely for this project, remove it separately with `codex mcp remove mira`.
