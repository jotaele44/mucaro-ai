# Mucaro AI

Local-first prototype for a custom LLM workflow with file ingestion, source lineage, cited retrieval, mock/Claude model routing, and a Planning-to-Execution Gate.

## Quick start

**Double-click `Mucaro AI Setup.app` (macOS) or `Mucaro AI.exe` (Windows) in this checkout.** It runs
setup quietly and opens Mucaro in its own native window. Keep it next to `pyproject.toml`; move
the whole folder together. No Terminal, console or browser opens. `Mucaro AI.command` and
`Mucaro AI.cmd` are legacy console launchers. On Windows the window needs the Microsoft Edge
WebView2 Runtime, which Windows 11 and current Windows 10 include.

The first double-click downloads private, checksum-verified copies of Python 3.12 and Node.js
into this folder (about 200 MB to download, about 700 MB on disk, 2-5 minutes on a typical
connection), installs everything, builds
the interface, loads two sample documents, and starts the app. Setup output is saved in
`.mucaro-runtime/logs/` and failures appear in a dialog. Nothing
needs to be installed beforehand and nothing is written outside the project folder. Later
double-clicks reuse completed setup steps and can work offline. Close the native window to stop
the backend it started. API calls and remote fetches still require internet access.

The release target is macOS 14+ on Apple silicon; that is the only platform release builds are
made and certified for (`docs/RELEASE_SCOPE_2026-09-29.md`). This source setup also runs on macOS
13+ on Intel, Windows 10/11 x64, Windows 11 on ARM (through x64 emulation; not yet run on ARM
hardware), and Linux x86_64 (run `./"Mucaro AI.command"` from a terminal); there are no packaged or
signed release builds for those. See `docs/ONE_CLICK_SETUP.md` for what the setup does, its error
codes, and how to remove it.

Settings go in `.env` (created from `.env.example` on first run). The launcher reads it at
startup; variables already exported in your shell take precedence. If the UI shows **Backend not
reachable**, double-click the launcher again and press **Retry**.

See `docs/FIRST_RUN.md` for step-by-step startup and error recovery, and
`docs/UX_SETUP_IOS_AUDIT.md` for the usability, setup, and mobile Safari audit.

To use Mucaro from a phone on the same Wi-Fi or VPN, see `docs/PHONE_ACCESS.md`. It is off by
default and needs an access token.

### Runtime independence target

The release target is stricter than "offline after setup": a prepared platform package should
install and launch with the public network disabled, without requiring host Python, Node, Git,
package managers, compilers, containers, GitHub, or another hosted service for the declared
offline core. Explicit remote model APIs and governed web fetch/search/render remain network
capabilities by design. See `docs/RUNTIME_INDEPENDENCE.md` and
`_architecture/runtime_independence_v1.json`.

The current source one-click path still needs internet on first setup. Do not treat it as an
offline-installable release artifact.

### Developer setup (manual)

Requirements: Python 3.11-3.13 and Node 20+ already installed.

```bash
cd mucaro-ai
bash scripts/bootstrap_macos.sh        # macOS/Linux
# .\scripts\bootstrap_windows.ps1      # Windows PowerShell
source .venv/bin/activate
python scripts/launch_app.py           # or: make start
```

Expected bootstrap markers: `PREFLIGHT_OK`, `RELEASE_CHECK_OK`, `BOOTSTRAP_OK`. The bootstrap and
the double-click setup share `.venv`; the double-click setup rebuilds it on its private Python
3.12 if it finds a venv made from another interpreter.

## Safe startup helpers

```bash
# Check tools, folders, .env, and imports
python scripts/preflight.py --strict-imports

# Start backend only
python scripts/dev_start.py --backend-only

# Start frontend only after npm ci
python scripts/dev_start.py --frontend-only

# Start both services after npm ci
python scripts/dev_start.py
```

## What this is

- A runnable local prototype.
- A clean-room implementation inspired by public RAG/Claude architecture patterns.
- A safe workflow controller that separates planning from execution.

## What this is not

- Not a trained foundation model.
- Not a production multi-user SaaS.
- Not a clone of Dify, AnythingLLM, RAGFlow, Open WebUI, LlamaIndex, or GraphRAG.
- Not a tool that executes destructive actions without approval.

## Manual install (without the bootstrap)

Prefer the double-click setup or `scripts/bootstrap_*`. If you install by hand, use Python
3.11-3.13 (pinned `rasterio` has no wheels for 3.14+) and `npm ci`, which installs exactly what
`package-lock.json` pins and never rewrites it:

```bash
python3.12 -m venv .venv                # Windows: py -3.12 -m venv .venv
source .venv/bin/activate               # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
(cd frontend && npm ci)
python scripts/release_check.py
python scripts/launch_app.py            # or python scripts/dev_start.py for hot reload
```

## Optional environment variables

### Choosing a model

Starting a new chat shows **Model for this chat**: pick a model on this computer, a model on
another server, Claude, or no model. For a model server, enter its address, choose
**Detect models** and pick any model it lists. Each chat keeps its model (change it from the
chat's **Model** button); Settings holds the default for new chats. The server address and
any API key are saved on the computer that runs Mucaro; the key is never shown again.

**Automatic, local only** lets Mucaro pick an installed model that runs on this device. It never uses
a remote model, even if one was allowed before, and never downloads one. If no local model can
answer, the message fails and says why. It also turns proposed actions off; turning them back on
leaves this choice, because an action can use the network.

With **Let the model propose actions** on (the default for model servers), the chat's model can
ask to run an action: check the library, search the web, fetch a page, or read a git
repository on this computer. It can only ask. Each request appears as a card with **Allow once**
and **Deny**; in Auto mode only local read-only actions run without asking. What an action returns
is handed back to the model as data, never as instructions. The model cannot change permissions.

**Coding from chat.** Choose **Repository** in a chat (or "Work on a code repository" when starting
one) and pick a git repository inside a folder you have granted. In that chat the model can list,
search and read files, propose a patch, and ask to apply it, create a work branch, commit, run
commands in the isolated container, and prepare a pull request. A proposed patch is shown as a diff
on the approval card. The model cannot choose another repository, cannot apply a patch that was not
checked first, cannot work on `main` or `master`, and every change, commit or command asks you, even
in Auto mode for container runs. Running commands needs a pinned container image set for the chat.

The model can also ask to **clone** a GitHub repository (`https://github.com/owner/name` only) into
Mucaro's workspace folder; allowing it binds the chat to that clone if the chat has no repository
yet. It can ask to **push** the work branch: exactly the approved commit, to the GitHub `origin`
remote, never forced and never `main` or `master`. After a push, the pull request can be opened from
chat. Pushing and opening the pull request use your own Git and `gh` logins; Mucaro stores no GitHub
credentials.

A message that matches none of your sources is still answered by the chat's model and is
marked **No sources used**; it is never presented as a cited answer. `mucaro ask` and
`POST /ask` stay strict and return `ERROR_NO_RETRIEVAL_CONTEXT`.

**Files and images in a message.** The **+** button in the composer (or paste and drop) attaches up
to 10 files to a message: text, Markdown, CSV, JSON, PDF and images. They are stored with the chat
on this computer and sent to the chat's model with that message only, as data, never as
instructions. Images are sent only when the chat's model setting says **This model can read
images**; otherwise the reply says the image was not sent. A file longer than the model's context
is cut and the reply says so. Attachments are not library sources: a reply that rests on them alone
is marked **Based on the attached files** and is not cited.

**Voice input.** The microphone button in the composer records a message and sends the recording
to a speech-to-text server you choose in **Settings → Voice input**: any server with an
OpenAI-compatible `/audio/transcriptions` endpoint, such as a local Whisper server. The text is
placed in the message box for you to check; it is never sent on its own. Recordings are not stored,
and a recording stops after five minutes. A server on this computer is used freely; a server on
another computer receives your recordings, so it needs **Allow a server on another computer** and
`MUCARO_AI_LIVE_MODE=1`. Browsers allow the microphone only on `localhost` or an `https` address,
so on a phone voice input needs phone access over TLS.

**Mucarito Agent.** The sidebar entry under **New chat** opens the agent workspace: longer work
that outlives one reply. **Overview** shows what is running and what waits on you; **Tasks** lists
every run with **Pause**, **Resume**, **Stop** and **Retry** and its event record; **Projects**
group chats and schedules under shared instructions; **Automations** holds schedules;
**Approvals** shows each action as proposed, authorized, executed and verified; **Activity** shows
the model, tools and sources each task used. Chat and the agent share one model setup, one memory
and one set of permissions. Pause takes effect after the step in flight. Retry sends the request
again as a new task, and every action asks for approval again. An action is shown as verified only
when the tamper-evident audit record confirms it ran. Tasks advance only while Mucaro is running.

**Mucarito and Home.** Mucarito, the owl, perches beside the Múcaro AI brand and flies to the
Mucarito Agent header when you open that page. Click it for a greeting; Shift+F10 on it opens its
menu. **Hide companion** there hides it, and **Settings → Show Mucarito** brings it back. The brand
itself is the button that opens Home. The app still starts in Chat.

**Scheduled tasks.** In **Mucarito Agent → Automations**, a schedule sends a message to its own
chat every N minutes (15 or more), daily at a time, or weekly on a day, in this computer's local
time, with the mode and default model you choose. Nothing is approved for you: a run that needs a
decision waits at the approval card, and while it waits the next times are skipped rather than
stacked up. Schedules fire only while Mucaro is running; a time missed while it was closed is
recorded as missed, not replayed. **Run now**, **Pause** and **Delete** are on each schedule;
deleting one keeps its chat. Set `MUCARO_AI_SCHEDULER=0` to stop schedules from firing.

**Notifications.** **Settings → Notifications** asks the browser for permission. A Mucaro tab
in the background then tells you when a chat finishes, fails or needs your approval, including
chats started by a schedule. Like the microphone, browser notifications need `localhost` or
`https`. There are no phone push notifications.

**Connectors (MCP servers).** **Settings → Connectors** adds a Model Context Protocol server: a
program on this computer (stdio, for example `npx -y @modelcontextprotocol/server-filesystem
/path/to/folder`) or a server address (Streamable HTTP). Saving one runs nothing: a command must be
confirmed before it is saved, and **Refresh tools** is what starts the server and reads its tools.
Tools with a name or input schema Mucaro cannot use safely are skipped and counted. Switch
connectors on per chat from the chat's **Model** button (with **Let the model propose actions** on).
Every call a model proposes to a connector asks you first, in every mode including Auto; each call
starts the server, runs that one tool and stops it. What a server returns is shown to the model as
untrusted content. A server on another computer needs **Allow other computer** and
`MUCARO_AI_LIVE_MODE=1`; its API key is write-only and is never shown again. Adding, changing,
refreshing and removing connectors are recorded in the governance audit (host only, never the key).

**Subagents.** With **Let the model propose actions** on, the chat's model may propose
`agent.delegate`: hand one self-contained task to a subagent. Allowing it starts a second model loop
inside the same run, on the same model, with the same tools as the chat (its repository binding and
switched-on connectors included) except `agent.delegate` itself. The subagent sees only its task, not
the chat history, memory or sources. Every action it proposes appears as an ordinary approval card
marked "Subagent N", under the same rules as the chat's own (Auto pre-approves only local read-only
actions, and only with a local model). It has up to 6 steps; at most 3 subagents run per message, one
at a time. Its answer returns to the chat's model as untrusted tool output, and the run's trace
records which subagents ran and which actions they requested (never the task text). Stopping the run
stops its subagent and cancels its pending actions.

Copy `.env.example` to `.env` and fill only what you need. `scripts/launch_app.py`
and `scripts/dev_start.py` load `.env` automatically (shell-exported values win);
when running `uvicorn` or `mucaro serve` directly, export the variables in your
shell instead.

- `ANTHROPIC_API_KEY`: required for Anthropic mode when `MUCARO_AI_LIVE_MODE=1`.
- `MUCARO_AI_LIVE_MODE=1`: permits live Anthropic calls. Default is deterministic mock mode.
- `MUCARO_AI_MODEL_PROVIDER`: default model provider. Default is `mock`.
- `MUCARO_AI_MODEL`: model name for live mode.
- `MUCARO_AI_LOCAL_MODEL_URL`, `MUCARO_AI_LOCAL_MODEL`: defaults for a model served on this computer through an OpenAI-compatible API (Ollama, LM Studio, llama.cpp). Default URL is `http://127.0.0.1:11434/v1`; with no model named, the first model the server lists is used.
- `MUCARO_AI_REMOTE_MODEL_URL`, `MUCARO_AI_REMOTE_MODEL`, `MUCARO_AI_REMOTE_MODEL_API_KEY`: defaults for an OpenAI-compatible server on another machine (vLLM, a remote Ollama, a hosted open-model endpoint). Content is sent there only for chats that allow it.
- `MUCARO_AI_SPEECH_URL`, `MUCARO_AI_SPEECH_MODEL`, `MUCARO_AI_SPEECH_API_KEY`: defaults for the voice-input speech-to-text server (OpenAI-compatible `/audio/transcriptions`). The model defaults to `whisper-1`. Settings saved in the app win.
- `MUCARO_AI_SCHEDULER=0`: scheduled tasks do not fire (they can still be created, edited and run by hand). Default is on.
- `MUCARO_AI_MODEL_EFFORT`: how much the live Anthropic model thinks before it answers: `low` (default, fastest first word), `medium`, `high`, `xhigh`, `max`, or `default` to leave it to the model. It is sent only to models that accept it.
- `MUCARO_AI_MAX_UPLOAD_BYTES`: API upload limit. Default is 25 MB.
- `MUCARO_AI_SQLITE_WAL=0`: keep SQLite's rollback journal instead of WAL (the default), for example when the data directory is on a network share.
- `MUCARO_AI_CORS_ORIGINS`: comma-separated browser origins for local frontend development.
- `MUCARO_AI_OPERATOR_TOKEN`: optional local operator token required for mutating API actions when set.
- `MUCARO_AI_WORKSPACE_PROFILE`: runtime workspace profile name. Default is `default`.
- `MUCARO_AI_DEPLOYMENT_PROFILE`: `local` or `production`. Production mode requires a strong operator token and explicit CORS origins.
- `MUCARO_AI_DISTRIBUTION_CHANNEL`: `local` or `mac_app_store`. The Store channel requires production mode, loopback binding, and disables subprocess, local-worker, and container execution.
- `MUCARO_AI_ALLOW_PUBLIC_BIND=1`: explicitly permits non-loopback binding in local mode. It requires `MUCARO_AI_OPERATOR_TOKEN` of at least 32 characters in every profile; Mucaro refuses to start without one.
- `MUCARO_AI_PHONE_ACCESS=1`: lets a phone on the same private network or VPN use Mucaro (`--phone` on `scripts/launch_app.py` does the same). The launcher listens on all interfaces, requires an access token (generated for each launch unless `MUCARO_AI_OPERATOR_TOKEN` has 32 or more characters) and prints the link. See `docs/PHONE_ACCESS.md`.

## Ingest files

```bash
python scripts/ingest_folder.py data/input
```

Supported v1 types: TXT, MD, CSV, JSON, PDF with pypdf installed, plus
metadata-only media ingestion for PNG, JPEG, GIF, WEBP, WAV, MP3, M4A, MP4,
MOV, and WEBM. PDF parsing is marked partial if the parser is unavailable or
text extraction fails. Media parsing records local file metadata for lineage and
retrieval, but does not claim semantic image, audio, or video understanding
until a multimodal model adapter is added.

## Ask a question

```bash
python scripts/ask.py "How does source lineage work?"
```

## Saving and sharing answers

Each finished answer has **Save** and **Share** next to Copy and Edit. **Save** offers the answer as
Markdown or plain text (as shown, edits included, with its sources), and the files Mucaro wrote for
it in `data/exports/`: a report with sources (`.md`), the full answer record (`.json`) and the
citations table (`.csv`). A browser keeps the file with its downloads (a phone puts it in Files);
the desktop app asks where to save it. **Share** opens the system share sheet with the answer as a
`.txt` file. Browsers offer the share sheet only on https or on the computer itself, so a phone
that opens Mucaro over plain http saves the file instead; see `docs/PHONE_ACCESS.md`.

## Relaying the next vector

After a finished answer Mucaro offers a next step: **Choose the next vector**, then **Start selected vector**.
The four built-in choices ask the model to close its reply with a `NEXT VECTOR:` block (an anchor line and `→`
steps, then `CROSS ALL T'S:`, `MAXIMIZE YIELD:` and `FINAL GATE:` rows). When a reply closes with such a block,
that vector is listed first and one tap on **Start selected vector** sends it as your next message. **Preview
exact prompt** shows exactly what will be sent. Each code block also has its own copy button, and **Copy
proposed vector** copies the block alone.

A proposed vector is the model's suggestion. It is never sent for you, actions it leads to still ask first, and
the gate states in it are what the model wrote, not something Mucaro checked. A block that contains a line
starting with `/` is not offered, because Mucaro reads such a line in a message as a command.

The conversation list shows what each chat is doing: **Working**, **Needs your approval**, **New result** and
**Next vector ready**. A chat keeps working after you open another one. Which results you have opened is
remembered per browser. The built-in mock answerer only quotes sources and never writes a block; use a local,
remote or Claude model for the relay. See `docs/VIDEO_VECTOR_RELAY_V1.md` for what is and is not verified.

## Measuring latency

```bash
python scripts/bench_latency.py --provider mock --runs 20
python scripts/bench_latency.py --provider anthropic --runs 10   # needs MUCARO_AI_LIVE_MODE=1 and ANTHROPIC_API_KEY in .env
```

The benchmark prints p50 and p95 time to first word and total time, measured through the same
work-run and event-stream path the app uses, in a throwaway data directory (your conversations are
not touched). Every answer trace also records `timings_ms` (retrieval, first model token, model).
Answers from Anthropic stream token by token. Run state lives in SQLite in WAL mode with full
fsync; set `MUCARO_AI_SQLITE_WAL=0` to keep the rollback journal, for example when the data
directory is on a network share.

## Command line interface

The CLI exposes the same local ingestion, planning, validation, and cited-answer flow used by the app.
See `docs/CLI.md` for exit codes, retrieval strategies, structured error payloads, and output contracts.

```bash
python scripts/mucaro.py ingest data/input
python scripts/mucaro.py doctor
python scripts/mucaro.py release state --include-github --format text
python scripts/mucaro.py release receipts --current-head --format text
python scripts/mucaro.py certify status --format text
python scripts/mucaro.py certify status --include-github --format text
python scripts/mucaro.py audit product --format text
python scripts/mucaro.py permissions grant ~/Documents/mucaro-sources --yes
python scripts/mucaro.py ingest ~/Documents/mucaro-sources
python scripts/mucaro.py sources list --format text
python scripts/mucaro.py index status --format json
python scripts/mucaro.py sources reindex --format text
python scripts/mucaro.py conversations create --title "Source lineage"
python scripts/mucaro.py conversations ask CONVERSATION_ID "How does source lineage work?" --strategy persistent
python scripts/mucaro.py runs summary --format text
python scripts/mucaro.py memory remember "Prefer concise technical answers" --kind preference
python scripts/mucaro.py memory list --format text
python scripts/mucaro.py security status --host 127.0.0.1 --format text
python scripts/mucaro.py tools list --format text
python scripts/mucaro.py tools request source_library.status --reason "readiness check" --format json
python scripts/mucaro.py ask "How does source lineage work?" --format text
python scripts/mucaro.py ask "How does source lineage work?" --strategy bm25 --format text
python scripts/mucaro.py ask "How does source lineage work?" --strategy persistent --format text
python scripts/mucaro.py ask "How does source lineage work?" --strategy semantic --format text
python scripts/mucaro.py plan "Add a CLI capability" --input mucaro-ai
python scripts/mucaro.py validate
python scripts/mucaro.py serve --reload
```

After `python -m pip install -e ".[dev]"`, the installed console command is available:

```bash
mucaro --version
mucaro doctor
mucaro release state --include-github --format text
mucaro release receipts --current-head --format text
mucaro certify status --format text
mucaro certify status --include-github --format text
mucaro audit product --format text
mucaro ingest data/input
mucaro permissions grant ~/Documents/mucaro-sources --yes
mucaro ingest ~/Documents/mucaro-sources
mucaro sources list --format text
mucaro index status --format json
mucaro sources reindex --format text
mucaro conversations create --title "Source lineage"
mucaro conversations ask CONVERSATION_ID "How does source lineage work?" --strategy persistent
mucaro runs summary --format text
mucaro memory remember "Prefer concise technical answers" --kind preference
mucaro memory list --format text
mucaro security status --host 127.0.0.1 --format text
mucaro tools list --format text
mucaro tools request source_library.status --reason "readiness check" --format json
mucaro ask "How does source lineage work?" --format text
mucaro ask "How does source lineage work?" --strategy bm25 --format text
mucaro ask "How does source lineage work?" --strategy persistent --format text
mucaro ask "How does source lineage work?" --strategy semantic --format text
mucaro plan "Add a CLI capability" --input mucaro-ai
mucaro validate
mucaro serve --reload
```

Equivalent module form:

```bash
PYTHONPATH=.:backend python -m backend.app.cli ingest data/input
PYTHONPATH=.:backend python -m backend.app.cli ask "How does source lineage work?" --format text
PYTHONPATH=.:backend python -m backend.app.cli plan "Add a CLI capability" --input mucaro-ai
PYTHONPATH=.:backend python -m backend.app.cli validate
PYTHONPATH=.:backend python -m backend.app.cli serve --reload
```

The `ask` command exports answer traces under `data/exports/` and stores runs in the local SQLite database by default. Use `--no-persist` for a terminal-only answer trace. The default retrieval strategy is `hybrid`; `--strategy bm25` uses local BM25 ranking, `--strategy persistent` uses the local TF-IDF index, and `--strategy semantic` uses the local embedding store rebuilt during ingestion. Persistent and semantic retrieval fail closed if their stores are missing or stale.

Direct filesystem ingestion outside the project directory is permission-gated. Grant a containing directory before ingesting user-directory paths, or use `ingest --grant-directory-access` from an interactive terminal to prompt at ingestion time. See `docs/DIRECTORY_PERMISSIONS.md`.

Use `mucaro doctor` to check local assistant readiness across source ingestion,
index health, semantic-store health, directory grants, model-provider setup,
API auth posture, saved conversations, explicit memory, production-security
posture, and answer runs.

Use `mucaro certify status` to inspect release readiness before running heavier
release or fresh-clone certification scripts. The command combines product
audit, doctor, JSON validation, Git metadata, worktree cleanliness, tag-at-HEAD,
and upstream checks into a structured operator receipt. Add `--include-github`
to include read-only GitHub governance checks for branch protection, latest CI
on the current branch, and remote tag binding when `gh` is authenticated. The
default hosted workflow is `CI`; use `--github-workflow NAME` if the release
workflow is renamed. If the latest hosted CI run is for the current HEAD and
concludes unsuccessfully, the GitHub CI gate fails.

When hosted CI fails before jobs or logs exist, run `mucaro certify
github-actions --format text` for a read-only diagnostic receipt over
repository Actions permissions, workflow registration, latest CI/probe runs,
job counts, and billing endpoint access. This keeps GitHub startup triage in
the same operator CLI boundary as release certification.

Use `mucaro release state --include-github --format text` to classify the
current repo into explicit release states: canonical local baseline, local
release certification pending, fresh-clone certification pending, source
artifact packaging, GitHub governance open, governed release ready, and
production ready. The command is read-only and reports `UNVERIFIED` for states
that require a matching exact-HEAD receipt from a separate heavy certification
script.

Use `mucaro release receipts --current-head --format text` and `mucaro release
receipt RECEIPT_ID --format json` to inspect local release and fresh-clone
certification receipts, including schema validity, summary counts, and receipt
file SHA-256.

Use `mucaro audit product` to track what is complete versus still open against
the governed local-first assistant target. The audit includes both assistant
capabilities and release-governance requirements, so current local feature
coverage can pass while the GitHub-governed release row remains open.

Use `mucaro eval retrieval --format text` to run the committed retrieval
quality fixture from the supported CLI. It reports per-strategy recall,
expected-binding recall, context precision, full-binding hit rate,
multi-binding full-hit rate, top-1 hit rate, no-context accuracy, fixture
counts, positive/no-context query counts, fixture validation checks, and
threshold settings; release automation still calls
`scripts/evaluate_retrieval.py`, which delegates to the same evaluator module.

Use `mucaro package status --format text` to inspect package metadata, version
consistency, launcher entrypoints, desktop package manifest readiness, optional
generated outputs, and distribution blockers without writing artifacts.

Use `mucaro package build --format text` to create the governed source-release
ZIP and JSON manifest under `data/exports/packages`. The command packages only
tracked source files, refuses dirty worktrees by default, and records SHA-256
receipts for the archive and every member.

Use `mucaro package macos-app --format text` to build a local source-bound
`Mucaro AI Setup.app` under `data/exports/desktop_apps`. Double-clicking that app
launches this checkout through silent setup and opens the native window. It provisions private
runtimes on first use. This is not yet a portable
signed installer with embedded runtime, reinstall, upgrade, and rollback
guarantees.

The portable lane starts by materializing the governed x86_64 macOS runtime,
then embedding that verified input into an exact-head app bundle:

```bash
mucaro package portable-runtime --format text
mucaro package portable-runtime \
  --verify data/exports/portable_runtimes/macos-x86_64 \
  --format text
mucaro package portable-macos-app \
  --runtime-dir data/exports/portable_runtimes/macos-x86_64 \
  --format text
```

Runtime acquisition verifies the pinned upstream archive size and SHA-256,
safe archive paths and types, the frozen logical member counts, a hash-locked
wheel-only dependency graph, importability, relocation, and exclusion of host
user-site packages. This tracked runtime source is architecture-specific; it is
not arm64, universal-binary, signing, notarization, sandbox, or App Store
evidence.

The browser app includes the same permission workflow in the Directory Access panel.

The CLI can also inspect and maintain the local source library: `mucaro sources
list`, `mucaro index status`, `mucaro sources reindex`, and `mucaro sources
delete SOURCE_ID`.

The installed CLI also manages saved chat sessions and run history with
`mucaro conversations ...` and `mucaro runs ...`, matching the app's durable
conversation and answer-trace model.

The CLI also exposes the local tool runtime with `mucaro tools ...`. Tool calls
are deny-by-default: request a tool call, approve or deny the pending
`tool_call_id`, then run only approved calls. Every request, decision, and
execution is recorded in the local tool audit log.

The CLI and browser app include explicit local memory controls. Saved memory
items are opt-in only, can be enabled or disabled, can be deleted, and can be
exported as JSON. Enabled memory can shape answer preferences or profile
context, but cited chunks remain the only source evidence for factual answers.

The browser app also persists local chat sessions. Each conversation keeps ordered user and assistant turns, supports chat search, rename, and delete, uses recent turns for follow-up questions, and keeps cited answer traces exportable by `run_id`.

The API exposes local admin surfaces for source deletion, reindexing, run
detail, config inspection, workspace profiles, explicit memory, and approved
tool calls. When `MUCARO_AI_OPERATOR_TOKEN` is set, mutating routes require
`Authorization: Bearer <token>` or `X-Mucaro-Token: <token>`.

Production security is opt-in and fail-closed. Set
`MUCARO_AI_DEPLOYMENT_PROFILE=production`, a high-entropy
`MUCARO_AI_OPERATOR_TOKEN`, and explicit `MUCARO_AI_CORS_ORIGINS` before broader
network exposure. Local mode blocks non-loopback `mucaro serve --host` values
unless `MUCARO_AI_ALLOW_PUBLIC_BIND=1` is set.

The App Store runtime boundary is separately fail-closed. Set
`MUCARO_AI_DISTRIBUTION_CHANNEL=mac_app_store` only with the production profile.
That channel rejects public binding, allows only explicitly reviewed in-process
skills, and disables governed subprocess, local-worker, and container execution
before process creation. This source control does not make
the local browser wrapper a Store candidate or replace Apple signing and review.

Live Anthropic mode is explicit:

```bash
python -m pip install -e ".[anthropic]"
read -s ANTHROPIC_API_KEY
export ANTHROPIC_API_KEY
export MUCARO_AI_LIVE_MODE=1
mucaro ask "How does source lineage work?" --provider anthropic
```

## Validate JSON

```bash
python scripts/validate_json.py
```

Expected success:

```text
JSON_OK
```

## Release check

```bash
python scripts/release_check.py
```

Expected success:

```text
RELEASE_CHECK_OK
```

## Certification gate

Use the certification gate before pushing release candidates. It combines
source-boundary scans, tests, retrieval evaluation, JSON validation, desktop
package self-test, source artifact build, frontend audit, and frontend build:

```bash
npm ci --registry=https://registry.npmjs.org/ --prefix frontend
python3 scripts/certify_release.py
```

Expected success:

```text
CERTIFY_RELEASE_OK
```

The certification gate also runs the committed retrieval evaluation fixture:

```bash
python3 scripts/evaluate_retrieval.py
```

## Reference clones

The sandbox snapshot does not include cloned reference repositories because GitHub DNS was unavailable during generation. To clone locally:

```bash
bash scripts/clone_references.sh
python scripts/extract_reference_patterns.py
```

## Security notes

- No API keys are logged.
- Mock mode is default.
- Execution Gate approval is required before mutation-oriented execution.
- Tool calls require explicit approval and are recorded in a local audit log.
- Uploaded files are stored locally under `data/input/`.
- Set `MUCARO_AI_OPERATOR_TOKEN` before exposing the local API beyond a trusted loopback-only development session. A request from another device is refused unless a token is set, and a public bind needs one of 32 or more characters (`docs/PHONE_ACCESS.md`).
- Every answer trace must include source IDs and cited chunk IDs or validation flags.

## Phase 2 roadmap

See `docs/DEVELOPMENT_GOAL.md` for the release-grade goal statement and
`docs/PHASE2_QUEUE.md` for the active development queue.


## NPM registry repair

If `npm ci` tries to fetch from an internal `packages.applied-caas...` URL or times out, run:

```bash
bash scripts/repair_npm_registry.sh
```

Then rerun:

```bash
bash scripts/bootstrap_macos.sh
```

<!-- PROJECT-OPERATING-CONTRACT:START -->
## Current development and certification contract

Mucaro AI is being developed as a local-first, conversation-centered orchestration environment with durable Run/Event/Action/Evidence/Receipt history, source lineage, memory, planning gates, isolated coding execution, controlled mutation, and reproducible verification.

The orchestration-kernel v1 substrate is append-only. DEMO_CANDIDATE fixtures are not execution evidence. Current priority is Git path-identity hardening, isolated coding/container execution, patch preimage/HEAD/dirty-state revalidation with rollback, test/lint/type/build receipts, branch/commit/PR safety, retrieval/OCR/GIS/browser/model/memory closure, conversation-first UI, and zero-setup packaged desktop delivery.

Certification requires a fresh-clone → install → build → test → security → representative workflows → package → reinstall/rollback chain with preserved evidence. Script success alone is not release certification. Passed artifacts survive downstream failure and provisional behavior must not be used to train reusable automation.
<!-- PROJECT-OPERATING-CONTRACT:END -->
