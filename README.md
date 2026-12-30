# Crew Chief

A Mac app that turns a rough request into an approved spec, a tiered step plan and hidden acceptance tests, then builds it with a relay of short coding sessions.

Local models do most of the building at no cost. A frontier model plans the work, writes the tests the workers never see, and takes over a step only after a cheaper model has failed it twice.

```mermaid
flowchart LR
    A[Your request] --> B[Claude clarifies and writes the spec]
    B --> C[Plan with steps tagged local, low or frontier]
    B --> D[Hidden acceptance tests, locked away from workers]
    C --> E[A worker builds one step in a fresh session]
    E --> F{Step check and full suite pass?}
    F -- yes --> G[Commit and move to the next step]
    F -- "no, twice" --> H[Move the step up one tier]
    H --> E
    G --> I{All steps done?}
    I -- no --> E
    I -- yes --> J[Hidden tests and a final review]
    D --> J
```

## Why it is built this way

- **Cheap first.** Steps go to a local model by default. The planner sends a step straight to a frontier model only for things like new algorithms, concurrency or security. Two failures on a tier move a step up one.
- **Tests the workers cannot see.** Acceptance tests live outside the project and are locked while a worker runs, which is meant to keep workers from coding to the test.
- **Nothing counts until it is verified.** A step passes only when files changed, its own check passes and the full suite passes. Each verified step is a commit, and a stopped run resumes from the last one.
- **A spending cap.** Each run stops at $10 by default.
- **Your models, your endpoints.** Nothing about models or addresses is fixed in the code. See "Any model, any endpoint" below.

## Requirements

- macOS. The app stores keys in the Keychain and installs as a Mac app.
- The Claude desktop app, signed in. Planning calls go through it, and it installs the page as an app.
- Claude Code (`claude` on your PATH). Workers run through it, including local models.
- Python 3.10 or later, with pytest for Python builds.
- Optional: a local model server with an OpenAI or Anthropic style API, such as LM Studio, Ollama or llama.cpp.
- Optional: the Codex CLI for OpenAI models and the Gemini CLI for Gemini models.
- Optional: Node.js, for JavaScript builds and for this repo's smoke tests.
- Optional: Chrome or another Chromium browser, for the screenshot review of builds that have a web UI.

## Quick start

1. Clone the repo and build the app page:

   ```
   git clone https://github.com/super-jae/crewchief.git
   cd crewchief
   python3 build.py
   ```

   This writes `dist/index.html`, a single page with the engine bundled inside.
2. In the Claude desktop app, publish `dist/index.html` as an artifact and choose **Install as app**.
3. Open Crew Chief and click **Allow and start**. It asks for full access so it can write project files, keep keys in your Keychain and start builds. On first start it installs the engine into `~/CrewChief/engine`.
4. Open **Settings** and choose a model for each tier. Local servers that are running are found on their own.
5. On **Build**, type what you want and answer the questions.

If your Claude plan does not offer **Install as app**, you can still run the engine from Terminal on a project folder that has a `.relay/relay.json`. See "From Terminal" below.

## How it works

1. **Request.** Type or dictate what you want. In the installed app window, use macOS dictation (press Fn twice); Claude's own dictation works only in its main window.
2. **Clarify.** Claude asks up to 5 questions whose answers change what gets built.
3. **Approve.** Claude writes the spec, the assumptions and plain-English acceptance checks (C01, C02, ...). Edit them or ask for a revision.
3a. **Example check.** Claude writes a standard-library Python script that recomputes every concrete value in the spec (timestamps, offsets, totals, example outputs) without the project, and the app runs it with `python3 -I` in `~/CrewChief/tmp`. Values that disagree are corrected once, automatically, and the spec screen says what was checked and fixed. The plan's step texts get the same check.
4. **Plan.** Claude writes the steps, tags each one `local`, `low` or `frontier`, and writes acceptance tests. The tests are saved in `~/CrewChief/acceptance/<project>`, outside the project, and workers are denied reads there.
4a. **Edit steps.** On the plan screen you can change any step's tier or text before starting.
5. **Build.** The engine (`~/CrewChief/engine/relay.py`) runs detached, one fresh session per step. A step passes when files changed, its own check passes and the full suite passes. Two failures on a tier move it up one tier. With strict step checks (on by default), a step that completes an acceptance check must also pass that check's hidden tests; the worker sees only the check's name and the assertion message. After the last step the hidden tests run; a failed check reopens the step that owns it, once, on the frontier tier.

   **Outside problems don't cost attempts.**
   - The hidden tests folder is locked (`chmod 000`) whenever a worker runs, so no tool a worker has (Read, `python3 -c`, a Codex sandbox) can open it. The engine unlocks it only to run the tests itself, and again when the run ends.
   - Before each attempt on a local model the engine checks that the server answers. If it doesn't, the run shows "Waiting for server" for up to 15 minutes and carries on when it's back. If the server drops partway through a session, that session's half-done work is undone and the attempt isn't counted.
   - If a hosted model's CLI is signed out, has a bad key or hits its usage limit, the run pauses with that message instead of escalating. Fix it, then Resume.
   - Stopping a run, or resuming after a crash, sets any half-finished changes aside in a git stash, so the step restarts from its last verified commit. Nothing is deleted: `git stash list` shows them.
   - Each run has a $10 spending cap by default (Settings). Planning calls go through your Claude plan in the app and aren't counted toward it.

   **Screens.** For a build with a web UI (Streamlit, Flask, a static page on localhost), Claude's spec includes a UI section that makes every design decision: layout, each table's columns and their order, colors that read in light and dark mode, and the empty, error and partial states. It also lists review states, each reachable from an address alone (for example `/?company=NiCE`), and the command that starts the app on `{port}`. The planner puts screens in their own steps with verify `ui`, and sends them to frontier by default (Settings, Screens). After such a step's tests pass, the engine starts the app, opens every review state in headless Chrome (or Chromium, Edge, Brave) in light and in dark mode, and the frontier model judges the screenshots against the UI section with only a Read tool. Its problems go back to the worker as the failure report; a frontier screen step gets two tries so it can act on the review. With no browser the review is skipped and logged, never failed. Screenshots are kept in `.relay/ui/<step>-try<n>/`, and `relay.py screens` takes them by hand.

The Runs view and the menu bar item show progress, and you get a notification when a run finishes, fails, pauses or needs you.

## Changing an existing project

Choose **Change an existing project** on the Build screen and give the folder of a git repository on your Mac.

1. **Check.** Crew Chief reads the repo's tracked files and manifests, guesses its test command (pytest with its own `.venv`, `npm test`, `go test`, `cargo test` or `make test`; you can edit it) and runs those tests once in a throwaway copy of the last commit. They must pass: every step is judged against them. Narrow the command if some tests already fail.
2. **Clarify, spec, plan.** Claude picks the files the change touches and reads them, so the spec says what the code does now, what changes and what must not change. Steps change code in place and follow its style.
3. **Build.** The relay works in a git worktree under `~/CrewChief/projects/<slug>` on branch `crew-chief/<slug>-work`. Your folder, your current branch and any uncommitted changes are never touched. Crew Chief's working files go in `.crew-chief/` in that copy, so your own `CLAUDE.md`, `PLAN.md` or `.gitignore` stay as they are; its ignores go in the repo's local `.git/info/exclude`. Your `.venv`, `venv` or `node_modules` are linked in, not copied.
4. **Result.** When the hidden tests pass, the change lands as one commit on branch `crew-chief/<slug>`, on top of the commit you started from and without Crew Chief's files. The Runs view shows how to review it, merge it and remove the working copy.

Limits: hidden checks are pytest (Python repos and any other language, run as a user would) or node:test (JavaScript). TypeScript projects are checked through their built output or commands. Only committed work is included. Secrets in untracked files such as `.env` aren't copied.

## Crew Chief Muse

A second app built from the same page (`python3 build.py` writes `dist/index.html` and `dist/muse/index.html`). Its only local model is Meta's Muse Glimmer 1.5 on Muse Inference; Low-cost and Frontier work as in Crew Chief. It keeps its own workspace in `~/CrewChiefMuse`, so the two apps never share settings or projects (API keys are shared through the Keychain).

- **Built-in bridge.** Muse Inference serves OpenAI-style chat completions; Claude Code needs the Anthropic Messages API. `engine/muse_bridge.py` translates between them with the standard library only: streaming, tool calls and tool results, images, token counts, and errors in Anthropic's shape. The engine starts it on a background thread (port 8012, or any free port) when a build needs Glimmer. No LiteLLM or other proxy is needed.
- **Reasoning strength by step.** Glimmer reads its effort from a "Reasoning strength:" line in its system prompt. The bridge sets it from the step's difficulty (low, medium, high) and the engine raises it one level on each retry before a step escalates. Settings can fix it at one level instead.
- **Tuned defaults.** 60-minute sessions, 120,000-token context, and a planning rubric that tells Claude the local model is a dense 30B model at about 10 tokens a second: fewer, complete steps, honest difficulty ratings, and acceptance checks spread across the steps that finish them.
- **Lean history.** Glimmer's reasoning is counted but not sent back to Claude Code as thinking blocks, so later turns resend less.
- **Metrics.** While a build runs, the bridge serves Prometheus-style counters at `http://127.0.0.1:8012/metrics` (requests, output and reasoning tokens, prompt and cached tokens, time to first token).
- **Settings:** Muse Inference's address (default `http://localhost:8010`), the model id (found automatically) and a **Test Glimmer** button that sends one tool-calling request through the bridge.

Run the bridge on its own with `python3 engine/muse_bridge.py --upstream http://localhost:8010/v1 --port 8012`, or check the path with `--check`.

## Models and keys

- Clarify, spec, plan and test writing use your Claude plan through the app (no API key).
- Building is local-first. Local servers on ports 8000, 1234, 11434 and 8080 (or any address you add) are found automatically, and the first local model becomes the Local tier. The planner tags steps local by default and sends a step to frontier only for new algorithms or math, concurrency, security, or a decision the spec left open; a step that fails twice escalates on its own. Low-cost is empty by default, so its steps go to local.
- Workers run through Claude Code (Claude models, or local servers such as LM Studio, Ollama and llama.cpp through `ANTHROPIC_BASE_URL`, or through the built-in bridge when a server speaks only the OpenAI API), Codex CLI (OpenAI) or Gemini CLI.
- OpenAI and Gemini keys are saved in the macOS Keychain under the service `CrewChief`. The engine reads them only when it starts a worker that needs them, and passes them to that process alone.
- Settings live in `~/CrewChief/settings.json` and never hold keys.

## Any model, any endpoint

Nothing about models or addresses is fixed in the code. There are three ways to bring your own:

- **Local servers.** Start any server and open Settings. Servers on the default ports are found on their own, and you can add any other address by hand. A server that speaks the Anthropic Messages API is used directly. A server that speaks only the OpenAI chat API is reached through the built-in bridge (`engine/muse_bridge.py`).
- **Hosted accounts.** Save an OpenAI or Gemini key in Settings and choose from the models that account lists.
- **Custom models.** For anything else (a gateway, a proxy, another provider), add a `custom_models` block to `~/CrewChief/settings.json`. `settings.example.json` shows the shape. An entry whose name starts with `local:` is offered for the Local tier; any other name is offered for Low-cost and Frontier.

Secrets never go in a file. In a model's `keys`, `keychain:<name>` reads the macOS Keychain (service `CrewChief`) and `env:<NAME>` reads an environment variable.

## Folders

```
~/CrewChief/
  settings.json
  engine/                 relay.py and templates, installed and updated by the app
  projects/<slug>/        SPEC.md, PLAN.md, DECISIONS.md, HANDOFF.md, the code, and .relay/
  acceptance/<slug>/      hidden acceptance tests
```

Each project's `.relay/` holds `relay.json` (models and tiers), `plan.json` (per-step tier, check, verification, checks covered), `status.json` (live progress), `run.log` and `logs/` (one record per session, plus `runs.jsonl` and `decisions.jsonl`).

## From Terminal

```
python3 ~/CrewChief/engine/relay.py status --project ~/CrewChief/projects/<slug>
python3 ~/CrewChief/engine/relay.py run    --project ~/CrewChief/projects/<slug>
python3 ~/CrewChief/engine/relay.py review --project ~/CrewChief/projects/<slug>
python3 ~/CrewChief/engine/relay.py screens --project ~/CrewChief/projects/<slug>   # screenshots of the review states
```

Long runs started from Terminal don't depend on the app at all.

## Development

```
python3 -m pytest -q engine/tests      # engine, with a fake Claude CLI
python3 build.py                       # bundles the engine into dist/index.html
node tests/smoke.mjs                   # app logic and app-to-engine config
```

## Not production yet

This is a personal tool for one Mac. Of the 13 production layers it has a frontend, backend logic, local file storage, version control (git per project) and basic error logging. Missing:

- Auth and permissions beyond the Claude sign-in and the app's full-access grant
- Hosting and deployment, cloud and compute, load balancing and scaling
- CI/CD (tests run by hand)
- Security and RLS for shared data: the hidden-test folder is blocked for Claude Code's file tools, but a worker running Python could still read it, so it is not a security boundary
- Rate limiting beyond the per-run spending cap; caching and CDN
- Availability and recovery beyond resuming a run from its last verified step

Other known limits: bridged servers other than Muse Inference, and custom models, are covered by unit tests and a fake server but have not been run against every real server; the screen review sees only what loads from an address, in a 1400x1000 window, so states behind clicks or typing need query parameters, and native desktop windows aren't checked; new projects only; Python and plain JavaScript (not TypeScript); the Codex and Gemini harness flags are configurable in `relay.json` (`harnesses`) because those CLIs change often; spend counts Claude Code's reported cost and estimates OpenAI and Gemini cost from the tokens their CLIs report, at the price per million tokens set in Settings (default $10, an estimate).

## License

MIT. See [LICENSE](LICENSE).
