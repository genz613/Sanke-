"""StateRegistry — loads and validates states.json, and shapes probe inputs.

Division of labour for the navigation engine:

    StateRegistry   loading + validation            (this module)
    StateProbe      observation                     (state_probe.py)
    StateResolver   evidence evaluation + precedence(state_resolver.py)

The probe knows nothing about states, and the resolver knows nothing about
files. The registry is the only place that reads configuration, so the other
two stay trivially testable.

``none_text`` phrases are handed to the probe under a namespaced key
(``"<STATE>::none"``) rather than as a separate probe feature. That keeps the
probe a dumb sensor — it just matches phrases — while the resolver reads the
namespaced hits as vetoes. It also means negative phrases are matched against
the probe's *full* scope text, not the 400-character logging sample.
"""

import os

import orjson

# Namespace for a state's veto phrases inside the flat probe phrase map.
NEGATIVE_SUFFIX = "::none"

_ALLOWED_FIELDS = {
    "rank", "url_host", "any_text", "none_text",
    "require_locator", "absent_locator", "act",
}
_ACT_FIELDS = {
    "kind", "locator", "container", "from", "then_click",
    "expect", "expect_not", "condition", "verification_kind", "reason",
}
_ACT_KINDS = {"fill", "click", "terminal", "dismiss", "done"}

# A terminal act names the CONDITION the page reports, never a sender status.
# Escalation turns a condition into a typed exception; RecoveryManager remains
# the only thing that decides what happens to the row.
_CONDITIONS = {"blocked", "verification", "limit", "credentials"}
_VERIFICATION_KINDS = {"human", "otp", "security_info"}

DEFAULT_RANK = 50


class StateDefinitionError(ValueError):
    """states.json is malformed. Raised at load time, never at decision time."""


class StateRegistry:
    def __init__(self, path=None, locators=None):
        """``locators`` opts into cross-file checking of every locator key.

        With it supplied, a successful load means every symbolic reference in
        states.json is known to exist, so a runtime miss is the page changing
        rather than a configuration typo.
        """
        if path is None:
            path = os.path.join(os.path.dirname(__file__), "states.json")
        self.path = path
        with open(path, "rb") as handle:
            raw = orjson.loads(handle.read())
        # Keys starting with "_" are documentation blocks, not states.
        self._rules = {
            name: self._validate(name, rule)
            for name, rule in raw.items() if not name.startswith("_")
        }
        # Expectations are cross-rule, so they can only be checked once every
        # state is known. A typo here would silently make every transition
        # look unexpected.
        for name, rule in self._rules.items():
            act = rule.get("act") or {}
            for field in ("expect", "expect_not"):
                for target in act.get(field, ()):  # already a tuple
                    if target not in self._rules:
                        raise StateDefinitionError(
                            f"{name}: act.{field} names unknown state {target!r}"
                        )

        if locators is not None:
            self._check_locator_references(locators)

    def _check_locator_references(self, locators):
        """Every locator key a rule names must exist in the locator registry."""
        for name, rule in self._rules.items():
            act = rule.get("act") or {}
            referenced = [
                ("require_locator", rule.get("require_locator")),
                ("act.locator", act.get("locator")),
                ("act.then_click", act.get("then_click")),
                ("act.container", act.get("container")),
            ]
            referenced += [("absent_locator", key) for key in rule.get("absent_locator") or []]
            for field, key in referenced:
                if key and not locators.get_locators_safe(key):
                    raise StateDefinitionError(
                        f"{name}: {field} names unknown locator {key!r}"
                    )

    # ------------------------------------------------------------------
    @staticmethod
    def _validate(name, rule):
        if not isinstance(rule, dict):
            raise StateDefinitionError(f"{name}: expected an object, got {type(rule).__name__}")

        unknown = set(rule) - _ALLOWED_FIELDS
        if unknown:
            raise StateDefinitionError(f"{name}: unknown field(s) {sorted(unknown)}")

        rank = rule.get("rank", DEFAULT_RANK)
        if not isinstance(rank, int) or isinstance(rank, bool):
            raise StateDefinitionError(f"{name}: rank must be an integer")

        for field in ("any_text", "none_text", "url_host", "absent_locator"):
            value = rule.get(field)
            if value is None:
                continue
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise StateDefinitionError(f"{name}: {field} must be a list of non-empty strings")

        require = rule.get("require_locator")
        if require is not None and not (isinstance(require, str) and require.strip()):
            raise StateDefinitionError(f"{name}: require_locator must be a non-empty string")

        if not rule.get("any_text") and not require:
            raise StateDefinitionError(
                f"{name}: needs any_text or require_locator, or it can never be a candidate"
            )

        act = rule.get("act")
        if act is not None:
            if not isinstance(act, dict):
                raise StateDefinitionError(f"{name}: act must be an object")
            if act.get("kind") not in _ACT_KINDS:
                raise StateDefinitionError(
                    f"{name}: act.kind must be one of {sorted(_ACT_KINDS)}"
                )
            unknown_act = set(act) - _ACT_FIELDS
            if unknown_act:
                raise StateDefinitionError(
                    f"{name}: unknown act field(s) {sorted(unknown_act)}"
                )
            for field in ("expect", "expect_not"):
                value = act.get(field)
                if value is None:
                    continue
                names = [value] if isinstance(value, str) else value
                if not isinstance(names, list) or not all(
                    isinstance(item, str) and item.strip() for item in names
                ):
                    raise StateDefinitionError(
                        f"{name}: act.{field} must be a state name or a list of them"
                    )
            if act.get("kind") == "dismiss" and not act.get("container"):
                # The container boundary is part of the action contract: a
                # close control is only ever reached inside its owning card.
                # A page-wide "Close" would undo the safety the state engine
                # is here to add.
                raise StateDefinitionError(
                    f"{name}: a dismiss act needs container, the card it closes"
                )
            if act.get("kind") in ("fill", "click", "dismiss") and not act.get("locator"):
                raise StateDefinitionError(f"{name}: a {act['kind']} act needs locator")
            if act.get("kind") == "fill" and not (isinstance(act.get("from"), str) and act["from"].strip()):
                raise StateDefinitionError(f"{name}: a fill act needs a value source")
            if "then_click" in act:
                if act["kind"] != "fill" or not isinstance(act["then_click"], str) or not act["then_click"].strip():
                    raise StateDefinitionError(
                        f"{name}: act.then_click must name a locator on a fill act"
                    )
            if act.get("kind") == "terminal":
                if act.get("condition") not in _CONDITIONS:
                    raise StateDefinitionError(
                        f"{name}: a terminal act needs condition in {sorted(_CONDITIONS)}"
                    )
                verification = act["condition"] == "verification"
                if verification and act.get("verification_kind") not in _VERIFICATION_KINDS:
                    raise StateDefinitionError(
                        f"{name}: verification needs verification_kind in "
                        f"{sorted(_VERIFICATION_KINDS)}"
                    )
                if "absent_locator" not in rule:
                    # A terminal state says the account has no way forward, so
                    # the author has to have looked for one. The "Verify your
                    # email" card ships a "Use your password" link; a CAPTCHA
                    # ships nothing. Declaring [] records that it was checked
                    # and there is genuinely no escape hatch.
                    raise StateDefinitionError(
                        f"{name}: a terminal act must declare absent_locator "
                        f"(use [] if the screen truly has no escape hatch)"
                    )

        normalized = dict(rule)
        normalized["rank"] = rank
        if act:
            act = dict(act)
            for field in ("expect", "expect_not"):
                if field in act:
                    value = act[field]
                    act[field] = (value,) if isinstance(value, str) else tuple(value)
            normalized["act"] = act
        return normalized

    # ------------------------------------------------------------------
    def rules(self):
        """The validated rule table, for the resolver."""
        return dict(self._rules)

    def phrase_map(self):
        """Flat {probe key: [phrase]} map, vetoes under ``<STATE>::none``."""
        phrases = {}
        for name, rule in self._rules.items():
            if rule.get("any_text"):
                phrases[name] = list(rule["any_text"])
            if rule.get("none_text"):
                phrases[name + NEGATIVE_SUFFIX] = list(rule["none_text"])
        return phrases

    def locator_keys(self):
        """Every locator key the rules reference — required, forbidden or acted on."""
        keys = set()
        for rule in self._rules.values():
            if rule.get("require_locator"):
                keys.add(rule["require_locator"])
            keys.update(rule.get("absent_locator") or [])
            act = rule.get("act") or {}
            for field in ("locator", "then_click", "container"):
                if act.get(field):
                    keys.add(act[field])
        return sorted(keys)

    def css_probe_map(self, locators):
        """CSS-only probes for every referenced locator key.

        Keys with no CSS strategy are omitted by ``css_probes_for``, which the
        resolver reads as "could not evaluate" rather than "absent".
        """
        from mail_engine.locators.state_probe import css_probes_for

        return css_probes_for(locators, self.locator_keys())
