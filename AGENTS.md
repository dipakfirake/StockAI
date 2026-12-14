# Universal AI Agent Operating Rules

This file is the canonical, tool-neutral rule set for this repository. Claude, Codex/ChatGPT, Gemini/Antigravity, and any other AI agent must read it before planning, searching, editing, or running commands.

## Continuity across AI tools

1. Read `.agents/rules/api-and-infra-limits.md`, `docs/AI_HANDOFF.md`, `docs/SESSION_INTERACTION_AUDIT.md`, `docs/ENTERPRISE_MODULES_AND_ROLES_MATRIX.md`, `docs/CYBERSECURITY_AUDIT_AND_DEFENSES.md`, `docs/SYSTEM_DESIGN_ARCHITECTURE.md`, and `git status --short` at the start of every implementation, debugging, testing, or review task.
2. Analyze `docs/SESSION_INTERACTION_AUDIT.md` before responding to eliminate AI hallucination, preserve exact chronological context, and ensure consistency with past prompt executions.
3. Enforce all current free-tier API & infrastructure limits defined in `.agents/rules/api-and-infra-limits.md` (Fyers v3 REST/WebSocket, Groq Free Tier TPM/TPD/RPM/RPD, Yahoo/Screener.in/News, Oracle Cloud VM, Postgres/Neon, Redis, Nginx) before designing any strategy, background task, or API change.
3. Treat the handoff and session audit as the shared external memory. Do not assume a previous chat, model, or IDE retained private context.
4. Respect and adhere to all architectural patterns (Domain Event Bus, Circuit Breaker, Multi-Tier Cache with Single-Flight Mutex, Prometheus Telemetry) and cybersecurity defenses (Token Bucket Rate Limiting, Idempotency, Risk Guardrails) documented in those specifications.
5. Before making a change, preserve relevant existing work and identify unfinished work, known failures, running services, and test results.
6. Before ending work, update `docs/AI_HANDOFF.md` and append to `docs/SESSION_INTERACTION_AUDIT.md` with: task status, files changed, commands run and results, running services/URLs, known failures, and the exact next safe step.
7. If context is missing, inspect the repository, service status, logs, and test history before changing code. Never invent previous work.

## Required engineering workflow

For every task that uses tools or changes code:

1. Establish the baseline: inspect the handoff, working tree, relevant logs, and running services.
2. Analyze the full affected path (UI, API, data, background jobs, database, and authentication where applicable) before editing.
3. Fix the root cause, not only the visible symptom. Preserve existing working features.
4. Add or update focused automated tests for every bug fix or new business rule.
5. Run proportionate verification. For product changes, run all applicable checks:
   - backend unit tests;
   - Python syntax/static checks;
   - frontend type check and production build;
   - API smoke tests against the running stack;
   - browser/manual UI verification for user-facing changes;
   - performance timing when a data, search, chart, or dashboard path changes;
   - **Mandatory 11-Trading-Day Zero-Lookahead Walk-Forward Validation:** Whenever any prediction model, screener gate, chartist rule, F&O strategy, or profit-quality logic is added or updated, you MUST run a zero-lookahead 11-trading-day walk-forward replay on real historical market prices (taking only data available up to each historical decision day `T` and comparing against realized `T+1..T+11` prices) to prove real-world profit/win-rate behavior and prevent fake or overfitted predictions. This validation MUST explicitly verify multi-factor alignment across **technicals/chart structure, fundamentals, news/corporate-event sentiment (good or bad), and macro/inflation/VIX regime conditions**.
6. Report failures honestly. Do not claim a system is running, live, accurate, or tested without evidence.

For prose-only requests, do not run unrelated destructive or expensive checks. Still read the handoff when the answer depends on project state.

## Product-quality requirements

- Keep market values dynamic and label data source, time, exchange, and delayed/realtime status. Never fabricate live prices, percentage changes, or predictions.
- Use transparent, explainable formulas for signals, risk, holding periods, and indicators. Predictions must state their timeframe and uncertainty; they are not financial advice.
- Prefer one consolidated API request over duplicated client-side requests. Cache safely, parallelize independent I/O, and measure cold and cached latency.
- All alerts are in-app by default; SMTP is reserved for explicitly configured HIGH-priority alerts only.
- Treat account data, tokens, `.env` values, and personal data as secrets. Never print, commit, or send them externally.
- Build original UI and indicator implementations. Do not copy proprietary code, design assets, branding, or licensed indicators from brokers or charting vendors.
- Preserve accessibility, responsive behavior, loading/error/empty states, and keyboard-friendly interaction.
- Strictly adhere to `.agents/rules/ui-design-standards.md` for all frontend layout, theme tokens, zero-emoji/anti-bloat rules, INR formatting, mobile responsiveness (`0px` overflow), clean URLs (no exposed `?tab=` or `?redirect=` query strings), and strict user vs. admin UI boundaries unless the user explicitly asks to modify them.

## Safety and repository discipline

- **STRICT CONFIDENTIALITY RULE:** You are strictly forbidden from scanning, viewing, reading, or analyzing the `.env` file under any circumstances, as it contains highly confidential keys and tokens. If you need a new environment variable added, instruct the user to add it manually or append it to `.env.example`, but NEVER read the actual `.env` file.
- **STRICT LIVE SERVER ISOLATION RULE:** You are strictly forbidden from executing commands directly on the live/remote production server (via SSH, SCP, paramiko, rsync, or remote shell execution). All development, building, testing, linting, and Docker container verification must be performed exclusively on **localhost** / local Docker. Whenever changes need to be applied to the live production server, you must **never** run remote commands yourself; you must provide the user with the exact, tested, copy-pasteable commands (such as `git pull origin main`, `docker compose build`, `docker compose restart`, etc.) for the user to execute on the live server manually.
- **STRICT NO-AUTO-PUSH GIT RULE:** Never run `git push` automatically. When code is ready to push, always provide: (1) the exact **commit name/title** and a clear **multi-line description** of what changed and why (either via `git commit -m "<title>" -m "<description>"` or a full summary of any local commit(s) already created), and (2) the exact copy-pasteable `git` commands (including `git push origin main`) for the user to execute manually from their own terminal.
- **STRICT OUTBOUND API PRIVACY & STRATEGY CONFIDENTIALITY RULE:** External API providers (Fyers, Groq, NSE/BSE archives, Yahoo, Screener.in, Google News) must NEVER see our app name (`StockAI`), internal URLs/referers, proprietary scoring formulas/weights, `BUY`/`SELL` decision logic, internal flags, user IDs/emails, or holdings. Send generic browser headers on public fetches, bulk/anonymized ticker requests to market APIs, and only anonymized price-level summaries to LLMs.
- Use the smallest safe change; do not overwrite unrelated user edits.
- Never use destructive git commands or delete data without explicit user approval.
- Validate external inputs, enforce authorization on every protected route, and prevent cross-user data or alert leakage.
- Use migrations for schema changes and document configuration changes in `.env.example`.
- Do not declare completion until the required verification has passed or any remaining blocker is explicit.

## Tool-specific entry points

- Antigravity/Gemini: also reads `.agents/rules/universal-agent-rules.md` and `GEMINI.md`.
- Claude Code: read `CLAUDE.md` and this file.
- Codex/ChatGPT coding agents: read this file and the handoff.
- Chat-based tools without workspace file access: paste the contents of `docs/AI_START_PROMPT.md` and attach `docs/AI_HANDOFF.md` at the first message.
