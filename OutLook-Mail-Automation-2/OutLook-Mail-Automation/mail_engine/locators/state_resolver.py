"""StateResolver — turns one evidence snapshot into a resolution.

Pure function over data: it takes the probe's snapshot and the registry's rules
and returns what they add up to. No driver, no DOM, no files — so it is tested
with hand-written snapshots and never needs a browser.

Precedence, strongest first::

    1. active dialog / modal      the page is whatever is on top
    2. structural confirmation    require_locator seen visible
    3. host pinned and matched    rule names a host and we are on it
    4. positive text              any_text matched
    5. negative text              none_text vetoes outright (a filter, not a score)
    6. explicit rank              author's tiebreak, lower wins
    7. phrase count               last resort only

Phrase count decides last on purpose. A password page carrying "use password",
"forgot password" and "password" would otherwise outscore an OTP modal whose
only phrase is "enter code" — and the modal is what the user is looking at.

Three outcomes, because forcing a state out of every page is how a rule engine
starts lying:

    RESOLVED   one state won outright
    UNKNOWN    nothing was a candidate -- ignorance, never a sender status
    AMBIGUOUS  two or more tied on every rule, including rank

UNKNOWN and AMBIGUOUS are for the caller to handle with a stability counter or
another snapshot. Neither is evidence of verification, blocking, or failure.
"""

from dataclasses import dataclass, field

from mail_engine.locators.state_registry import DEFAULT_RANK, NEGATIVE_SUFFIX

RESOLVED = "RESOLVED"
UNKNOWN = "UNKNOWN"
AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True)
class Resolution:
    """What the rules made of one snapshot, and why.

    ``reason`` is a deterministic list of the checks that fired — not a numeric
    confidence, which would invent precision the evidence does not have.
    ``rejected`` says why each considered state lost, which is what makes a
    misclassification debuggable after the fact.
    """

    status: str
    state: str | None = None
    candidates: tuple = ()
    evidence: dict = field(default_factory=dict)
    reason: str = ""
    rejected: dict = field(default_factory=dict)

    @property
    def is_resolved(self):
        return self.status == RESOLVED


def _text_hits(snapshot, name):
    return list((snapshot.get("hits") or {}).get(name) or [])


def _visibility(snapshot, key):
    """True / False / None, where None means the probe could not evaluate it.

    Collapsing None into False would let missing evidence act as negative
    evidence, which is exactly what ``css_probes_for`` omits keys to prevent.
    """
    if not key:
        return None
    return (snapshot.get("visible") or {}).get(key, None)


def resolve(snapshot, rules):
    """Resolve *snapshot* against *rules*. Never raises on odd snapshots."""
    snapshot = snapshot or {}
    scope = snapshot.get("scope") or {}
    scope_active = bool(scope.get("active"))
    host = snapshot.get("host") or ""

    scored = []
    rejected = {}

    for name, rule in (rules or {}).items():
        matched = _text_hits(snapshot, name)

        # 5. negative text — a veto, evaluated before anything is scored.
        vetoes = _text_hits(snapshot, name + NEGATIVE_SUFFIX)
        if vetoes:
            rejected[name] = f"vetoed by none_text {vetoes}"
            continue

        # 3. host constraint — a hard filter when declared.
        hosts = rule.get("url_host")
        if hosts and host not in hosts:
            rejected[name] = f"host {host or '<none>'} not in {list(hosts)}"
            continue

        # 2. structural confirmation, and its disconfirmation.
        require = rule.get("require_locator")
        seen = _visibility(snapshot, require)
        if require and seen is False:
            rejected[name] = f"required locator {require} evaluated absent"
            continue
        structural = seen is True

        # The escape-hatch guard: a state that claims the flow is stuck must
        # not fire while a way out is still on screen.
        escape = next(
            (key for key in (rule.get("absent_locator") or [])
             if _visibility(snapshot, key) is True),
            None,
        )
        if escape:
            rejected[name] = f"escape hatch {escape} still available"
            continue

        if not matched and not structural:
            rejected[name] = "no phrase match and no structural confirmation"
            continue

        in_active_scope = scope_active and bool(matched)
        key = (
            in_active_scope,                 # 1
            structural,                      # 2
            bool(hosts),                     # 3
            bool(matched),                   # 4
            -rule.get("rank", DEFAULT_RANK),  # 6
            len(matched),                    # 7
        )
        scored.append((key, name, matched, structural, in_active_scope, bool(hosts)))

    if not scored:
        return Resolution(status=UNKNOWN, rejected=rejected,
                          reason="no state matched the snapshot")

    best = max(key for key, *_ in scored)
    winners = [entry for entry in scored if entry[0] == best]

    if len(winners) > 1:
        names = tuple(sorted(entry[1] for entry in winners))
        for entry in scored:
            if entry[0] != best:
                rejected.setdefault(entry[1], f"outranked by {names[0]}")
        return Resolution(
            status=AMBIGUOUS, candidates=names, rejected=rejected,
            reason="tied on every rule including rank; take another snapshot",
        )

    key, name, matched, structural, in_active_scope, host_pinned = winners[0]
    for entry in scored:
        if entry[1] != name:
            rejected.setdefault(entry[1], f"outranked by {name}")

    checks = []
    if in_active_scope:
        checks.append("active-dialog")
    if structural:
        checks.append("structural-confirmation")
    if host_pinned:
        checks.append("host-pinned")
    if matched:
        checks.append("phrase-match")
    checks.append("no-negative-guard")

    return Resolution(
        status=RESOLVED,
        state=name,
        candidates=(name,),
        evidence={
            "scope": (snapshot.get("scope") or {}).get("kind"),
            "phrases": matched,
            "selectors": [rules[name]["require_locator"]] if structural else [],
            "host_match": host_pinned,
            "fingerprint": snapshot.get("fingerprint", ""),
        },
        reason=" + ".join(checks),
        rejected=rejected,
    )


def explain(resolution):
    """Render a resolution as the log line a human debugs from."""
    lines = []
    if resolution.status == RESOLVED:
        lines.append(f"{resolution.state} selected")
        lines.append(f"because: {resolution.reason}")
        for label, value in sorted(resolution.evidence.items()):
            lines.append(f"  {label}: {value}")
    elif resolution.status == AMBIGUOUS:
        lines.append(f"AMBIGUOUS between {', '.join(resolution.candidates)}")
        lines.append(f"because: {resolution.reason}")
    else:
        lines.append("UNKNOWN")
        lines.append(f"because: {resolution.reason}")
    if resolution.rejected:
        lines.append("rejected:")
        for state, why in sorted(resolution.rejected.items()):
            lines.append(f"  {state} - {why}")
    return "\n".join(lines)
