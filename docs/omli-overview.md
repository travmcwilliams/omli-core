# OMLi overview

This page is a short summary of OMLi for the dashboard chat to search. Each section opens with its answer. The README has the full detail.

## What OMLi is

OMLi is the Open Model Local integrator. OMLi runs language models inside deterministic gates. OMLi records every step in an append-only artifact chain. OMLi keeps domain logic in YAML packs.

## Who OMLi is for

OMLi is for engineers building agent or LLM workflows who want a model that is never the first or last decision-maker, workflow state they can query from a log, and an audit trail nobody can quietly rewrite.

## The five rules of OMLi

OMLi has five design rules: 1) a generic core, with domain logic in packs; 2) deterministic gates before and after every model call; 3) the artifact chain is the state machine; 4) artifacts are immutable and append-only; 5) no agent rewrites its own memory.

## OMLi packs

An OMLi pack is a YAML file holding the domain-specific parts: prompts, thresholds, required output fields and model selection. Changing a pack changes behavior without touching the code under omli/. To add a domain, add a pack.

## OMLi gates

OMLi wraps model calls made through Agent.run in two gates. The pre-gate decides whether the model may run at all. The post-gate checks the output's required fields and score floors. If either gate refuses, nothing is written.

## The OMLi artifact chain

OMLi records work as a chain of artifacts: CanonicalInput, Spec, DecisionRecord, WorkResult, OutcomeRecord. Questions like "is this done?" are answered from the chain itself. A change is a new successor artifact that links to its predecessor; nothing is edited in place.

## The OMLi model registry

OMLi names models only in a model registry. Packs pick a model by its model_id. This install's local model is the registry entry local-qwen35-2b, in packs/backlog/registry.yaml.

## The OMLi dashboard

The OMLi dashboard runs at http://127.0.0.1:8087 after you sign in. It has the Mind page and the tools in its top toolbar: planning boards, intake, backlog, decisions, theater, recall, Studio, operations and comms. Its data stays in var/ inside the install.

## The OMLi chat

The OMLi chat answers from this page and the README, using a small local model (Qwen 3.5 2B through KoboldCpp). Answers are short. Nothing you type leaves this computer. On an older CPU an answer can take a few minutes.

## Starting and stopping OMLi

Start OMLi with its desktop icon. It checks the model files, starts the model on 127.0.0.1:5011 and the dashboard on 127.0.0.1:8087, then opens the browser. Keep its window open while you use OMLi. To stop OMLi, close that window; it stops both.

## OMLi security on this computer

Is your data safe? OMLi listens on 127.0.0.1 only, so other computers cannot reach it. The dashboard needs your admin sign-in. The model only accepts calls carrying a key that setup made for this install, stored encrypted for your Windows user.

## Adding your own projects to OMLi

OMLi lists projects in packs/projects.yaml, which ships with only the hub itself. Add an entry there for each of your own project folders.

## OMLi agent subscriptions

OMLi can also drive agent tools you already subscribe to: Claude (Claude Code), Grok (Grok CLI) and Codex (OpenAI Codex CLI). Choose any, all or none during setup. OMLi tries Claude first, then Codex, then Grok for agent tasks; the chat keeps using the local model.

## Uninstalling OMLi

To uninstall OMLi, close its window, delete the install folder, and delete the desktop icon. Setup makes no registry entries, PATH changes or services, so nothing else is left behind.
