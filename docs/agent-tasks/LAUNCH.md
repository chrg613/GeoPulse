# Launching the parallel agent tasks

The current chat cannot start processes inside your Mac terminal. These are ready-to-run task briefs for whichever local CLI coding agents you have configured.

## One-time local setup

Extract the starter ZIP, open Terminal in the `geopulse-starter` directory, and run:

```bash
cp .env.example .env
git init
git add .
git commit -m "chore: bootstrap GeoPulse foundation"
```

If Git asks for identity, configure your Git name/email before committing.

## Recommended parallel split

Run each agent in its own Git worktree. That keeps file edits isolated and prevents the agents from overwriting one another.

```bash
git worktree add ../geopulse-agent-osm -b agent/osm-ingestion
git worktree add ../geopulse-agent-score -b agent/accessibility-scoring
git worktree add ../geopulse-agent-valhalla -b agent/valhalla-spike
```

Then open three separate terminal tabs/windows:

**Agent 1 — OSM ingestion**

```bash
cd ../geopulse-agent-osm
```

Give the agent the complete contents of `docs/agent-tasks/01-osm-ingestion.md` and tell it to follow `AGENTS.md`.

**Agent 2 — scoring core**

```bash
cd ../geopulse-agent-score
```

Give the agent the complete contents of `docs/agent-tasks/02-accessibility-scoring.md` and tell it to follow `AGENTS.md`.

**Agent 3 — Valhalla routing spike**

```bash
cd ../geopulse-agent-valhalla
```

Give the agent the complete contents of `docs/agent-tasks/03-valhalla-client-spike.md` and tell it to follow `AGENTS.md`.

Use your configured CLI command to start each agent (for example, `codex` or `claude`, if installed and authenticated). Do not run two agents in the same worktree.

## Review before integration

Do not merge all three branches automatically. For each branch:

1. Ask the agent for its exact test output and a summary of files changed.
2. Inspect the diff with `git diff <base-branch>...HEAD` from that worktree (use the initial branch name you recorded after `git init`).
3. Confirm it stayed inside its ownership boundary.
4. Run its tests and the full project's tests.
5. Merge only after review. Resolve shared-interface questions deliberately rather than letting agents decide independently.

The coordinating developer owns final integration. In particular, agree on the scoring input schema and routing matrix contract before connecting the modules.
