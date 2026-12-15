---
name: council
description: "Convene a 3-model flex-delegation Council for review/feedback."
version: 0.2.0
author: Giorgio De Trane
---

# Council (Flex Delegation)

Trigger this when the user says `council` or asks for a multi-model review, audit, or second-opinion debate.

## Pre-Flight

Before convening a review/audit council:
- Address known issues, fix obvious failures, and run relevant local checks/tests first so delegates evaluate the updated implementation (skip fixes only if the user explicitly wants to discard the current approach and explore new ideas).

## Step 1 — Confirm Composition & Tools (`clarify`)

If the user explicitly named all 3 delegates (and their tool scope), proceed directly without asking. Otherwise, ask **one** `clarify` form proposing the **Free 3-model default ($0)** and letting the user override:

1. **Council members (3 delegates):**
   - **Fast Multi-Vendor Council (Recommended):** `fast-worker` (DeepSeek Flash) + `hydrogen-worker` (Gemini 4 Hydrogen) + `astra-reviewer` (GPT-6.3 Astra, `read-only`).
   - **Deep Frontier Council (3 vendors, high effort):** `neon-deep` (Gemini 4 Neon) + `deep-architect` (Claude Opus 5.5) + `astra-reviewer` (GPT-6.3 Astra, `read-only`).
   - **Local Council ($0):** `local-worker` (Qwen 3.5 32B via Ollama) + `fast-worker` + `astra-reviewer`.
   - *(User can pick `Other` to name any 3 routes, aliases, profiles, or `<provider>/<model>` targets — define ephemeral `scope="session"` routes via `flex_delegation` if needed.)*
2. **Tool policy for delegates:**
   - **`read-only` (Recommended for reviews/feedback)** — inspection only; blocks edits, shell writes, and write MCPs.
   - **`read-only-with-shell`** — blocks file edits and write MCPs, allows read-only shell commands (`git diff`, `pytest`, etc.).
   - **`no-mcp`** — local file/terminal/web only.
   - **`full`** — full parent toolset.

If a requested delegate is unavailable or fails to route, report it rather than silently substituting another model.

## Step 2 — Run 3 Delegates in Parallel

Launch all 3 delegates in **one** parallel `delegate_task` batch with the exact same brief, relevant context/paths, and chosen `policy`:
- Tell each delegate explicitly in `context` what its tool policy allows so it never wastes turns on blocked calls.
- For code/PR reviews, ask each delegate for:
  1. Concrete findings (bugs, regressions, design risks, missing tests) grounded in exact files/lines.
  2. A **score out of 10** (`X/10`).
- **Never edit files while a delegate is still reviewing the same checkout.**
- If the user marks a delegate non-blocking, treat a late result as feedback without recording its score.

## Step 3 — Synthesize, Act, and Iterate

- Cross-check every finding against the actual code/facts before agreeing or fixing — never blindly apply conflicting suggestions.
- Summarize useful findings, disagreements between delegates, and recommended next steps.
- If you agree with actionable fixes and have authorization to edit, apply them, re-run verification checks, and start a fresh **Round N+1** review until delegates are satisfied.
- **Fight scope creep:** reject nice-to-have refactors outside the task's goal across rounds.

## Reporting Format

For scored code reviews, include this table — in the **PR description** (before any model/harness footer; edit the PR body, do not add a separate comment) if a PR is open, or in your final reply if there is no PR:

```markdown
## Council review

Rounds: 2

| Delegate | Round 1 | Round 2 |
| --- | --- | --- |
| fast-worker | 7/10 | 9/10 |
| hydrogen-worker | 8/10 | 9/10 |
| astra-reviewer | 7/10 | 9/10 |
```

If a delegate gives no score, write `no score` — never invent one.

## Optional: Nested Free Mini-Council (Depth 1 → Depth 2)

Only when the user explicitly asks for a **nested** free mini-council (or inside a large autonomous subsystem task where you want to shield main chat context):
- Spawn **one** depth-1 `target="free-orchestrator"` (`policy="free-orchestrator"`).
- Instruct it to fan out to **free** depth-2 workers (`local-worker`, `policy="read-only"`), synthesize their findings, and return a single concise verdict + scores.
- `flex-delegation` hard-blocks any paid target inside nested `delegate_task` calls, guaranteeing $0 nested spend.
