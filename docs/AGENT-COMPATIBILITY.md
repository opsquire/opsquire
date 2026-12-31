# Agent compatibility

Researched 2026-12-06 from official docs and official source only. Every fact cites a source key; the keys map to
URLs in [Sources](#sources) at the end. "Unverified" means the fact was not found in an official source then. Agent
CLIs change fast, so check a fact against your version before relying on it.

Opsquire works with any coding agent that runs shell commands ([README: Agents](../README.md#agents)). This page says
what `opsquire ask` and the console need from an agent to start it themselves, which agents have it, and how to add
one.

## What opsquire needs from an agent

The first five are needed for `opsquire ask` to start an agent. Without one of the last three it still runs, with
less.

| Need | Why it matters | Without it |
|---|---|---|
| **Contract**: loads `<home>/AGENTS.md` (an instruction file, a skill, or the ask's instructions) and reads it in full | The contract says how tasks are written, linted and handed over. It is about 60 KB, more than some agents read of an instruction file by default. | The agent works without the rules, or with only the part it read: tasks lint refuses, or hand-overs opsquire cannot use. |
| **Boundary first**: runs `opsquire doctor --boundary` before anything else, and can be stopped if it does not | `opsquire ask` stops the agent at once when its first command is anything else or the check fails. That needs an event stream that shows each command before or as it runs, and the command's own output. | Opsquire cannot see the first step, so a sandbox that does not keep the boundary is found only after the agent acted. |
| **Enforceable sandbox**: denies reading the credentials file and writing the home's `var/`, ideally from an admin policy the user cannot override | The check opens the credentials file and writes into `var/` from the agent's own shell, so only a sandbox around the agent's shell commands passes it. Rules that govern only the agent's own read and edit tools do not. | The check reports `boundary NOT kept` and every ask stops at its first step. |
| **Event stream**: machine-readable, with a session id, each command and its output, the final message and token usage | Opsquire follows the session across turns, shows each command as progress, takes the hand-over lines from the final message and records the tokens. | No boundary enforcement, no progress, no resume and no usage record. |
| **Resume by session id** | An ask is a conversation: the agent's questions, the operator's answers, a reply that forgot its hand-over lines and follow-ups are later turns of the same session. | Every later turn fails with "this agent cannot resume a conversation". |
| **Model flag** (optional) | The console's tiers (quick, default, deep) and the tier split pieces run on. | The agent runs on its own default model and the console offers no tiers. |
| **Usage-limit message with a reset time** (optional), and whether it names a zone | Opsquire records an ask stopped by a usage limit as limited, with when the limit resets. When the message names no zone, the retinue entry says which (`limit_tz`). | A usage limit reads as a plain failure, with no reset time. |
| **MCP client** (optional), with a way to send permission prompts to an MCP tool | Opsquire's approval server (`opsquire approve-server`) is an MCP server: a tool call the operator's settings do not allow waits for the operator, on the terminal or in the console. | Tool approvals and Settings do not reach the agent; a command outside its sandbox fails rather than asks. |

## Which agents have it

Status: **supported** (has a retinue entry and a parser), **possible** (has everything needed, no entry yet), or
**not possible** (names the need that is missing). "Possible, unverified" means a needed fact is unverified; the
status says which.

| Agent | Status | Contract | Boundary first | Sandbox | Event stream | Resume | Model | Usage limit | MCP |
|---|---|---|---|---|---|---|---|---|---|
| Claude Code (`claude`) | **supported** | `CLAUDE.md` hierarchy, `AGENTS.md` only when there is no `CLAUDE.md`; target under 200 lines, files over 4 MiB skipped [C5]; skills `~/.claude/skills/<name>/SKILL.md` [C8]; `--append-system-prompt` [C1] | `tool_use` blocks in `assistant` events, their `tool_result` later in `user` events [C1] | `sandbox.filesystem.denyRead`, sandbox `allowWrite`, `permissions.deny` [C3][C6]; managed `managed-settings.json` (Linux `/etc/claude-code/`) that user settings cannot override [C4] | `-p --output-format stream-json --verbose`: `session_id`, `tool_use` and `tool_result`, `result` with usage and `total_cost_usd` [C1] | `--resume <session_id>` [C1] | `--model` [C2] | `You've hit your session limit · resets 3:45pm`: a time, no zone [C7] | `--mcp-config`, `--permission-prompt-tool mcp__srv__tool` [C1][C2] |
| Codex (`codex`) | **supported** (ships `enabled: false` until its managed profile keeps the boundary, [README](../README.md#agents)) | `AGENTS.override.md` / `AGENTS.md`, 32 KiB combined by default (`project_doc_max_bytes`, which asks raise) [X8]; skills [X9]; `-c developer_instructions=...` [X3] | `item.started` for a `command_execution` item, `item.completed` with its output [X4] | permission profile `filesystem.<path> = "deny"` [X3]; `--sandbox` modes [X1]; `/etc/codex/requirements.toml` [X7] | `exec --json`: `thread.started{thread_id}`, `command_execution{command, aggregated_output, exit_code}`, `agent_message{text}`, `turn.completed{usage}` [X4] | `codex exec resume <SESSION_ID> "<prompt>"` [X1][X2] | `-m/--model` [X2] | `You've hit your usage limit. ... Try again at <time>.`: local time, no zone [X10] | `[mcp_servers]` in config.toml [X1]; an MCP approval tool unverified |
| Cursor CLI | **possible, unverified**: whether its sandbox denies reading a path, and where the shell command sits in its events | `AGENTS.md`, `.cursor/rules/**/*.mdc`, `.cursorrules`, `CLAUDE.md` when enabled; a 102400-byte constant near the rule loader, meaning unverified [CU3] | `tool_call/started` before `tool_call/completed` (with the result); the command's place inside `tool_call` unverified [CU3] | `--sandbox <mode>`, `--allow-paths`, `--blocked-patterns`, `Shell(<cmd>)` allow list [CU3]; `Read(...)` deny syntax unverified; admin policy unverified | `-p --output-format stream-json`: `session_id` on every event, `tool_call`, `result/success{result, usage}` [CU3] | `--resume [chatId]` [CU3] | `--model` [CU3] | unverified | `.cursor/mcp.json`, `--approve-mcps` [CU3]; an approval hook or MCP approval tool unverified |
| GitHub Copilot CLI | **possible, unverified**: its JSONL event schema (session id, commands, usage), and whether its OS sandbox denies reading a path | skills `~/.copilot/skills/`, `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` [CP1]; instruction file names and size limit unverified | `tool.execution_start` and `tool.execution_complete` in the SDK's events [CP6]; that the CLI emits them unverified | local OS sandbox filesystem policy [CP4]; `--deny-tool='read(.env)'`, `--deny-tool='write(PATH)'` [CP1]; `/etc/github-copilot/managed-settings.json` with a managed sandbox floor [CP1][CP5] | `-p --output-format json` (JSONL), schema undocumented [CP1]; SDK events include `assistant.usage` [CP6] | `--resume=<id>`, `--session-id ID` [CP1] | `--model=MODEL` [CP1] | unverified | `~/.copilot/mcp-config.json`, `--additional-mcp-config` [CP1]; `preToolUse` and `permissionRequest` hooks [CP3] |
| Amp (`amp`) | **supported** (ships `enabled: false` until it has run against a real Amp; a sandbox around its shell commands is unverified) | `AGENTS.md` from the working folder up to `$HOME`, `~/.config/amp/AGENTS.md`, `/etc/ampcode/AGENTS.md` [A4]; size limit unverified; skills `~/.config/agents/skills/` [A7] | `tool_use` blocks in `assistant` events, their `tool_result` later in `user` events [A6]; its shell tool is `Bash`, the command in its `cmd` input [A8] | `amp.permissions` allow, reject, ask, delegate (written by the SDK; the settings docs no longer list it) [A6]; `/etc/ampcode/managed-settings.json` [A3]; a sandbox for shell commands unverified | `-x --stream-json`: `system/init{session_id}`, `tool_use`, `tool_result`, `result{usage}`, an error as `result{subtype, error}` [A1][A6]; Claude Code's shape, read by the `claude-stream-json` parser | `amp threads continue T-...` [A2], before `-x` [A8]; SDK `continue: 'T-...'` [A5] | `--model` in the SDK's argv [A5][A6]; the CLI's execute-mode docs mention only `--fast` [A1] | unverified | `--mcp-config` with `-x` [A1]; the `delegate` permission runs an external command to decide [A6]; execute mode exits 1 when a tool call needs approval [A1] |
| opencode (`opencode`) | **supported** (ships `enabled: false` until it has run against a real opencode); a first step other than the check is stopped only after it ran, so its own permission rules must keep the boundary | every `AGENTS.md` from the workspace up, `~/.config/opencode/AGENTS.md`, `CLAUDE.md` fallback [O6]; size limit unverified; `instructions` in config [O5]; skills `~/.config/opencode/skills` [O7] | `tool_use` is emitted when the tool completes, so opsquire sees each command after it ran [O3] | permission rules on `read`, `edit` and `shell`, any deny wins [O4]; `/etc/opencode/opencode.json`, which users and projects cannot override [O5]; no OS sandbox found in docs | `run --format json`: `sessionID` on every event, `tool_use{input, output}`, `text`, `step_finish{tokens, cost}` [O1][O3] | `-s/--session <id>` [O1] | `-m/--model` [O1] | unverified | `"type":"local"` servers [O9]; in `run`, "ask" permissions are rejected unless `--auto` [O3] |
| Aider | **not possible**: no machine-readable output (verified absent), no session ids, no sandbox | none loaded on its own; `--read CONVENTIONS.md` [AI3] | no event stream [AI1][AI2] | `.aiderignore` only, no shell allow list [AI2] | none (verified absent) [AI1][AI2] | no session ids; `--restore-chat-history` [AI2] | `--model` [AI2] | `The API provider has rate limited you. Try again later or check your quotas.`: no reset time [AI4] | none (verified absent) [AI2] |

Notes on the matrix:

- **Cursor CLI** is in transition: its `cursor.com/docs/cli` pages now redirect to another product's docs [CU0],
  while `cursor.com/install` still installs the CLI as `agent` (legacy name `cursor-agent`) [CU1][CU2]. Its facts
  come from strings in the official 2026.12.04 package [CU3], not from a doc page.
- **GitHub Copilot CLI** documents `--output-format json` but not its events; the event names above are the
  official SDK's [CP6].
- **Amp** has been rewritten; its permission settings come from the official SDK [A6]. It needs `AMP_API_KEY` [A1].
- **opencode** moved to `anomalyco/opencode` [O0]; its `run` flags come from source [O1][O3]. Its parser
  (`opencode-json`) reads the boundary check from the first `tool_use`, which opencode emits when the command has
  already run, so the permission rules [O4], ideally in `/etc/opencode/opencode.json` [O5], must deny reading the
  credentials file and writing the home's `var/` for any first step.

## How to add an agent

1. **A retinue entry.** Add it under `agents` in `src/opsquire/data/retinue.json`; its key is the name
   `opsquire ask --agent <name>` takes. A home's own `retinue.json` is laid over the bundled one, so an entry can be
   tried there first. Model ids, provider names and billing words live in the entry, never in code.
   - `argv`: the headless command. Placeholders: `{prompt}`, `{system}` (opsquire's instructions; an agent without a
     system-prompt flag gets them in the prompt, as Codex does), `{home}`, `{main_home}`, `{creds}` and `{var}`
     (the paths its sandbox must deny), `{allowed_tools*}` (the entry's `allowed_tools`, spliced in).
   - `resume_argv`: how to continue a session, with `{session}`. It is appended to `argv`, or put where `argv` holds
     `{resume*}` when the CLI wants it before the prompt (`codex exec resume <id> <prompt>`).
   - `model_argv`: the model flag, with `{model}`. `models` maps the tiers `quick`, `default` and `deep` to an
     `id` and a `label`.
   - `output`: the key of its parser in `PARSERS`.
   - `limit_re`: a regular expression, matched without case, for the usage-limit message in a failed agent's final
     text. Its `at` group is the reset time as a wall clock, its `tz` group the zone when the message names one.
     `limit_tz` is the zone when it does not: `local` for this machine's, else a zone name; UTC when unset.
   - `session_env`: the environment variable the agent sets to its session id in its own shells, so opsquire
     commands from the operator's own chats are attributed to `<name> <session>` when `OPSQUIRE_AUTHOR` is not set.
   - `billing`: `key_env`, the API key variable (set means the ask bills the key, unset the plan), and `plan` and
     `key`, how the console names each.
   - Also `about`, `budget_argv` with `{budget}` (needed by `--strict-budget`) and `tools.approval_argv` with
     `{mcp_config}` (the approval server).
2. **A parser.** A function `(stream, progress, res)` in `src/opsquire/ask.py`, added to `PARSERS` under the
   entry's `output`. It reads the agent's output line by line and sets on the `AskResult`: `session`, `text` (the
   final message, which holds the hand-over lines), `usage` in opsquire's names (`input`, `cache_read`,
   `cache_write`, `output`, `calls`), `cost_usd` when the agent reports one, and `exit_code = 1` when it reports
   an error. It calls `progress` with each command. `parse_claude_stream` and `parse_codex_json` are the models;
   test it against a fake CLI, as `tests/test_ask.py` does with `tests/fake_codex.py`.
3. **Boundary first.** While `res.check_boundary` is set (until one turn of the conversation passes the check), the
   parser looks at the agent's first tool call. Unless it is a shell command for which `boundary_call(command)` is
   true, it sets `res.boundary` to `its first step was ...` and returns at once. When that call's output arrives, it
   sets `res.boundary = "kept"` if the output holds `boundary kept:`; otherwise it sets the reason with the output
   and returns. Returning early makes opsquire stop the agent's process and fail the ask. The output read must be the
   CLI's tool result, never the agent's own words. `claude-stream-json` takes the shell tool's name and the input
   that holds its command from the entry's `tools.shell` (Claude Code's `Bash` and `command` when it has none, so
   Amp's entry names `Bash` and `cmd`). The `text` parser sees no commands, so an agent on it runs
   unchecked: a new agent needs a real parser.
4. **Off until tried.** A new entry ships `"enabled": false` with a `reason` until it has run once against the real
   CLI; the operator turns it on in the home's `retinue.json` with `{"agents": {"<name>": {"enabled": true}}}`. Add
   it to the matrix above as supported, with its key: a test checks that every agent in the bundled retinue is there.

## Sources

- CU0 https://cursor.com/docs and https://cursor.com/changelog
- CU1 https://cursor.com/install
- CU2 https://cursor.com/cli
- CU3 https://downloads.cursor.com/lab/2026.12.04-3564be9/linux/x64/agent-cli-package.tar.gz (`dist-package/index.js`)
- AI1 https://aider.chat/docs/scripting.html
- AI2 https://aider.chat/docs/config/options.html
- AI3 https://aider.chat/docs/usage/conventions.html
- AI4 https://github.com/Aider-AI/aider/blob/main/aider/exceptions.py
- O0 https://github.com/sst/opencode (moved to https://github.com/anomalyco/opencode)
- O1 https://github.com/anomalyco/opencode/blob/dev/packages/cli/src/commands/commands.ts
- O3 https://github.com/anomalyco/opencode/blob/dev/packages/cli/src/run/noninteractive.ts
- O4 https://opencode.ai/docs/permissions/
- O5 https://opencode.ai/docs/config/
- O6 https://opencode.ai/docs/instructions/
- O7 https://opencode.ai/docs/skills/
- O9 https://opencode.ai/docs/mcp-servers/
- CP1 https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference
- CP3 https://docs.github.com/en/copilot/reference/hooks-reference
- CP4 https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/understanding-local-sandboxing
- CP5 https://docs.github.com/en/copilot/how-tos/administer-copilot/manage-for-enterprise/use-managed-settings/deploy-managed-settings
- CP6 https://github.com/github/copilot-sdk/blob/main/nodejs/src/generated/session-events.ts
- A1 https://ampcode.com/docs/cli/execute-mode
- A2 https://ampcode.com/docs/threads
- A3 https://ampcode.com/docs/cli/settings
- A4 https://ampcode.com/docs/customize/agents-md
- A5 https://ampcode.com/docs/sdk
- A6 https://www.npmjs.com/package/@ampcode/sdk (0.1.0-20261206161323-gea60911: `dist/index.js`, `dist/types.d.ts`)
- A7 https://ampcode.com/docs/customize/skills
- A8 https://www.npmjs.com/package/@ampcode/cli-linux-x64 (0.0.1796659234-g42aed8, researched 2026-12-07: `amp --help`,
  `amp threads continue --help`, and the `Bash` tool's `cmd` input in the `amp` binary)
- C1 https://code.claude.com/docs/en/headless
- C2 https://code.claude.com/docs/en/cli-reference
- C3 https://code.claude.com/docs/en/permissions
- C4 https://code.claude.com/docs/en/settings
- C5 https://code.claude.com/docs/en/memory
- C6 https://code.claude.com/docs/en/sandboxing
- C7 https://code.claude.com/docs/en/errors
- C8 https://code.claude.com/docs/en/skills
- X1 https://developers.openai.com/codex/noninteractive
- X2 https://github.com/openai/codex/blob/main/codex-rs/exec/src/cli.rs
- X3 https://developers.openai.com/codex/config-reference
- X4 https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs
- X7 https://developers.openai.com/codex/enterprise/managed-configuration
- X8 https://developers.openai.com/codex/guides/agents-md
- X9 https://developers.openai.com/codex/skills
- X10 https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs
