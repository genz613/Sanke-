# Dynamic Locator & Page-State Engine

**Status: Navigator hardening source FROZEN; state mode is opt-in.** The legacy
login remains the default. Controlled live Outlook acceptance is pending.
This document explains the locator layer and its rollout boundary. The staged
live test is in [docs/LIVE_OUTLOOK_ACCEPTANCE.md](../../docs/LIVE_OUTLOOK_ACCEPTANCE.md).

| Step | State |
| --- | --- |
| 1 — Pin browser locale | **Done** — [`../browser/browser_manager.py:46`](../browser/browser_manager.py#L46) |
| 2 — Terminal states every tick | **Done** — [`../auth/login_checker.py:122`](../auth/login_checker.py#L122) |
| 3 — Batched probe | **Done** — [`state_probe.py`](state_probe.py) |
| 4 — State table + resolver | **Done** — [`states.json`](states.json), [`state_resolver.py`](state_resolver.py) |
| 5 — Progress guard | **Done** — [`progress_guard.py`](progress_guard.py), [`transition_trace.py`](transition_trace.py) |
| 6 — RecoveryManager escalation | **Done** — [`escalation.py`](escalation.py) |
| — ActionExecutor | **Done** — [`action_executor.py`](action_executor.py) |
| — Navigator | **Done** — [`navigator.py`](navigator.py) |
| — Legacy/Navigator equivalence | **Done** — [`test_login_path_equivalence.py`](../../tests/browser/test_login_path_equivalence.py) |
| — Live-path selection | **Opt-in** — `LOGIN_NAVIGATION_MODE=state`; default remains `legacy` |

---

## TL;DR — the rules already exist

The idea of *"look for anything like OTP / verify / use password on the page and
decide from that"* is already implemented in
[`locators.json`](locators.json) — it is just written as XPath instead of as
data, and it is only consulted by the one step that expects it.

| Key | Phrases it already matches |
| --- | --- |
| `IDENTITY_VERIFICATION` | "verify your email", "verify your identity", "enter code", "enter the code", "approve sign in", "help us protect your account", plus `input[autocomplete='one-time-code']` |
| `USE_PASSWORD` | "use your password", "use a password", "sign in with a password", "use password instead" |
| `HUMAN_VERIFICATION` | "prove you're human", "prove you are human", "verify you are human" |
| `DAILY_LIMIT_REACHED` | "daily limit", "sending limit", "message limit", "too many messages", "too many recipients" |
| `BLOCKED_INDICATORS` | "account has been locked", "temporarily blocked", "account suspended" |
| `LOGIN_ERROR` | "password is incorrect", "account does not exist" |

The advanced parts are there too:

- **Case folding** — the `translate(., 'ABC…', 'abc…')` chains
  ([XPath `translate()`](https://www.w3.org/TR/xpath-functions-31/#func-translate))
- **Scoping** — `DAILY_LIMIT_REACHED` only matches inside
  `role=alert|alertdialog|dialog|status`, not anywhere on the page
  ([ARIA roles](https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA/Roles))
- **Negative guards** — `SECURITY_INFO_PENDING` requires
  `not(.//*[@contenteditable or @type='password' or @autocomplete='one-time-code'])`
  so it never fires on a page that is actually asking for input

So this is not a rewrite. It is **lifting existing rules out of XPath strings and
asking them at the right time.**

---

## What exists today

| Layer | Where | What it does |
| --- | --- | --- |
| Multi-strategy find | [`locator_engine.py:21`](locator_engine.py#L21) | `get_locators(key)` returns ordered `(By, value)` strategies; `safe_find_any` walks them |
| Data-driven rule table | [`locator_engine.py:67`](locator_engine.py#L67) | `INTERSTITIAL_SEQUENCE` — ordered `(container, action)` pairs, editable in JSON with no code change |
| Failure decisions | [`../recovery/`](../recovery/) | `RecoveryManager.resolve(error, ctx)` → `RecoveryAction(kind, mark_status, backoff)` |
| Anti-thrash guard | [`../auth/login_checker.py:155`](../auth/login_checker.py#L155) | `_try_login_action` caps retries at 3 per `(window, host, path, key)` |
| Early terminal escape | [`../auth/login_checker.py:122`](../auth/login_checker.py#L122) | `_terminal_login_state` aborts any wait on blocked / human-verification / login-error |

`INTERSTITIAL_SEQUENCE` is the pattern to copy. It already proves the approach:
a new Outlook card is handled by editing JSON, not code.

---

## The gap — one concrete trace

Login runs five fixed steps
([`login_checker.py:59-71`](../auth/login_checker.py#L59-L71)):

```
email entry → next click → password selection → password entry → password submit
```

Each step polls only for the screens **it** expects. `_handle_password_selection`
([`login_checker.py:238`](../auth/login_checker.py#L238)) looks for exactly three
things:

```python
def ready():
    if self.utils.safe_find_any(self.loc.get_locators("PASSWORD_FIELD"), timeout=0):
        return True
    if self.utils.safe_find_any(self.loc.get_locators("USE_PASSWORD"), timeout=0):
        self._try_login_action("USE_PASSWORD")
    else:
        self._try_login_action("PASSKEY_BYPASS")
    return False
```

If Outlook shows an **OTP prompt** at that moment, none of the three match. The
`IDENTITY_VERIFICATION` rule — which would recognise it instantly — is only
checked *after the deadline expires*
([`login_checker.py:114`](../auth/login_checker.py#L114)):

```python
remaining = end - time.monotonic()
if remaining <= 0:
    if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):  # ← only here
        self.needs_verification = True
```

`UI_LOGIN_STEP_TIMEOUT` is **45s** ([`../config.py:95`](../config.py#L95)).

> **Cost: 45 seconds of a browser slot, per account, for a screen the engine
> could already identify in one probe.**

That matters more now that slots pull continuously from a shared queue
([`../automation/batch_queue.py:11`](../automation/batch_queue.py#L11)) — a
blocked slot is a slot not sending.

> **Fixed by Step 2.** The trace above describes the code before
> `_terminal_login_state` learned to recognise the code prompt. It is kept here
> because it is the clearest illustration of the general failure mode — a screen
> the registry can already name, consulted only by the step that expects it.
> Every state added from Step 4 onward can repeat this mistake.

---

## Step 1 — Pin the browser locale — **DONE**

**Implemented.** Kept here for the reasoning; see
[`../browser/browser_manager.py:46`](../browser/browser_manager.py#L46).

Every rule in `locators.json` is English-only. Proxies rotate per slot
([`../automation/proxy_handler.py:289`](../automation/proxy_handler.py#L289)),
and `FIREFOX_AUTOMATION_PREFS`
([`../browser/browser_manager.py:41`](../browser/browser_manager.py#L41)) sets no
language preference.

A slot on a Brazilian proxy gets Portuguese Outlook. `USE_PASSWORD` never
matches, the step polls for 45s, and a healthy account is recorded as a login
failure — with nothing in the log saying "wrong language".

```python
# mail_engine/browser/browser_manager.py
FIREFOX_AUTOMATION_PREFS = {
    # … existing prefs …
    "intl.accept_languages": "en-US, en",   # HTTP Accept-Language header
    "intl.locale.requested": "en-US",       # Firefox UI + JS locale
}
```

These are written into the temp profile's `user.js` already
([`browser_manager.py:186`](../browser/browser_manager.py#L186)), so both the
Selenium options path and the profile path pick them up.

Explanation:
[`intl.accept_languages`](https://kb.mozillazine.org/Intl.accept_languages) ·
[MDN: Accept-Language](https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Accept-Language)

> Text matching only works if you control the language. Pin it before relying on
> keywords for anything.

---

## Step 2 — Consult terminal states on every tick — **DONE**

**Implemented** in [`../auth/login_checker.py:122`](../auth/login_checker.py#L122),
covered by `test_code_prompt_ends_the_stage_on_the_first_poll`. The OTP check
moved out of the expiry branch into the per-tick terminal check, and
`verification_kind` now separates OTP from CAPTCHA. The code below is what
landed.

```python
# mail_engine/auth/login_checker.py
def _terminal_login_state(self):
    if self._is_human_verification():
        self.needs_verification = True
        self.verification_kind = "human"      # CAPTCHA — terminal, see Policy
        print("Human-verification challenge detected; recording NEED_VERIFICATION.")
        return True

    if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
        self.needs_verification = True
        self.verification_kind = "otp"        # code prompt — policy decides
        print("Verification code prompt detected.")
        return True

    if self._check_account_blocked():
        self.account_blocked = True
        return True

    error = self.utils.safe_find_any(
        self.loc.get_locators("LOGIN_ERROR"), timeout=0, skip_loading_check=True)
    if error is not None and error.text.strip():
        return True
    return False
```

`_wait_for_stage` already calls `_terminal_login_state()` on every poll
([`login_checker.py:103`](../auth/login_checker.py#L103)), so this alone turns the
45s OTP wait into **one poll interval** (`UI_POLL_INTERVAL`).

> **A code prompt is only terminal when there is no way forward.** The first cut
> of this step ended the stage on `IDENTITY_VERIFICATION` alone, which broke two
> offline Firefox tests: Microsoft's "Verify your email" card commonly ships a
> **"Use your password"** link, and that path still signs in —
> `_handle_password_selection` clicks it and the flow resumes. Ending the stage
> there marks a healthy account NEED_VERIFICATION. The shipped check requires
> `USE_PASSWORD` and `PASSWORD_FIELD` to both be absent before it stops.
>
> The general lesson for Step 4: **every terminal state needs a "is there still
> an escape hatch?" guard**, which is what `none_text` and `require_locator` are
> for. This class of bug is invisible to the default test run — the fixtures
> that caught it are opt-in (`OUTLOOK_UI_BROWSER_TESTS=1`). Run them before
> calling a state terminal.

Today both screens collapse into `needs_verification = True`
([`login_checker.py:115`](../auth/login_checker.py#L115) and
[`:124`](../auth/login_checker.py#L124)) even though they are different problems.
`verification_kind` is what makes the Policy section below expressible.

---

## Step 3 — Batch the probe into one round-trip — **DONE**

**Implemented** in [`state_probe.py`](state_probe.py), covered by
[`../../tests/browser/test_state_probe_browser.py`](../../tests/browser/test_state_probe_browser.py)
(opt-in, `OUTLOOK_UI_BROWSER_TESTS=1`) and
[`../../tests/unit/test_state_probe.py`](../../tests/unit/test_state_probe.py).

Every `safe_find_any` is a separate WebDriver call over the wire, so probing ten
candidate states one key at a time is *slower* than the current code. One
`execute_script` collects the whole map instead.

**The probe observes; it does not classify.** It returns evidence; the resolver
(Step 4) interprets it; `RecoveryManager` (Step 6) owns account policy. Keeping
that boundary is what stops this becoming another hard-coded login function.

```python
from mail_engine.locators import state_probe

snapshot = state_probe.capture(driver, phrases, css_probes)
```

```python
{
    "url":  "https://login.live.com/...",
    "host": "login.live.com",

    "scope": {
        "kind":   "dialog",     # dialog / alertdialog / form / main / body
        "active": True          # True only on a real top interaction surface
    },

    "text":     "enter the code we sent to ...",   # capped at 400 chars, for logs
    "text_len": 427,

    "hits": {                                      # every match, not a winner
        "OTP_CODE":       ["enter the code", "verification code"],
        "PASSWORD_ENTRY": ["password"]
    },

    "visible": {                                   # structural presence
        "PASSWORD_FIELD": False,
        "OTP_FIELD":      True
    },

    "fingerprint": "8f2ac41d"
}
```

**`scope.active`** is what Step 4's precedence rests on. Text is read from one
scope only — the topmost *visible* `[role=dialog]`, else `form`, `main`, `body`
— so a modal's text wins and the page beneath it is never scanned. Outlook
leaves dismissed dialogs in the DOM, so hidden containers are skipped.

**`fingerprint`** is a cheap FNV-1a signature of `url + scope kind + visible
text`. It lets Step 5 distinguish:

```text
same state + same fingerprint      → truly stuck
same state + changing fingerprint  → page is still progressing
```

which stops a Microsoft screen that updates its own content from being called a
loop.

**Deliberately not a DOM crawler.** The script does only: active scope,
normalized visible text, phrase matches, basic structural presence, URL.
Anything needing real Selenium semantics — interactability, staleness, overlay
recovery — and every XPath strategy stay in the Python locator layer.
`css_probes_for(locators, keys)` therefore filters the registry to CSS
strategies and *omits* keys that have none, so the resolver can tell "no CSS way
to check" from "checked, not present".

Explanation:
[Selenium WebDriver docs](https://www.selenium.dev/documentation/webdriver/) ·
[`execute_script` (Python API)](https://www.selenium.dev/selenium/docs/api/py/)

---

## Step 4 — State rule table and resolver — **DONE**

**Implemented** as three pieces that each know one thing:

| Piece | File | Knows |
| --- | --- | --- |
| `StateRegistry` | [`state_registry.py`](state_registry.py) | loading + validation. The only thing that reads config. |
| `StateProbe` | [`state_probe.py`](state_probe.py) | observation. Knows nothing about states. |
| `StateResolver` | [`state_resolver.py`](state_resolver.py) | evidence + precedence. Knows nothing about files or drivers. |

```python
snapshot = probe.capture(
    driver,
    phrases=registry.phrase_map(),
    css_probes=registry.css_probe_map(locators),
)
result = resolve(snapshot, registry.rules())
```

`locators.json` and `states.json` are now separate files, because they answer
different questions:

| File | Question | Keys |
| --- | --- | --- |
| [`locators.json`](locators.json) | *How do I find an element?* | `PASSWORD_FIELD`, `USE_PASSWORD`, `SIGN_IN` |
| [`states.json`](states.json) | *What page is this, and what should happen?* | `PASSWORD_ENTRY`, `OTP_CODE`, `MAILBOX` |

### Three outcomes, because forcing a state out of every page is how a rule engine starts lying

```text
RESOLVED    one state won outright
UNKNOWN     nothing was a candidate — ignorance, never a sender status
AMBIGUOUS   two or more tied on every rule, including rank
```

`UNKNOWN` and `AMBIGUOUS` are for the caller to handle with a stability counter
or another snapshot. Neither is evidence of verification, blocking or failure —
which is the Classification policy section below, enforced in code.

### Resolution carries evidence, not a confidence number

A numeric `0.87` would invent precision the evidence does not have. The
resolution is deterministic and inspectable instead:

```python
Resolution(
    status="RESOLVED",
    state="OTP_CODE",
    evidence={"scope": "dialog", "phrases": ["enter the code"],
              "selectors": ["IDENTITY_VERIFICATION"], "host_match": True,
              "fingerprint": "8f2ac41d"},
    reason="active-dialog + structural-confirmation + host-pinned + phrase-match + no-negative-guard",
    rejected={"PASSWORD_ENTRY": "required locator PASSWORD_FIELD evaluated absent"},
)
```

`explain(resolution)` renders that as the log line you actually debug from:

```text
OTP_CODE selected
because: active-dialog + structural-confirmation + host-pinned + phrase-match
  scope: dialog
  phrases: ['enter the code']
rejected:
  PASSWORD_ENTRY - required locator PASSWORD_FIELD evaluated absent
```

### Resolver precedence — structure beats context beats text count

Do **not** rank by "most phrases matched". A password page carrying "use
password", "forgot password" and "password" would outscore an OTP modal whose
only phrase is "enter code" — and the modal is the thing the user is actually
looking at. Phrase count is the weakest signal available, so it decides last:

```text
1. Active dialog / modal          ← the page is whatever is on top
2. Strong structural selector     ← require_locator confirms it
3. URL / host constraint          ← narrows to the right auth surface
4. Positive text                  ← any_text
5. Negative text                  ← none_text vetoes
6. Explicit rank                  ← author's tiebreak
7. Phrase count                   ← last resort only
```

### `absent_locator` — the Step 2 lesson, as data

```json
"OTP_CODE": {
  "rank": 10,
  "url_host": ["login.live.com", "login.microsoftonline.com"],
  "any_text": ["enter the code", "verification code", "we sent a code"],
  "none_text": ["privacy statement"],
  "require_locator": "IDENTITY_VERIFICATION",
  "absent_locator": ["USE_PASSWORD", "PASSWORD_FIELD"],
  "act": {"kind": "handoff", "reason": "otp"}
}
```

`absent_locator` is what stops a terminal state firing while the account could
still walk out — the "Verify your email" card that ships a **"Use your
password"** link. Every terminal state needs one. The registry cannot enforce
that automatically, so it is a review rule.

### Three-way visibility is load-bearing

```text
key omitted    = probe could not evaluate it   → not disqualifying
key: false     = evaluated and absent          → disqualifies require_locator
key: true      = evaluated and present         → structural confirmation
```

Collapsing the first two would make missing evidence act as negative evidence.
`css_probes_for` omits keys with no CSS strategy precisely so the resolver can
tell them apart.

### `none_text` without changing the probe

Veto phrases are handed to the probe under a namespaced key
(`"OTP_CODE::none"`) rather than as a probe feature. The probe stays a dumb
phrase matcher; the resolver reads the namespaced hits as vetoes. It also means
negative phrases match against the probe's **full** scope text rather than the
400-character logging sample.

### Testing pyramid

| Layer | Tests | Cost |
| --- | --- | --- |
| Resolver + registry | [`test_state_resolver.py`](../../tests/unit/test_state_resolver.py), [`test_state_registry.py`](../../tests/unit/test_state_registry.py) — 33 | milliseconds, no browser |
| Probe | [`test_state_probe_browser.py`](../../tests/browser/test_state_probe_browser.py) — 9 | opt-in Firefox |

Precedence is pure data in, data out, so it is tested with hand-written
snapshots. One end-to-end test proves the three pieces still compose against a
real DOM; everything else about the rules stays browser-free.

---

## Step 5 — Progress guard — **DONE**

**Implemented** in [`progress_guard.py`](progress_guard.py), covered by
[`test_progress_guard.py`](../../tests/unit/test_progress_guard.py) (13 tests,
no browser).

Tracks **state and fingerprint together, but not identically.** Same state is
not the same as no progress — an Outlook screen can stay logically
`PASSWORD_ENTRY` while a spinner resolves, an inline error appears or a card
re-renders.

```text
same state + same fingerprint, repeatedly    -> STUCK
same state + changing fingerprint            -> PROGRESSING (settling)
revisited state with repeating fingerprints  -> CYCLE
UNKNOWN/AMBIGUOUS + changing fingerprint     -> PROGRESSING (keep observing)
UNKNOWN/AMBIGUOUS + stable fingerprint x N   -> STABLE_UNKNOWN
```

`record()` **returns a decision; it never raises.** Turning a decision into a
typed exception is the navigator's job, and turning that into a sender status is
`RecoveryManager`'s:

```python
ProgressDecision(status="STUCK", state="PASSWORD_ENTRY",
                 fingerprint="8f2ac41d", history=(...), detail="...")
```

`UNKNOWN` and `AMBIGUOUS` are tracked under their *status*, not merged, so "we
cannot tell, for different reasons each time" stays distinguishable from "the
page has settled and we still cannot tell". `limit` reuses
`UI_LOGIN_MAX_ACTION_ATTEMPTS` (3) — the same bound `_try_login_action` already
applies to repeated no-op clicks.

The FNV fingerprint is flow-local progress detection only. It is not a security
identity and not stable across versions of the probe — never persist it or
compare it across runs.

### TransitionTrace — the whole path, not just the last state

[`transition_trace.py`](transition_trace.py), covered by
[`test_transition_trace.py`](../../tests/unit/test_transition_trace.py).

When an attempt fails, the useful question is *how did it get here*, which a
final state cannot answer. The trace survives the whole attempt:

```text
EMAIL_ENTRY -> PASSWORD_CHOICE -> PASSWORD_ENTRY -> OTP_CODE

   0.000s  EMAIL_ENTRY
           fingerprint=fp1
           because=structural-confirmation + host-pinned
           action=fill EMAIL_FIELD
           result=ok
   2.000s  OTP_CODE
           fingerprint=fp2
           progress=STUCK
```

`path()` collapses consecutive repeats (those are the page settling);
`transitions` keeps every observation.

---

## Step 6 — Escalate into the existing RecoveryManager — **DONE**

**Implemented** in [`escalation.py`](escalation.py), covered by
[`test_escalation.py`](../../tests/unit/test_escalation.py).

`escalate(resolution, progress, rules, trace)` returns the exception the outcome
warrants, or `None` to keep navigating. Like `ProgressGuard.record`, it returns
rather than raises — the caller owns control flow.

| Outcome | Exception |
| --- | --- |
| `ACCOUNT_BLOCKED` | `AccountBlockedError` |
| `OTP_CODE` | `NeedsVerificationError(kind="otp")` |
| `HUMAN_CHALLENGE` | `NeedsVerificationError(kind="human")` |
| `DAILY_LIMIT` | `DailyLimitReachedError` |
| `STUCK` / `CYCLE` | `LoginFailedError` |
| `STABLE_UNKNOWN` | `LoginFailedError` |

**No status vocabulary lives in the state engine.** A rule table says a page
reports a *condition* — `blocked`, `verification`, `limit` — never
`NEED_VERIFICATION` or `NOT_LOGINED`. `RecoveryManager` stays the only thing
that maps a failure onto a row, and two tests enforce that: one greps
`escalation.py` for status names, one greps `states.json`.

```python
error = escalate(resolution, progress, registry.rules(), trace)
if error is not None:
    action = RecoveryManager().resolve(error)   # -> BLOCKED / NEED_VERIFICATION / ...
```

**Ordering matters:** a resolved terminal condition outranks a movement problem.
Being stuck *on the blocked screen* is still a blocked account — calling it a
generic login failure would send the row back through retries it cannot pass.

`NeedsVerificationError` now carries `kind` ([`../recovery/exceptions.py`](../recovery/exceptions.py)),
following the existing `UnexpectedPopupError(popup=...)` convention. Matching
stays on the type, so `LoginPolicy.classify` is untouched.

---

## ActionExecutor — **DONE**, used by opt-in state mode

**Implemented** in [`action_executor.py`](action_executor.py), covered by
[`test_action_executor.py`](../../tests/unit/test_action_executor.py) and
[`test_action_executor_browser.py`](../../tests/browser/test_action_executor_browser.py).

Deliberately boring. It classifies nothing:

```text
find container -> find action INSIDE container -> click -> ExecutionResult
```

### The container boundary is a contract, not a convention

Today's sweep keeps a stray "Close" out of reach only because **every action
locator repeats its container's whole XPath**. `ADD_RECIPIENTS_CANCEL` is the
entire `ADD_RECIPIENTS_MODAL` expression plus `//button[Cancel]`, while the
search itself — `driver.find_elements` via `_candidates`
([`../auth/login_utils.py:26`](../auth/login_utils.py#L26)) — is document-wide.
Only the string keeps it safe. Edit the container key, forget the action key,
and the guarantee disappears silently.

The executor makes it structural: **the clicked element must be a descendant of
the resolved container**, verified against the DOM. Both locator styles work:

Document-wide and container-scoped searches skip hidden, disabled and
`aria-disabled` duplicates before choosing an action target. A `fill` act with
`then_click` fills first and invokes the named button through the same native
click path; the referenced locator is checked when the registry loads.

| Locator | How it resolves |
| --- | --- |
| `.//button[@aria-label='Close']` | found inside the container |
| `//*[@role=dialog]//button[…]` (today's style) | found document-wide, then **rejected unless contained** |
| `//button[@aria-label='Close']` matching a decoy outside | rejected — `OUT_OF_CONTAINER` |

One trap this closes: `element.find_elements(By.XPATH, "//button")` searches the
**document**, not the element. That is precisely how a container guarantee
leaks, so absolute XPaths are rewritten relative before the scoped search, and
containment is re-checked either way.

`states.json` now enforces it too — a `dismiss` act without `container` is a
load-time error, and `fill`/`click`/`dismiss` must name a `locator`.
Fill acts also name a value source, and optional `then_click` keys must exist.

Three interstitials are ported from `INTERSTITIAL_SEQUENCE` as `dismiss` states
(`DOWNLOAD_APP_CARD`, `WHATS_NEW_PROMPT`, `ADD_RECIPIENTS_PICKER`). The
remaining pairs still live only in the old sweep.

---

## Navigator — **DONE**, opt-in live path

**Implemented** in [`navigator.py`](navigator.py), covered by
[`test_navigator.py`](../../tests/unit/test_navigator.py).

An orchestrator that decides **when** components run, and nothing else. It does
not decide how a state is detected, whether a locator matches, whether a click is
contained, whether the flow has stalled, or what BLOCKED means for the row. A
test greps the module to keep it that way — no `find_element`, no `any_text`, no
`contains(`, no status names.

```python
outcome = Navigator(driver, locators).run({"email": ..., "password": ...})
if outcome.error is not None:
    action = RecoveryManager().resolve(outcome.error)
```

`NavigationOutcome` is `REACHED` / `ESCALATED` / `TIMED_OUT`, carrying the state,
the typed exception, and the whole trace.

After each action, the navigator waits for a changed state or a quiet page
before it can repeat that action. URL/fingerprint changes restart the quiet
window, while the overall login deadline still caps the attempt. The default
quiet window uses `UI_LOGIN_ACTION_INTERVAL` (3 seconds).

### Expectations are sets, not single screens

Microsoft branches legitimately, so an act declares every state it may produce:

```json
"act": {"kind": "fill", "locator": "PASSWORD_FIELD", "from": "password",
        "then_click": "SIGN_IN",
        "expect": ["MAILBOX", "STAY_SIGNED_IN", "OTP_CODE", "ACCOUNT_BLOCKED"]}
```

and a `dismiss` declares what should be **gone**:

```json
"act": {"kind": "dismiss", "container": "DOWNLOAD_APP_MODAL",
        "locator": "DOWNLOAD_APP_CLOSE", "expect_not": "DOWNLOAD_APP_CARD"}
```

`expect` names are validated **across rules** at load time — a typo would
otherwise make every transition silently look unexpected.

**An unexpected transition is never terminal.** It is recorded and dropped; the
next cycle re-probes, and if the flow genuinely is not moving `ProgressGuard`
says so. A/B screens are the reason this architecture exists:

```text
PASSWORD_CHOICE -> DOWNLOAD_APP_CARD -> MAILBOX

   0.000s  PASSWORD_CHOICE
           action=click USE_PASSWORD
           result=OK
           observed=UNEXPECTED_TRANSITION      <- an interstitial appeared
   0.000s  DOWNLOAD_APP_CARD
           action=dismiss CARD_CLOSE
           result=OK
           observed=EXPECTED_TRANSITION        <- the card went away
   0.000s  MAILBOX
```

The judgment (`observed=`) is written back to the step that **acted**, not the
step that revealed the outcome, and is a separate field from `result=` (what the
executor did). Conflating them was a real bug: the execution status overwrote
the judgment, which two tests caught.

---

## Legacy vs Navigator equivalence — **DONE**

[`test_login_path_equivalence.py`](../../tests/browser/test_login_path_equivalence.py)
runs both paths over the same offline fixtures (opt-in Firefox).

**Outcome semantics are compared, not internal steps.** The point of the state
engine is that the fixed sequence is too rigid, so a test demanding the new path
reproduce the old one would test the wrong thing. Both are normalised to what
`RecoveryManager` ends up seeing:

| Fixture | Legacy | Navigator | Navigator path |
| --- | --- | --- | --- |
| mailbox | SUCCESS | SUCCESS | `MAILBOX` |
| bad password | RETRYABLE_FAILURE | RETRYABLE_FAILURE | `BAD_CREDENTIALS` |
| OTP | NEED_VERIFICATION | NEED_VERIFICATION | `OTP_CODE` |
| human challenge | NEED_VERIFICATION | NEED_VERIFICATION | `HUMAN_CHALLENGE` |
| blocked account | BLOCKED | BLOCKED | `ACCOUNT_BLOCKED` |
| interstitial | RETRYABLE_FAILURE | RETRYABLE_FAILURE | `DOWNLOAD_APP_CARD` |
| unknown stable page | RETRYABLE_FAILURE | RETRYABLE_FAILURE | `UNKNOWN` |

Two precedence fixtures verify that stronger page evidence is not weakened by
the mechanics:

```text
ACCOUNT_BLOCKED + never moves  -> BLOCKED,           not a generic retry
OTP_CODE + settled fingerprint -> NEED_VERIFICATION, not stuck/login-failed
```

**Side-effect free.** Each fixture is re-rendered per path, so neither can
disturb the other, and a test asserts running one after the other changes
nothing. For a real account this must never become "run both and compare" —
that is a feature flag (`legacy` vs `state` cohort), because driving a live
login twice changes account state by itself.

### What the comparison found

For a rejected password the legacy path recognises `LOGIN_ERROR` immediately,
while the navigator reached the same outcome only by **stalling on
`PASSWORD_ENTRY`** until the progress guard fired — same meaning, worse
mechanism. That gap is now a state:

```json
"BAD_CREDENTIALS": {
  "rank": 8,
  "any_text": ["password is incorrect", "account does not exist"],
  "require_locator": "LOGIN_ERROR",
  "absent_locator": [],
  "act": {"kind": "terminal", "condition": "credentials"}
}
```

`credentials` maps to `LoginFailedError` — the same retryable meaning the legacy
path produces, recognised on sight instead of by timing out.

### Every symbolic reference is checked at load

`StateRegistry(locators=Locators())` now verifies `require_locator`,
`absent_locator`, `act.locator` and `act.container` all resolve, alongside the
cross-rule `expect`/`expect_not` check. The invariant:

> If `states.json` loads, every symbolic reference in it is known to exist.

So a runtime miss means the page changed, not that someone typed a key wrong.
`Navigator` loads the registry this way.

---

## Live-path status — selectable, not yet the default

**The navigator IS wired into `login_checker` behind a flag.**
`LOGIN_NAVIGATION_MODE=state` runs it in production; the **default is still
`legacy`**, the five fixed steps. So it is connected and callable — it is simply
not the default engine yet, pending a cohort trial.

```text
1  Locale                          done
2  Fast terminal detection         done
3  Batched observation             done
4  State resolution                done
5  Progress detection              done
6  Escalation                      done
7  Safe action execution           done
8  Navigator                       done
9  Legacy/Navigator equivalence    done
10 Feature-flagged live path       done   (LOGIN_NAVIGATION_MODE)
11 New path default                <- next (run a cohort on `state`, then flip)
12 Rollback period
13 Legacy removal
14 Locator simplification
```

Step 10 is a flag read at login time — `legacy` or `state` — not a branch on
state-engine internals. `login_checker` should choose a path and normalise the
result; it should not learn what a `Resolution` is.

Also outstanding:

- `ADVERTISEMENT`, `SECURITY_INFO_PENDING` and `SAFE_DISMISS_DIALOG` are not yet
  `dismiss` states. `SAFE_DISMISS_DIALOG` especially should wait: a generic
  "there is a dialog and I found a close-looking button" state is exactly where a
  decision engine becomes *less* safe than the boring hard-coded sweep. Migrate
  it only when the rule can say positively what the dialog **is**, why closing it
  is safe, and what must not be present.
- Step 14 last: once close controls are only reachable through a container they
  no longer need to repeat the container XPath, but the legacy path still depends
  on those exact strings.

---

## Classification policy — be conservative about terminal states

The asymmetry that drives every "what do I mark it?" decision:

- `NEED_VERIFICATION` is **terminal for the run**. It is excluded from
  `get_pending_rows` and `get_deferred_retry_rows`
  ([`../sender/sender_manager.py:218`](../sender/sender_manager.py#L218)) and only
  returns via an operator calling `requeue_verified_senders`.
- `FAILED` and `PENDING` are **retryable** — the retry loop and the next run both
  pick them up.

So a wrong `NEED_VERIFICATION` costs an account until a human intervenes. A wrong
`PENDING` costs one retry.

| Situation | Mark as | Retryable |
| --- | --- | --- |
| Rule positively fired: blocked | `BLOCKED` | no |
| Rule positively fired: CAPTCHA | `NEED_VERIFICATION` | no |
| Rule positively fired: OTP, no code source configured | `NEED_VERIFICATION` | no |
| Rule positively fired: bad credentials | `NOT_LOGINED` → `FAILED` on a retry pass | yes |
| **No rule fired, page stable** | **`PENDING`** | **yes** |
| No rule fired, page still settling | keep polling | — |

> **"Nothing matched" is not evidence of verification — it is evidence of
> ignorance.** Never assign a terminal status from a non-match. Only a rule that
> positively fired may mark something terminal.

For how `FAILED` is actually written, see `_mark_retry_failed`
([`../automation/batch_queue.py:50`](../automation/batch_queue.py#L50)) and
`mark_sender_failed`
([`../sender/sender_manager.py:181`](../sender/sender_manager.py#L181)) — both
refuse to overwrite `BLOCKED`, `NEED_VERIFICATION`, `L(…)`, `R(…)` or a numeric
sent count.

---

## OTP vs human verification — keep them separate

These are different screens with different correct responses. Collapsing them
into one "verification" bucket is what makes the current behaviour blunt.

| Screen | Options |
| --- | --- |
| **Verification code** sent to a mailbox or phone the operator controls | mark `NEED_VERIFICATION` (today's behaviour) · pause the slot and prompt the operator · read the code from a source the operator configured |
| **CAPTCHA / "prove you're human"** | terminal — mark and move on |

The second row stays terminal. The repo already states this boundary explicitly
in [`../sender/sender_manager.py:137`](../sender/sender_manager.py#L137):

> *"This does not attempt to solve or bypass Microsoft's verification."*

A state machine should preserve that line, not blur it. `verification_kind` from
Step 2 is what lets the two paths diverge without weakening either.

---

## What this does and does not buy you

**Wins**

1. No 45s dead waits on unexpected screens — the largest single latency item in login
2. Fewer WebDriver round-trips once the probe is batched
3. Order independence — Microsoft A/B-tests screen order; a fixed 5-step list is brittle
4. Fail fast → free the slot, which compounds with the shared-queue worker pool
5. New screens become JSON edits, like `INTERSTITIAL_SEQUENCE` already is

**Non-wins — be honest about these**

1. **Not faster sending.** Send time is Outlook's latency plus configured delays.
   This only speeds up login and error paths.
2. **Does not fix selector rot.** When Microsoft changes markup you still break —
   you just break legibly, in one place, with a logged reason.
3. **Ambiguity is real new complexity.** A modal over the password page matches
   two states at once. `rank` plus `none_text` is the answer, and it needs tuning.
4. **Harder to debug without a trace.** Log every `state → action → state`
   transition and the matched phrases, or you are blind.
5. **It is not intelligence.** It only knows states you wrote down. An unknown
   page still means "stop and mark it" — the value is stopping in 2s, not 45s.

---

## Order of work

| Step | Effort | Payoff | Depends on |
| --- | --- | --- | --- |
| 1. Pin browser locale | ~5 lines | Removes a silent whole-class failure under proxies | — |
| 2. Terminal states every tick | ~10 lines | 45s → one poll interval on OTP | — |
| 3. Batch the probe | ~150 lines | ~10× fewer round-trips per classification | — |
| 4. State table + resolver | ~450 lines | New screens become data; inspectable audit trail | 3 |
| 5. Progress guard | ~25 lines | "Flow broken" detected instead of waited out | 4 |
| 6. Escalate to RecoveryManager | ~10 lines | One decision authority, no duplication | 5 |

**Steps 1 and 2 deliver most of the speed for a fraction of the effort.** Do them
first and measure before committing to 3–6.

---

## Further reading

- [XPath `translate()`](https://www.w3.org/TR/xpath-functions-31/#func-translate) — the case-folding idiom used throughout `locators.json`
- [ARIA roles](https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA/Roles) — `role=dialog|alert|status`, the scoping anchors
- [MDN: Accept-Language](https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Accept-Language) and [`intl.accept_languages`](https://kb.mozillazine.org/Intl.accept_languages) — Step 1
- [Selenium WebDriver documentation](https://www.selenium.dev/documentation/webdriver/) — `execute_script`, waits, locator strategies
- [`../recovery/__init__.py`](../recovery/__init__.py) — the decision layer this design escalates into, and why it is not rebuilt here
