# LLM: advice rewrite, context extraction, triage assist (N5, N5b)

The LLM is optional. With it off (the default) the app runs on keyword rules and templates
alone, exactly as before N5. With it on, it does these jobs, and it can't change anything that
matters for safety:

| Job | Budget | Called only when |
|---|---|---|
| `extract` | 1.5 s | the rules found no place (no request coordinates, no place name in the text), or the text has a digit or a time word (`time_service.mentions_time`) but no time the rules could parse (not for RED). No time word: "now" is used, no call |
| `rewrite` | 1.5 s | `EM_LLM_REWRITE=1` (default **off**: the template is already validated); the result must pass validation (below) |
| `chat` | 2.5 s | the message is not small talk and has no emergency, health, distress or body word (`chat_service.needs_triage`) |
| `triage_assist` (N5b) | 2.5 s | `classifier_service.needs_assist`: the rules found OTHER (no strong keyword), or, below RED, the text is ambiguous (keywords of two or more categories) or short (fewer than 3 words; CJK fewer than 5 characters). Skipped for one confident category from a known keyword (burn, cut, fever...) in a normal-length message, and for RED with a known category |
| `select` | 1.5 s | the first-aid entry is a standard one with at least `SELECT_MIN_ITEMS` = 4 steps + product types (`first_aid_service`). Today every standard entry (burn, cut, fever, minor) has 6-7, so this check skips none of them; minimal/generic entries are never sent |

Outputs: `extract` JSON `{"time": "HH:MM" | null, "place": <known place id> | null}`; `rewrite` a
clearer, calmer text in the same language; `chat` JSON `{"medical": bool, "reply": str}`;
`triage_assist` JSON `{"category", "severity": "RED"|"AMBER"|"GREEN", "danger_signs": bool,
"language"}`; `select` JSON `{"ids": [...]}`. On the 20 demo chips (place and time in the text, one
clear category each) only `select` runs: 16 calls instead of up to 5 jobs x 20.

Severity, category and the 119 prompt come from the rules in `services/classifier_service.py`.
The `assist` job may only refine them, by the merge policy below; it never lowers anything. The `triage` event never waits for the LLM, except in one case: a
message with no health word at all (e.g. "what's the weather") waits for the `chat` job (at most
the `chat` budget, 2.5 s, so RT-101 (1.5 s) can be missed for such a message only when the LLM is slow). `medical: true`, a timeout, an error or an invalid
answer all lead to a normal triage (the last three add `LLM_FALLBACK`). With the LLM off such a
message gets a fixed "I couldn't find an injury or sickness, is someone hurt?" reply with the 119 line.

## Enable

```bash
# .env (gitignored; see .env.example)
EM_LLM=anthropic
ANTHROPIC_API_KEY=...          # never commit, print or log it
EM_LLM_MODEL=                  # optional, default claude-haiku-5-5

scripts/run_dev.sh             # banner shows "LLM anthropic claude-haiku-5-5" or "LLM off"
docker compose up              # passes EM_LLM, EM_LLM_MODEL, ANTHROPIC_API_KEY and the EM_GEMINI_* / GEMINI_API_KEY settings to the api container
```

Gemini instead of Claude (N5b):

```bash
EM_LLM=gemini
GEMINI_API_KEY=...             # never commit, print or log it
EM_GEMINI_MODEL=               # optional, default gemini-3.6-flash
EM_GEMINI_THINKING=            # optional thinkingLevel, default minimal; "off" sends none
                               # (gemini-3.8-flash accepts only low/medium/high: set low there)
```

`GeminiLlm` (`clients/llm_client.py`) calls `generateContent` over plain HTTPS with the project's
`httpx` (no Google SDK). It uses the same prompts and JSON schemas as `AnthropicLlm`
(`responseMimeType: application/json` + `responseJsonSchema`), the same `LLM_TIMEOUT_S` budget, no
retries, and the same validation in `services/llm_service.py`. The key goes only in the
`x-goog-api-key` header, never in the URL or a log line. An HTTP error becomes `LlmError("<status> <Google error.message>")`:
only the `error.message` field is read, put on one line, cut to 160 characters, and the key, anything
shaped like a Google API key and every line of the text that was sent are replaced by `[redacted]`.
It is logged as `llm <job> error <status> <message>` (e.g. `llm triage_assist error 404 models/... is
not found ...`) and printed by `llm_smoke.py --gemini` after the outcome; a block or a safety stop is a refusal; a
`MAX_TOKENS` stop is an error (cut-off JSON); `thought` parts are skipped; an HTTP timeout counts as
`timeout`. An `EM_GEMINI_MODEL` that is not a plain model id (it goes into the URL path) turns the LLM off.

`EM_LLM` set to anything other than `anthropic` or `gemini`, or a missing key for that provider, means `NoLlm`. The services
then never call it, add no `LLM_FALLBACK` notice and report `"outcome": "off"`.

## Triage assist and merge policy (N5b)

`triage_assist` runs in the `extract` node, at the same time as `extract` (in parallel, so no added
latency beyond the slower of the two), only when `needs_assist` says so (table above), after the rules' `triage` event has been streamed (RT-101 unchanged). The answer is parsed
strictly (`models/llm.LlmAssist`, `strict=True`, no extra keys): a known `Category` value, `severity`
exactly `RED`/`AMBER`/`GREEN`, a JSON boolean `danger_signs`, a known language (checked, not used).
Anything else is invalid and ignored. `classifier_service.merge_assist` then applies:

- final severity = the more severe of rules and model, but the model alone raises only up to AMBER;
  RED needs the rules, or the model saying RED **and** `danger_signs: true`;
- the model never lowers a severity (a GREEN hint on an AMBER rule stays AMBER);
- if the rules found `other` and the model names a known category, the model's category is used;
  any other rules category stays;
- `call_119` follows the final severity (RED -> 119); who is hurt (`patient`) stays from the rules.

If the merge changes anything, the stream sends a second `triage` event with `refined: true` and the
workers (ER, pharmacy, first aid) run on the refined triage: a raise to RED takes the RED route (no
pharmacy, minimal first-aid card, 119 prompt). On a timeout, error or invalid answer the rules stand
and `LLM_FALLBACK` is added. Tests: `tests/test_triage_assist.py`.

## Budget (`core/config.py`)

- Per-job budgets: `LLM_JOB_TIMEOUT_S = {"triage_assist": 2.5, "chat": 2.5}`; every other job uses
  `LLM_TIMEOUT_S = 1.5` (the default). The clients' HTTP/SDK timeout is the longest budget
  (`LLM_MAX_TIMEOUT_S` = 2.5 s); the service cuts each job at its own budget. No retries.
- `LLM_RESERVE_S = 0.3`: a job's budget is shortened so it ends at least 0.3 s before the RT-105
  limit of the request, and with less time left no call is started (outcome `timeout`).
- The rules' `triage` event is streamed before any triage LLM job (RT-101). Worst case on a
  triage: assist/extract 2.5 s, then the workers (RT-102 2 s, select inside the first-aid worker
  1.5 s), then the rewrite if on (1.5 s). The reserve cut keeps every LLM job inside RT-105; the
  stream itself is capped at 6 s (`done.rt105_ok`).

## HTTP 429 cooldown (`services/llm_service.py`)

Free-tier Gemini answers 429 after a burst. Any job that gets an HTTP 429 (Gemini `LlmError` or an
Anthropic SDK error with `status_code` 429) opens a process-wide cooldown of `LLM_COOLDOWN_S` = 30 s:

- the 429 call itself is an `error` (one `llm <job> error 429 ...` line, `LLM_FALLBACK`);
- one WARNING line `llm cooldown 30 s after HTTP 429 (<job>): rules only until it ends`, once even
  when parallel jobs both got 429;
- during the cooldown no LLM call is made: jobs return outcome `cooldown` at once, the rules and
  template are used, with no error line and no `LLM_FALLBACK` per request;
- the first check after it ran out logs one WARNING line `llm cooldown ended: LLM calls resume`.

Tests: `tests/test_llm_budget.py` (jobs skipped when not needed, per-job budgets, cooldown).

## Validation and fallback (`services/llm_service.py`)

A rewrite is discarded, and the template shown instead, when it:

- is empty or longer than `LLM_REWRITE_MAX_CHARS` (900);
- drops a facility name or phone number that is in the template (`advice_service.required_in_rewrite`);
- drops the 119 line for RED, or drops "119" when the template has it;
- adds a dose (`_DOSE`: mg, ml, tablets... in EN/RU/ZH/KO) or a diagnosis (`_DIAGNOSIS`:
  "you probably have a ...", "диагноз", "诊断", "진단", ...) that the template doesn't have.

Extraction output must be strict JSON matching `models/llm.LlmContext`: a time as `HH:MM` and a
place from `KNOWN_PLACES` (`chungju_station`, `yeonsu_dong`, `city_hall`), with no extra keys.
The place id is mapped to coordinates by `location_service.known_place`, so the LLM never supplies
coordinates. Anything else is ignored. Rules always win: the LLM fills only the fields the rules left empty.

A chat answer is used only when it is strict JSON (`models/llm.LlmChat`) and, for `medical: false`,
the reply is non-empty, at most 400 characters, with no dose and no diagnosis. The 119 line is
always added after it (`chat_service.general_reply`).

On a timeout, error or invalid output the request continues on rules and template, and the notice
`LLM_FALLBACK` is added. The notice is technical, so it is not written into the advice text.

## Observability

- Stream: `context` event (only when the LLM filled a place or time), a refined `triage` event
  (only when the assist changed it); `done.llm` = `{"extract_ms", "rewrite_ms", "select_ms",
  "chat_ms", "assist_ms", "outcome"}`. Outcome is the worst of the jobs that ran:
  `error > timeout > invalid > cooldown > ok`, or `off` when no call was made.
- `GET /metrics`: `llm.extract_ms`, `llm.rewrite_ms`, `llm.select_ms` and `llm.assist_ms` (p50/p95/max, ok_rate against
  the job's budget: 1.5 s, assist 2.5 s) and `llm.outcomes` counters (`cooldown` included), plus `llm_*` per record in `?recent=N`.
- `/demo/chaos` target `llm` (modes `error`, `hang`, `delay`; needs `EM_DEMO_CHAOS=1`)
  makes every LLM job fail (both providers) so the fallback can be shown. `all` still means er + pharmacy only.

## Privacy

Nothing in `/metrics`, the logs or the SQLite fallback cache holds the user's text or the key. The
log line per job is `llm <job> <outcome> <ms> ms`; errors log the `LlmError` text (a code, or the
redacted HTTP status + provider message above) or else only the exception class name
(`tests/test_llm.py::test_logs_hold_no_user_text_and_no_key`). The message itself is sent to the
Anthropic API when `EM_LLM=anthropic`, or to the Gemini API when `EM_LLM=gemini`. Request coordinates
are never sent (`tests/test_gemini.py::test_triage_sends_no_coordinates`); the rewrite job sends the
template advice, which holds the public facility names, distances and phone numbers. Don't enable the
SDK's own debug logging (`ANTHROPIC_LOG=debug`), since that would log the request bodies. httpx logs
only the method, URL (no key) and status of a Gemini call.

## Try it

```bash
python scripts/llm_smoke.py                  # 1 extraction + 1 rewrite (EN; rewrite needs EM_LLM_REWRITE=1), exit 2 without a key
python scripts/llm_smoke.py --all-langs      # the same in EN, RU, ZH, KO
EM_LLM=anthropic scripts/run_dev.sh          # then, in another shell:
python scripts/llm_smoke.py --chips http://127.0.0.1:8000   # the 20 demo chips: severity, done.llm, notices
python scripts/llm_smoke.py --gemini         # the 20 demo chips straight to Gemini (no server): only the jobs the app
                                             # would call (skipped ones listed), latency and outcome; exit 2 without GEMINI_API_KEY
python scripts/llm_smoke.py --gemini --all-jobs   # every job on every chip (about 96 calls: may hit the free-tier 429)
```

Only the fixed demo texts are sent. Tests (`tests/test_llm.py`, `tests/test_gemini.py` with
`httpx.MockTransport`) use fake clients and never call an API.
