# OMLi

**Open Model Local integrator.** A small Python core that runs language models inside deterministic gates and records every step as an immutable, append-only chain of artifacts.

> **Status: v0.3, early.** One maintainer. Tested in CI on Linux, macOS and Windows with Python 3.10 and 3.12 ([CI runs](https://github.com/travmcwilliams/omli-core/actions/workflows/ci.yml)). At least 1,549 tests pass on each of those six runners; the exact count differs by a few between operating systems. Read [Trust model and limitations](#trust-model-and-limitations) before relying on it.

## Who it is for

Engineers building agent or LLM workflows who want three things a prompt cannot give them:

- a model that is **never the first or last decision-maker** on whether something happens;
- workflow state you can **query from a log**, not reconstruct from an agent's memory;
- a record of what happened that **shows when it has been edited**.

OMLi is a Python library with two core command-line entry points:

- `python -m omli.integrity`: seal and verify a log, and manage signing keys;
- `python -m omli.connections`: a dry run of the connection scope gate.

The repository also has an example script, `examples/walkthrough.py`. There is no hosted service. Two optional local web UIs are described below: the [Mind-map](#the-local-ui-and-the-mind-map) on its own, and the [full dashboard](#the-full-dashboard) (`python -m omli.viz`), which has a [Windows desktop installer](#windows-desktop-install). OMLi runs on your machine with a local model server such as [Ollama](https://ollama.com), or with an OpenAI-compatible endpoint you configure.

## The problem

Most agent code puts the model in charge: it decides what to do, the code does it, and state lives in a conversation or a coordinator's memory. When something goes wrong you cannot answer basic questions. Did the model run? What did it see? Was this input already processed? Has anyone changed the record since?

OMLi moves those answers out of the model and into plain, testable code and an append-only log.

## How it works: five rules

The core is built around five design rules. Each one is code you can read and tests you can run. Where a rule has edges, they are stated here.

### 1. A generic core; domain logic lives in packs

Prompts, thresholds, required output fields and model selection live in YAML packs. The example pack opens with:

```yaml
# Example config pack — domain logic as DATA, not code (Primitive 1).
#
# This is the seam: everything domain-specific (identity, prompt, thresholds, required
# output) lives here. Swapping this file for another vertical's pack changes behavior
# without touching anything under omli/. To add a domain, add a pack like this one.
```

On the gated path (`Agent.run`), models are chosen only through a model registry. The lower-level helpers in `omli.models` (`OllamaModel`, `make_model`) accept a model name from the caller directly.

`tests/test_core_has_no_domain.py` guards this rule with a keyword list. It is a tripwire, not a proof.

### 2. Deterministic gates on both sides of every model call made through `Agent.run`

A pre-gate decides whether the model may run at all. A post-gate checks the output's required fields and score floors before anything is written. If either refuses, nothing is written.

From `examples/walkthrough.py`, which needs no model server:

```text
 CanonicalInput -> Spec
  event pre_gate
  event model_call model=example-local-4b
  event post_gate model=example-local-4b passed=True
  event artifact_written kind=Spec
  event wrote kind=Spec model=example-local-4b
...
 pre-gate, empty payload
  event pre_gate
  event blocked_pre reason=empty payload
  pre-gate block: 0 artifacts written
 post-gate, output missing a required field
  event pre_gate
  event model_call model=example-local-4b
  event post_gate model=example-local-4b passed=False
  event blocked_post reason=missing required field 'missing_field'
  post-gate block: 0 artifacts written
STEP 4: a local-only input never reaches a hosted model
  event pre_gate
  event blocked_pre model=hosted-burst reason=sensitivity-local-only: tags=['local-only'] block provider_kind='openai-compatible'
  local-only block: 0 provider calls, 0 artifacts written
```

The example model ids are placeholders, and EchoProvider stands in for both models. `...` marks lines left out.

**Local-only routing.** An input tagged `local-only` (or `local-only:<scope>`, or a tag your sensitivity policy adds) is refused by any model whose provider kind does not start with `local-`. The refusal happens before the first call and before each escalation, and it applies even when that model's endpoint is on loopback. Separately, a `local-*` registry entry whose endpoint is not loopback is refused for every input.

These checks cover calls made through `Agent.run`. The direct helpers in `omli.models` are not gated.

### 3. The artifact chain is the state machine

Work moves along a fixed chain:

```python
ARTIFACT_KINDS: tuple[str, ...] = (
    "CanonicalInput",
    "Spec",
    "DecisionRecord",
    "WorkResult",
    "OutcomeRecord",
)
```

There is no coordinator and no `workflow_state` field. "Is this done?" and "have we seen this source?" are lookups on the store: `store.is_terminal_done(artifact_id)` and `store.has_source(source_ref)`.

### 4. Immutable and append-only, with linked successors

Artifacts deep-freeze the mappings and lists in their payloads; sets and bytearrays are left as they are. To change something you write a successor that links to its predecessor:

```python
    pred_idx = ARTIFACT_KINDS.index(predecessor.kind)
    succ_idx = ARTIFACT_KINDS.index(kind)
    if succ_idx <= pred_idx:
        raise ValueError(
            f"{kind!r} does not follow {predecessor.kind!r} in the artifact chain"
        )
```

The store has no update or delete method, and writing an id the store already holds raises. Open an existing log with `ArtifactStore.from_log(path)`.

Sensitivity tags only accumulate through `succeed()`, and so through `Agent.run`. The store does not compare tags, so an artifact you build by hand with a predecessor link can carry fewer.

The on-disk log can be sealed with a hash chain over the exact bytes of every record. The seal can optionally be anchored and signed with ed25519. `python -m omli.integrity verify` prints `TAMPERED` and exits 1 when any byte inside the sealed prefix changes.

### 5. No agent rewrites its own memory

The Reflector is the package's only writer of learned "lessons". This is a convention of the call graph, not an enforced boundary: `MemoryStore.append` is public, so any code in the process can call it.

- **Approval.** Every lesson starts unapproved. Approval is an appended marker bound to the sha256 of the lesson's text, so editing an approved lesson withdraws its approval. The latest decision wins, so a later rejection overrides an earlier approval.
- **Consolidations.** A deterministic consolidation's text is rendered from the approved lessons themselves and refuses caller text. A model-written consolidation carries the text it was given and takes effect only after its own approval.
- **Approvers.** An approval records the approver's name. It does not authenticate it.

## Quickstart

You need Python 3.10 or newer. No model server is needed for the walkthrough or the tests.

```bash
git clone https://github.com/travmcwilliams/omli-core.git
cd omli-core
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev,sign]"   # "sign" adds ed25519 signing via cryptography
python examples/walkthrough.py           # under a second; no network, no model server; exits 0
pytest -q                                # run from the repository root; about 40 seconds
```

**Notes:**

- **Use a virtual environment.** Recent Debian, Ubuntu and Homebrew Pythons refuse `pip install` outside one.
- **Upgrade pip first.** An editable install from `pyproject.toml` alone needs pip 21.3 or newer.
- **Setuptools warning.** The editable install may print a `BuildBackendWarning` about folders with the same name as the package. It is harmless.
- **Expected skips.** On Linux and macOS, `pytest` skips one test: the live Ollama test, which is opt-in. On Windows it may also skip a symlink test when the account cannot create symlinks.
- **Don't use `-O`.** The walkthrough checks itself with `assert`, so running it under `python -O` would skip those checks.

The walkthrough shows five things:

1. a full chain;
2. a pre-gate block and a post-gate block, each writing nothing;
3. a local-only input stopped before a hosted model, with 0 provider calls;
4. a sealed log verifying `OK`;
5. an edited copy verifying `TAMPERED`.

In the tampered case the output also prints `anchor: ANCHORED`. That is correct: the anchor covers the sealed head, not the edited copy. That verify step exits 1. Head digests and timestamps differ on every run. Paths print with `/` on Linux and macOS and `\` on Windows.

To use a real local model, install Ollama, pull a model, and point a registry entry at `http://localhost:11434`. Set `OMLI_LIVE_OLLAMA=1` to run the live test. It still skips when no server is reachable or no model is pulled.

## The local UI and the Mind-map

OMLi includes an optional local web UI with one screen in this release: the Mind-map. It needs the `ui` extra: `pip install "omli[ui]"`. Reading dropped PDF, Word and Excel files also needs the `files` extra: `pip install "omli[ui,files]"`.

### Start it

```
omli-ui init      # once: make your own login key
omli-ui serve     # start the server; it prints its address
omli-ui login     # in another terminal: sign the browser in
```

- Run it as `omli-ui`. The same program also runs as `python -m omli.ui`, but Python then loads modules from the folder you run it in, so use that form only in a folder you trust.
- `omli-ui serve` prints the server's address, the Mind-map's address and the data folder.
- `omli-ui login` hands the browser a one-time sign-in link through a page file only you can read, and removes that file when the link expires (30 seconds), so the link never appears on a command line.
- The server listens on 127.0.0.1 only, on port 8765 unless you pass `--port`. There is no option to listen on another address or to turn login off.
- The data folder is `OMLI_HOME` when it is set; otherwise it is `.omli/data` in your home folder, never the folder you start the server in. Boards are kept under `boards/` in the data folder, one append-only log per board.
- Your private login key stays in your home folder, as `ui_login.key` in its `.omli` folder, unless `OMLI_UI_KEY` names another path.

### First run

- Until a login key exists, every page shows the setup page, which names the command that makes one.
- The Mind-map opens on a starter board, "How OMLi works", which a first start writes under `boards/` in the data folder. An existing board of that name is never replaced.
- With no model configured, Ask and Generate, the board reading and the retrieval run are shown switched off, with a line that says how to configure a model.

### Use a model

- Ask, Generate, the board reading, dropped-file sorting and the retrieval summary each make one model call.
- Each call goes through `Agent.run`: a deterministic gate before the model and another after it.
- The model comes from your registry at `models/registry.yaml` in the data folder, from the entry whose `model_id` is `mindmap-assistant`.
- Ask, Generate and the board reading save the board first and read the saved board. The retrieval run reads the ladder as it is on screen, and dropped-file sorting reads only the dropped file.
- Saving a board never calls a model.
- Content tagged `local-only` is refused for a model whose provider kind is not local.

### What the board records

- A save sends the whole board, and the server records only the operations that changed it, in one write. A save that changes nothing writes nothing.
- Restoring a checkpoint appends a restore operation; no earlier operation is changed.
- A checkpoint is recorded only when you ask for one.
- The canvas background is a setting kept in your browser only, not in the board.
- Freehand ink and scratch covers are not in this release.

### Outside requests

- The page loads nothing from another host: its scripts, styles, icons and the Rough.js library ship inside the package.
- The server sends a Content-Security-Policy that allows scripts, connections, images and styles from its own origin only, plus `data:` images and inline styles.
- A board image shows only when it is stored in the board; an image address on another host shows a placeholder, and clicking it opens that address in a new tab.
- Retrieval reads only folders on your project list. Inside them it never reads hidden folders or files, `.git`, files whose names look like keys, certificates, environment files or credential and secret stores (the patterns are in the `mindmap` pack), files over 200,000 bytes, or the data folder. It reads only regular files, and visits each real folder once in a request, so a junction or link loop ends and sources that overlap are read once. In one request it examines no more than 5,000 folders and looks at no more than 2,000 files across all sources, and enters a folder only when its real path is no more than 24 folders below the source; all three limits are in the pack.
- A model call goes to whatever endpoint your registry names, which may be a hosted service.

## The full dashboard

The repository also ships the full OMLi dashboard (`python -m omli.viz`): the Mind page and the tools in its top toolbar (planning boards, intake, backlog, decisions, theater, recall, Studio, operations and comms). It needs the `dashboard` extra and runs from the repository root, which is where it keeps its data (`var/`, not committed).

### Windows desktop install

`setup\Install-OMLi.cmd` sets everything up for one Windows user and puts an OMLi icon on the desktop. You can also download just `setup/Install-OMLi.ps1` and run `powershell -NoProfile -ExecutionPolicy Bypass -File Install-OMLi.ps1`; it then clones this repository itself. It asks for:

1. **An install folder.** The default is `D:\OMLi-user`, or `OMLi` in your home folder when there is no D: drive. It needs about 6 GB free. The code, a private Python, the model and all temporary files go there.
2. **An admin username and password** for the dashboard sign-in. The password is typed twice and not shown.
3. **Which agent subscriptions you have, if any:** Claude, Grok, Codex, all of them, or none (see below).
4. **An icon name**, only if a different OMLi icon is already on the desktop.

What it downloads, each from its official source and checked against a pinned SHA256 before use:

| What | From |
|---|---|
| uv 0.13.10 (installs Python 3.12 for this install only) | GitHub, astral-sh/uv |
| KoboldCpp 1.125.1, CPU build (runs the model) | GitHub, LostRuins/koboldcpp |
| Qwen 3.5 2B, Q4_K_M (about 1.3 GB, Apache-2.0) | Hugging Face, unsloth/Qwen3.5-2B-GGUF at commit f6d5376 |

The icon runs `setup\Start-OMLi.ps1`. It checks both files' checksums again, starts the model on 127.0.0.1:5011 and the dashboard on 127.0.0.1:8087, and opens the browser. Keep its window open while you use OMLi; closing it stops both. The model only accepts calls carrying a key that setup generated for this install, which is stored encrypted for your Windows user (DPAPI) and never written to the repository. The dashboard finds the model through the `local-qwen35-2b` entry in `packs/backlog/registry.yaml`.

Re-running setup is safe: it skips the steps that are already done. Your own projects go in `packs/projects.yaml`, which ships with only the hub itself.

### Agent subscriptions (optional)

Besides the local model, the dashboard can drive agent tools you already subscribe to: **Claude** (Claude Code), **Grok** (Grok CLI) and **Codex** (OpenAI Codex CLI). Choose any of them, all, or none. They run the agent terminals and agent tasks; the dashboard chat keeps using the local model.

- Setup checks each one you choose. If it is installed, setup offers to sign you in with your subscription (`claude auth login`, `grok login`, `codex login`). If it is not installed, setup prints the vendor's install command; install it and run setup again.

  | Tool | Install (from the vendor) |
  |---|---|
  | Claude Code | `irm https://claude.ai/install.ps1 \| iex` |
  | Grok CLI | see https://x.ai/cli |
  | Codex CLI | `npm install -g @openai/codex` (needs Node.js) |

- OMLi does not download, store or see these sign-ins; each tool keeps its own. Work you give one of these tools goes to that vendor under your account.
- Which engine runs what is set in `packs/engine_policy.yaml`. Claude leads; when it is not installed or not signed in, agent tasks fall back to Codex, then Grok. Agent terminals do not fall back: they open with the engine the policy names.
- To choose without being asked, pass `-Engines claude,codex` (or `all`, or `none`).

### What works on a fresh install

Every page in the top bar opens, but some tools need more than this setup provides: Images needs a hosted image model key, Studio needs a local GPU, Sessions and Converse need an agent subscription above, and Forest, Repos 3D and CI/CD show the projects you add to `packs/projects.yaml`. Recall, Emergence and Decisions fill up as you use OMLi.

### Windows security warnings

The setup scripts and the KoboldCpp program are not code-signed, so Windows may warn before running them:

- **A warning on `Install-OMLi.cmd`** when it came from a downloaded zip ("Windows protected your PC", or "Open File - Security Warning"): choose **More info** then **Run anyway**, or **Run**. To avoid it, right-click the zip before extracting, choose **Properties**, tick **Unblock**, then extract.
- **Microsoft Defender** may scan or quarantine `koboldcpp-nocuda.exe`. Setup has already checked it against the pinned SHA256 in the table above; if Defender removes it, run setup again or restore it from Defender's protection history.
- The launcher runs PowerShell with `-ExecutionPolicy Bypass` for its own scripts only; it does not change your machine's policy.

### Uninstall

1. Close the OMLi window (this stops the dashboard and the model).
2. Delete the install folder (for example `D:\OMLi-user`). Everything setup made is in it: the code, Python, the model, keys, settings and logs.
3. Delete the OMLi icon from the desktop.

Setup changes nothing else: no registry entries, no PATH changes, no services. Agent tools you installed yourself (Claude Code, Grok CLI, Codex CLI) are left alone; remove them with their own uninstallers.

## Configuration

| Variable | Purpose |
|---|---|
| `OMLI_HOME` | Root for OMLi's default writes. When unset, the current directory; never the package location. (The local UI is the exception: when unset, it uses `.omli/data` in your home folder.) The one exception is the private signing key (next rows). Explicit path arguments always win. |
| `OMLI_SEAL_KEY` | Where `keygen` writes, and signing reads, the private key. Default `~/.omli/seal.key`, kept outside any project folder so it is not committed by accident. |
| `OMLI_SECRETS_DIR` | Directory for `secret://` files. With neither it nor `OMLI_HOME` set, only `OMLI_SECRET_*` environment variables resolve. |
| `OMLI_CONNECTION_REGISTRY` | The connection registry to use. Lookup order: this variable, then `$OMLI_HOME/packs/connection_registry.yaml` if it exists, then the example shipped in the package. |

The installed package includes four example files in `omli/defaults/`: a pack, two registries and a sensitivity policy. The repository's top-level `packs/` folder has more examples, which are not installed. Put your own packs and registries under `OMLI_HOME` or pass explicit paths.

## Trust model and limitations

Stated here so you do not have to find them.

- **Code in the same process is trusted.** Boundaries catch `Exception`, not `BaseException`. OMLi does not defend against code running alongside it, and the direct model helpers are not gated.
- **The seal covers the sealed prefix.**
  - Records appended after the last seal verify as `OK (+appended, not yet sealed)` until you seal again.
  - Rollback is detected only while the anchor is in use and pinned somewhere an editor cannot change it.
  - Signing proves nothing unless the keyring and public key are pinned the same way.
- **The lessons log is not sealed by default.** Anyone who can write it can append a valid decision marker. You can seal it by passing its path to `python -m omli.integrity`.
- **Approvals are recorded, not authenticated.**
- **Connections are default-deny.** A send or read happens only when all of these hold:
  - the entry was loaded through the registry;
  - the action matches a selected row;
  - every sensitivity tag on the action is allowed for that target;
  - a `secret://` credential resolves.

  Outcomes carry fixed fields only, never text the remote side returned. Messages read from a channel are returned as untrusted content in a separate field and are not scrubbed.
- **The hosted adapter scrubs its API key** from responses in raw, JSON short-escape, `\u`-escape, percent-encoded and HTML numeric-reference forms. Other encodings, such as base64, are not covered.
- **Hosted models are less tested than Ollama.** Every hosted-adapter test runs offline: all but one inject a fake transport, and that one uses the real urllib transport with a faked opener.
- **The domain guard is a keyword list, not a proof.**

## Known issues

- [#1: The hosted adapter has not been run against a real hosted provider](https://github.com/travmcwilliams/omli-core/issues/1)
- [#2: An operating-system error while reading a secret file is not caught, and its message carries the file's path](https://github.com/travmcwilliams/omli-core/issues/2)
- [#3: The API-key scrubber does not cover base64 or other encodings](https://github.com/travmcwilliams/omli-core/issues/3)
- Smaller test and comment fixes are open as [good first issues](https://github.com/travmcwilliams/omli-core/labels/good%20first%20issue) (#4 to #9).

## Project layout

```text
omli/
  artifacts/    the chain, provenance, the append-only store, a derived SQLite index
  gates/        pre-gate, post-gate, escalation, traffic guard
  agents/       Agent (the gated call path) and Reflector (the lesson writer)
  core/         the Router that resolves a pack's model selection against the registry
  integrity/    hash chain, anchor, keyring, ed25519 signing, CLI
  models/       Model Registry and provider adapters (Ollama, OpenAI-compatible)
  connections/  Connection Registry, scope gate, secrets, mail/Slack/HTTP wires, CLI
  packs/        pack schema and loader
  governance/   findings and promotion proposals
  events/       append-only event bus
  defaults/     an example pack, two registries and a sensitivity policy, shipped with the package
packs/          further example packs (not installed)
examples/       walkthrough.py
tests/
```

## Contributing, security and license

- How to propose changes: [CONTRIBUTING.md](CONTRIBUTING.md).
- How to report a vulnerability privately: [SECURITY.md](SECURITY.md).
- License: Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
