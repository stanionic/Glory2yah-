# GLORYAH IA + FreeLLMAPI (optional)

[FreeLLMAPI](https://github.com/tashfeenahmed/freellmapi) (MIT) is a **separate Node.js service** that puts many
providers' free tiers behind one OpenAI-compatible endpoint. Glory2YahPub talks to it (or to any
OpenAI-compatible provider) through four environment variables. It is **not** vendored in this repository.

## Verified here (honest status)
- Installed from source (`npm install --ignore-scripts`, then `npm rebuild better-sqlite3`, `tsc` build); started on 127.0.0.1:3001;
  `/v1/models` lists 82 models with the unified key and refuses a wrong key (401).
- Without provider keys it answers HTTP 503; GLORYAH IA then falls back to its local engine, does not consume the user's quota,
  and never returns the key (`tests/test_gloryah_ia_llm.py`, plus a run against the real process).
- NOT verified: a real completion from a real provider (no provider API keys were available in this environment).

## Enable
1. Run FreeLLMAPI on a private host (never expose it publicly): clone the repo, `npm install`, set `ENCRYPTION_KEY`
   (`openssl rand -hex 32`), `HOST=127.0.0.1` (or a private network), create the dashboard account, add YOUR provider keys
   (Groq, Google AI Studio, ... each from its own dashboard), copy the unified key (`freellmapi-...`).
2. On the Glory2YahPub service set: `LLM_BASE_URL=http://<private-host>:3001/v1`, `LLM_API_KEY=<unified key>`,
   optionally `LLM_MODEL=auto`, `LLM_TIMEOUT=25`, `LLM_MAX_TOKENS=400`.
3. Cost control: `GLORYAH_IA_DAILY_QUOTA` (per user/day, default 20, admins unlimited, 0 = off) and
   `GLORYAH_IA_MONTHLY_TOKEN_BUDGET` (global, default 0 = off; when spent the local engine answers).
Unset `LLM_BASE_URL`/`LLM_API_KEY` to go back to the previous behaviour instantly.

## Read before using it with real users
- **Privacy:** every prompt leaves your server and reaches third-party providers (and one free provider after another when
  one is rate-limited). Only the prompt text is sent (never id, pseudo or WhatsApp number), but users may type personal data.
  Do NOT route DÒK (health) conversations through it, and tell users in the UI that messages are processed by external AI services.
- **Terms of service:** free tiers are meant for personal use/experimentation; several providers restrict commercial or
  multi-user use and can throttle or ban keys. The project itself positions FreeLLMAPI for personal development.
  For a revenue-generating platform plan a paid provider key as the primary route.
- **Availability:** free quotas are shared and volatile; the local engine is the safety net, answers will be inconsistent.
- **Outbound calls:** the router syncs a model catalog from api.freellmapi.co every 12 h (a premium signed feed exists at $19/yr).
- **Supply chain:** review the code and pin a commit before deploying; do not use the `curl | bash` installer.
