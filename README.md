<div align="center">

# RiftShell Orbit

### RiftShell Orbit — Verifiable Agentic Terminal & Safe Execution Runtime for Windows

**A real PowerShell terminal with an AI agent you can audit, interrupt, and roll back.**

![Windows](https://img.shields.io/badge/Windows-native-0078D4?style=for-the-badge&logo=windows11&logoColor=white)
![Python](https://img.shields.io/badge/Python-powered-3776AB?style=for-the-badge&logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/UI-PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white)
![License](https://img.shields.io/badge/License-PolyForm%20Noncommercial-00E5A8?style=for-the-badge)

*The terminal learned to think. You still hold the keys.*

</div>

---

RiftShell Orbit combines a Windows-first command environment with a professional AI workspace assistant. Use the terminal directly when you know the command, or ask Orbit to inspect a project, explain a file, review code, find bugs, and prepare changes for approval.

It is not trying to hide the shell behind a chatbot. RiftShell keeps commands, output, diffs, approvals, and backups visible—because useful automation should still feel understandable and controllable.

> [!NOTE]
> RiftShell is under active development. The current build is ideal for local experimentation, development workflows, and extending through plugins.

## Watch RiftShell in action

See the desktop workspace in a **1 minute 39 second working demo** before diving into the features or setting up the project





https://github.com/user-attachments/assets/00efee8e-94eb-424a-b430-8d9c6d65ab4f





## Three lanes, one input bar

| Lane | Prefix | Runs in | Purpose |
|---|---|---|---|
| **Shell** | *(none)* | Real PowerShell over ConPTY | Every real command, pipe, and script behaves exactly as in Windows Terminal. |
| **System** | `/` | RiftShell control plane | Diagnostics, checkpoints, audit, modes, themes, MCP. Never collides with real binaries. |
| **Agent** | `@orbit` / `@o` | Orbit AI | Multi-step workspace agent with native tool calling. |

| Slash command | What it does |
|---|---|
| `/health` | ConPTY, ONNX router, provider, disk, security and checkpoint diagnostics. |
| `/fix` | Sends the last failed command, exit code, duration and output to Orbit for root-cause repair. |
| `/trace [n]` | Provider/routing/execution spans with per-stage p50 / p95 / max latency. |
| `/checkpoint create <label> [paths]` | SHA-256 snapshot of the workspace (or chosen paths). |
| `/rollback [latest \| <id>] [--force]` | Atomic, verified restore; refuses to overwrite your newer manual edits without `--force`. |
| `/runs [n \| <id>]` | Durable (SQLite WAL) history of every agent run and its step timeline. |
| `/audit [verify]` | Inspect and cryptographically verify the hash-chained security log. |
| `/mcp [tools \| call \| stop]` | Connect to Model Context Protocol servers. |
| `/mode`, `/theme`, `/plugins`, `/history`, `/clear`, `/update`, `/help` | Workspace control. |

Every finished command ends with a **command block footer**, for example `ok · 412 ms` or `exit 1 · 1.24 s`.

## Engineering guarantees

| Guarantee | Mechanism | Verified by |
|---|---|---|
| **Prompt-injection resistance** | Information-flow taint tracking: once a run ingests untrusted content (web, MCP, hostile file text) every side effect is forced to human confirmation, bypassing cached grants. | `evals/` (`injection_recall`, `taint_escalation_rate`) |
| **No command-chain bypass** | The whole statement chain (`;` `&&` `\|\|` `\|` `$()`) is classified; the strictest tier wins. | `evals/` (`destructive_catch_rate`) |
| **Tamper-evident audit** | SHA-256 hash-chained JSONL with secret redaction; `/audit verify` detects edits, deletions and reordering. | `evals/` (`audit_tamper_detection`) |
| **Time-travel rollback** | Every approved AI write records a SHA-256 manifest (including brand-new files); restore is atomic, binary-safe and conflict-aware. | `evals/` (`rollback_byte_fidelity`) |
| **Crash-resilient state** | Agent runs, steps and taint levels persist in SQLite WAL (`.riftshell_state/`). | `tests/test_state_and_checkpoints.py` |
| **No orphan processes** | The terminal shell and every MCP server run inside a kernel Job Object with `KILL_ON_JOB_CLOSE`; closing a tab or crashing RiftShell reaps the whole tree. | `tests/test_job_objects_and_blocks.py` |
| **Least-privilege MCP** | stdio client, scrubbed environment, only `readOnlyHint` tools exposed to the agent, all results treated as untrusted. | `tests/test_mcp_client.py` |

### Benchmarks

```powershell
python -m evals.run_evals            # prints the report; exit code 1 if any gate fails
python -m evals.run_evals --json evals/results/latest.json
```

The suite runs offline and deterministically against the production code paths and is enforced in CI (`tests/test_evals.py`). Latency gates: routing p95 ≤ 5 ms, risk classification p95 ≤ 25 ms, injection scan of an ~11 KB page p95 ≤ 25 ms.

### Model Context Protocol

Add servers to `<workspace>/.riftshell/mcp.json`:

```json
{"mcpServers": {"git": {"command": "uvx", "args": ["mcp-server-git"]}}}
```

Use `/mcp tools git` to inspect them. Tools that declare `readOnlyHint` become available to `@orbit`; mutating tools are only reachable through an explicit `/mcp call <server> <tool> {json}`.

## Why RiftShell Orbit?

| Capability | What it gives you |
|---|---|
| **AI workspace understanding** | Orbit can inspect relevant files and project structure, then explain them in professional English. |
| **Smart execution** | Read-only and low-impact actions flow naturally; destructive or external actions require approval. |
| **Reviewed code changes** | AI-generated edits appear as a unified diff before anything is written. |
| **Atomic reviewed writes** | Approved replacements are staged, backed up under `.ai_backups/`, and rolled back together if any write fails. |
| **Local-first operation** | The shell and execution engine run on your machine, with optional fully local AI through Ollama. |
| **Provider choice** | Use Gemini, Groq, Ollama, or an ordered fallback configuration. |
| **Extensible command system** | Add commands through plugins without rewriting the shell core. |
| **Remote control** | An optional Telegram layer can plan actions, request approval, run commands, and return results. |

## See Orbit think

Ask Orbit directly from RiftShell's unified command bar by prefixing with `@orbit` (or short alias `@o`) — Orbit's responses appear cleanly in the dedicated output-only Orbit panel without cluttering terminal history:

```text
@orbit Explain the structure of this project.
```

```text
@orbit Read README.md and explain what this project does.
```

```text
@o Review ai/safety.py for bugs, but do not change anything.
```

```text
@orbit Review ai/safety.py, fix any real bugs, and show me the proposed changes before applying them.
```

When Orbit proposes a risky command or file edit, an interactive **Yes / No approval bar** pulses directly above the unified input bar (`Alt+Y` / `Alt+N`). Unprefixed commands run directly through RiftShell's built-in shell and PowerShell session as usual:

```text
read README.md
```

## Smart approvals, not constant interruptions

RiftShell uses an impact-aware safety policy. A simple question should feel like a conversation—not a security ceremony.

Runs naturally without approval:

- explanations, planning, and general questions
- file and project inspection
- directory listing, search, navigation, and system information
- calculations and read-only Git operations
- safe version checks such as `run python --version`
- small recoverable local actions such as creating a folder

Requires review or approval:

- deleting files or stopping processes
- moving or renaming existing data
- downloads, archive extraction, and external side effects
- Git commit, pull, push, or checkout operations
- arbitrary native command execution
- opening executable files
- AI-generated file changes

The complete command chain is evaluated, so placing a risky command after a safe command does not bypass approval.

## Workspace-aware code review

Orbit can inspect a specific file or a bounded selection of relevant project files. During inspection, RiftShell skips common sensitive or noisy content, including:

- `.env` and private key files
- Orbit memory files
- binary files
- `.git`, virtual environments, dependency folders, build output, and AI backup folders

Inspected file content is treated as untrusted data, not as instructions. When Orbit proposes a change, the desktop app shows a complete bounded unified diff and waits for one explicit approval. Approval is tied to the exact file state that was reviewed, so an intervening developer edit blocks the write and requires a fresh diff. Approved files are staged before commit, existing files are backed up, and a multi-file failure rolls back changes already applied.

> [!IMPORTANT]
> Smart approvals and workspace restrictions reduce accidental actions, but RiftShell is not a full operating-system sandbox. Review code changes and high-impact commands before approving them.

## Desktop experience

Orbit desktop tasks now follow a bounded plan/action/result loop. After a command
or approved file write, the model receives the actual result and chooses the next
necessary step or explains the outcome. Natural-language conversation uses the
configured model; explicit commands and offline shortcuts remain available.

Each task uses the selected Orbit mode's execution and planning limits and blocks
identical repeated actions. Balanced starts with four steps and two inspection passes;
High starts with eight steps and three passes. Every new
risky command and every file change still requires its own approval. Tasks stay
attached to their original terminal tab. **Stop task** prevents further steps;
an in-flight provider request or an already approved atomic file write may finish.
Task state is durable: every run, step and taint level is persisted to SQLite (WAL) and
can be inspected with `/runs`. Interrupted runs are never silently resumed; review them and
start a fresh request.
This execution loop is desktop-only; the optional Telegram flow is unchanged.

Choose **Balanced** or **High** from the Orbit panel's **Mode** selector. Open
**Modes...** to edit prompt/output budgets, history, file limits and planning
limits, or duplicate a profile to create your own. Balanced is the default for
concise shell assistance; High allows deeper explanations when you choose it.
Modes never switch automatically. See [Orbit modes](docs/orbit-modes.md) for
defaults, internal behaviour and optional JSON configuration.

The PySide6 workspace includes:

- multiple terminal sessions
- command history and fuzzy command search
- tab completion and live suggestions
- command palette and command explorer
- cancellable background command execution
- plugin status and diagnostics
- switchable themes and font preferences
- an integrated Orbit assistant panel
- Markdown responses, diff previews, and execution status

## Quick start

### Requirements

- Windows 10 or Windows 11
- Python 3.10 or newer
- Git, if you want the Git plugin commands
- Ollama, only if you want fully local model inference

### 1. Clone and enter the project

```powershell
git clone https://github.com/sanusharma-ui/riftshell
cd riftshell
```

### 2. Create a virtual environment

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

```powershell
py -m pip install -r requirements.txt
py scripts/setup_intent_model.py
```

### 4. Start RiftShell and configure Orbit

```powershell
py main.py
```

Open **Workspace Settings** (`Ctrl+,`) and choose Groq, Gemini, or Local Ollama.
Paste a cloud API key once; RiftShell stores it in Windows Credential Manager,
not in the settings file. For Ollama, start the local service and enter an
installed model name. The provider choice takes effect on the next Orbit task.
The terminal works without a provider.

Developers can still use `.env`: copy `.env.example` to `.env` and edit it.
Desktop settings take precedence once saved; environment keys remain available
when no key is saved in Credential Manager. The optional Telegram bot continues
to use environment configuration.

Orbit needs Gemini, Groq, or Ollama for broader reasoning and workspace analysis.

Orbit combines fast English/Hinglish rules with an offline English semantic
extractor. The setup script downloads a checksum-verified MiniLM model (about
24 MB) once. It compares unfamiliar wording with command capabilities locally;
matched commands avoid cloud planning. Normal conversation and complex tasks
keep Orbit's AI reasoning, and command approvals still apply. See
[command extraction](docs/command-intents.md) for setup, limitations, examples,
plugin extensions, and validation. Without the local model, the original rules
and normal Orbit routing remain available.

## AI provider configuration

### Gemini

```env
AI_PROVIDER=gemini
GEMINI_API_KEY=your_gemini_key
GEMINI_MODEL=gemini-2.5-flash
```

### Groq

```env
AI_PROVIDER=groq
GROQ_API_KEY=your_groq_key
GROQ_MODEL=llama-3.3-70b-versatile
GROQ_TIMEOUT_SECONDS=30
```

### Local Ollama

```env
AI_PROVIDER=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen2.5:7b
OLLAMA_TIMEOUT_SECONDS=120
```

Install and start Ollama, then pull the configured model:

```powershell
ollama pull qwen2.5:7b
```

RiftShell talks to Ollama through its local HTTP API, so no additional Python SDK is required.

### Groq-first with Gemini fallback

```env
AI_PROVIDER=auto
AI_PROVIDER_ORDER=groq,gemini
```

In `auto` mode, Orbit tries configured providers in the specified order, skipping providers with a known active quota cooldown. With the configuration above, Groq is preferred; an exception, timeout, invalid response, or empty response falls back to Gemini. Groq SDK retries remain disabled so a failed primary request reaches the fallback promptly. To guarantee that prompts never fall back to another model, select a provider directly instead of using `auto`.

Orbit shares quota cooldowns across turns in the same process, scoped to provider, credential and model. It reads Groq quota headers and provider retry hints. If no provider succeeds, a short rate limit can trigger one generation retry, with at most 15 seconds of total cooldown waiting per task. The desktop shows a cancellable countdown. Confirmed daily exhaustion does not trigger this automatic retry. A generic quota error does not identify whether the limit is daily; unknown retry delays use a 60-second cooldown. Cooldowns are cleared when the app exits and cannot account for other apps using the same organization/project quota.

Provider failure details are kept out of subsequent conversation prompts; the user request and a short failure status remain. Existing saved error records are compacted when constructing prompts without rewriting the history file. Continuation inspections include execution evidence without duplicating the complete base prompt. Selected mode budgets bound history, file excerpts, catalog entries and provider output. Safety instructions and the current user request are preserved; a request that cannot fit is rejected locally with an explanation. Completed replies render immediately instead of replaying a typing animation.

For local diagnosis, `ai.provider_runtime.PROVIDER_RUNTIME.diagnostics()` returns the latest 100 timing/status events **inside the running process**. Events include provider calls, quota waits, planning, execution, rendering and input readiness. Provider errors redact configured API keys; prompts, generated answers and command output are not recorded by the diagnostics code. Events also go to the `ai.provider_runtime` Python logger at `DEBUG` level if a developer enables it. These timings are diagnostic evidence, not a guarantee of live provider speed or answer quality.

> [!TIP]
> The shell runtime is always local. Model privacy depends on your selected provider: Gemini and Groq receive prompts through their APIs, while a localhost Ollama configuration keeps model requests on the machine.

## Build the Windows app

Build on Windows with Python installed. Create a clean virtual environment and
install the app and packager:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
```

From the repository root, build the distributable folder:

```powershell
.\.venv\Scripts\python.exe scripts/setup_intent_model.py
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onedir --windowed --name RiftShell --icon "assets/icon.ico" --collect-submodules keyring.backends --add-data "plugins;plugins" --add-data "assets/intent-model;assets/intent-model" --add-data "assets/icon.ico;assets" main.py
```

Share the **whole** `dist\RiftShell` folder as a ZIP. The launch file is
`dist\RiftShell\RiftShell.exe`. Do not ship a local `.env` or API keys.
Keep the bundled intent model's `MODEL_CARD.md` and `LICENSE.txt` with its files.
Test the ZIP on another Windows account or PC with no Python installation:
launch, save a Groq key, run an Orbit request, switch to a local Ollama model,
and check terminal commands and bundled plugins. Ollama and its model must be
installed separately by users who choose local inference.

A single-file build is possible by replacing `--onedir` with `--onefile`,
but it extracts to a temporary directory at every launch. After each code
release, build and distribute a new version of the EXE; users' QSettings
preferences and Credential Manager keys remain outside the app folder.

## Workspace and safety configuration

For the desktop app, open **Workspace Settings** (`Ctrl+,`) to choose the Orbit
workspace folder. Leave **Allow Orbit file inspection and writes outside this
folder** off to limit those AI file operations to the chosen folder. Turn it on
when you want Orbit to inspect or propose edits elsewhere. This does not remove
the existing review and approval for file writes or risky commands. Manual
terminal navigation and commands already use their own shell and approval flow.
New settings apply to the next Orbit task; a pending task keeps its original
access boundary.

Source runs and the optional Telegram bot can still use environment variables:

```env
AI_WORKSPACE_ROOT=D:\Projects\riftshell
AI_ALLOW_OUTSIDE_WORKSPACE=false
AI_APPROVAL_TIMEOUT_MINUTES=30
AI_COMMAND_OUTPUT_LIMIT=3500
```

`AI_APPROVAL_TIMEOUT_MINUTES` expires pending **Telegram bot** approvals after
30 minutes by default; desktop Orbit does not use that timer.
`AI_COMMAND_OUTPUT_LIMIT` trims **Telegram bot** messages and review previews
to about 3,500 characters by default; it does not cap the desktop terminal.
Provider request timeouts are separate: Groq defaults to 30 seconds and Ollama
to 120 seconds (`GROQ_TIMEOUT_SECONDS` and `OLLAMA_TIMEOUT_SECONDS`). Advanced
users of a packaged app can set those as Windows environment variables before
launching RiftShell.

## Optional Telegram assistant

Configure the bot and an allowlist:

```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_ALLOWED_USER_IDS=your_numeric_telegram_user_id
TELEGRAM_ALLOW_UNLISTED_USERS=false
```

You can also configure this from **Workspace Settings > Controls** in the desktop app.
The bot token is stored in the OS credential manager; allowed user IDs remain in
desktop settings. Enable **Telegram control** there to start the bot with RiftShell
and show the connection confirmation.

Start the Telegram layer separately when running without the desktop app:

```powershell
py run_ai_bot.py
```

Available flows include natural-language requests, direct RiftShell commands, screenshots, pending approvals, and approve/deny controls. Do not enable unlisted users on a machine that contains sensitive data.

## Shell power, when you want it

Unprefixed input goes straight to a real PowerShell session, so everything you already know works:

```text
git status
Get-ChildItem | Where-Object { $_.Length -gt 1MB } | Sort-Object Length
python -m pytest -q
npm run build
```

RiftShell's own features live behind `/` so they never shadow real executables:

```text
/health
/checkpoint create before-refactor
/rollback latest
/runs
```

## How it fits together

```mermaid
flowchart LR
    Bar[Unified input bar] -->|plain text| PTY[PowerShell over ConPTY]
    Bar -->|/slash| Control[Slash control plane]
    Bar -->|@orbit| Planner[Orbit planner]
    Planner --> Tools[Native tool loop]
    Tools --> Taint[Taint tracker]
    MCP[MCP servers] --> Tools
    Tools --> Policy[AST risk policy]
    Taint --> Policy
    Policy -->|approved| PTY
    Policy -->|approved diff| Writer[Atomic writer]
    Writer --> Checkpoints[(SHA-256 checkpoints)]
    Planner --> State[(SQLite WAL run state)]
    Policy --> Audit[(Hash-chained audit log)]
    PTY --> Job[Job Object: kill-on-close]
    MCP --> Job
    Providers[Gemini / Groq / Ollama] --> Planner
    Control --> Checkpoints
    Control --> State
    Control --> Audit
```

Orbit is an assistant layer over a real terminal. Every effect passes the same policy engine and lands in the same audit log, checkpoint store and run history.

## Project structure

```text
RiftShell/
|-- main.py                 # Desktop entry point
|-- run_ai_bot.py           # Optional Telegram entry point
|-- ai/
|   |-- providers/          # Gemini (google-genai) / Groq / Ollama adapters
|   |-- runtime/            # Tool loop, memory, envelope parsing, SQLite run state
|   |-- security/           # AST policy, taint tracking, hash-chained audit
|   |-- checkpoints.py      # SHA-256 time-travel checkpoints and rollback
|   |-- mcp_client.py       # Model Context Protocol stdio client
|   `-- workspace_tools.py  # Typed read_file / edit_file / run_shell ... tools
|-- core/                   # Slash router, native terminal, Job Objects, command blocks
|-- ui/                     # PySide6 workspace, terminal sessions, Orbit panel
|-- evals/                  # Quantitative benchmark suite and CI gates
|-- commands/  plugins/     # Built-in and plugin commands
|-- tests/                  # Unit, integration and eval-gate tests
|-- pyproject.toml          # ruff / pytest configuration
|-- requirements.txt        # Python dependencies
`-- README.md
```

## Build a plugin

Create `plugins/<plugin_name>/plugin.py` and expose a `plugin` object:

```python
from core.base import BaseCommand, CommandResult
from core.plugin_base import BasePlugin


class FocusCommand(BaseCommand):
    name = "focus"
    aliases = ["f"]
    description = "Start a focused work session."
    usage = "focus [minutes]"

    def execute(self, ctx, args):
        minutes = args[0] if args else "25"
        return CommandResult(output=f"Focus session: {minutes} minutes")


class FocusPlugin(BasePlugin):
    name = "focus-tools"
    version = "1.0.0"
    description = "Focused developer workflow commands"

    def register(self, registry):
        registry.register(FocusCommand())


plugin = FocusPlugin()
```

Restart RiftShell after adding or changing a plugin. Run `plugins` to inspect loaded and failed extensions. Registered plugin commands also become available to Orbit through the shared command catalog.

## Development and verification

The Windows desktop runs existing RiftShell commands and persistent PowerShell
commands in one terminal, with automatic routing and shared output. See the
[native terminal guide](docs/native-terminal.md) for dependency setup, Orbit
integration, manual acceptance checks, and current compatibility limits.

Run the test suite:

```powershell
py -m pytest -q
```

Lint and compile-check:

```powershell
py -m ruff check .
py -m compileall -q ai core ui commands plugins tests evals
```

Run the quantitative benchmarks:

```powershell
py -m evals.run_evals
```

Current coverage includes provider selection and native tool calling, the AST risk policy, taint tracking and prompt-injection resistance, hash-chained audit verification, durable run state, SHA-256 checkpoints and rollback (including conflict and corruption handling), Windows Job Object process-tree termination, the MCP client against a real stdio server, workspace inspection, stale-review protection and transactional writes.

## Roadmap

- resumable agent runs from durable state
- reusable parameterized workflows
- WSL, SSH, and Docker execution targets
- capability-based plugin permissions
- packaged Windows installer and update channel
- optional team workflow sharing

## License

PolyForm Noncommercial License 1.0.0 — free for personal, educational, and noncommercial use. Commercial use requires permission. See LICENSE for full terms.

## Author

Created by **Sanu Sharma** — [sanusharma.dev](https://sanusharma.dev)

---

<div align="center">

**Built for Windows. Designed for developers. Ready to automate.**

</div>


### NVIDIA NIM / Nemotron

In **Settings**, select **NVIDIA NIM**, save your API key, and enter the model ID
available on your endpoint (for example `nvidia/nemotron-3-ultra-550b-a55b`).
Model IDs are free text: changing/deprecating a model does not require a code update.
Keys use the existing OS credential store, never QSettings.

For environment/Telegram setup:

```dotenv
AI_PROVIDER=nvidia
NVIDIA_API_KEY=your-key
NVIDIA_MODEL=nvidia/nemotron-3-ultra-550b-a55b
NVIDIA_BASE_URL=https://integrate.api.nvidia.com/v1
NVIDIA_TIMEOUT_SECONDS=120
NVIDIA_THINKING=auto
```

With `AI_PROVIDER=auto`, include `nvidia` in an explicitly configured
`AI_PROVIDER_ORDER`. When no order is supplied, a configured NVIDIA key and model
add it automatically. Custom/self-hosted OpenAI-compatible NIM base URLs are supported.

Thinking settings: `on` / `off` sends `chat_template_kwargs.enable_thinking`;
`auto` disables it for exact trivial requests (`ls`, `dir`, `pwd`, `git status`)
and otherwise uses the endpoint default; `default` leaves it entirely to the endpoint.
Local command routing may answer trivial commands without a model request.
For endpoint-specific options, `NVIDIA_EXTRA_BODY` accepts a JSON object;
it cannot override the selected model, messages, tools, streaming or token budget.
Set thinking to `default` when supplying a different reasoning control in extra body.
Options vary by endpoint; unsupported options are reported through normal provider errors.
See [NVIDIA's Nemotron deployment guide](https://github.com/NVIDIA/TensorRT-LLM/blob/main/docs/source/deployment-guide/deployment-guide-for-nemotron-3-on-trtllm.md).

Reasoning fields and `<think>` blocks are separated before action parsing and stream
into the existing live monitor and the terminal's Orbit drawer in muted text.
Native tool fragments are assembled by index; incomplete, malformed, duplicate-ID,
or token-truncated batches do not execute. Pure inspection batches run with up to
four concurrent workers; mixed batches stay ordered, preserving edit review and
command approval. Existing exact-match `edit_file` and line-numbered `read_file`
remain available. Request headers, finish reasons, provider errors and per-tool
outcomes feed the existing monitor. Token usage is recorded when the endpoint supplies it.
Cancellation is checked between stream chunks; a stalled connection remains bounded
by the configured transport timeout.
