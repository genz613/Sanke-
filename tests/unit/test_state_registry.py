"""StateRegistry: shipped states.json stays valid, and bad rules fail loudly."""

import re

import orjson
import pytest

from mail_engine.locators import Locators
from mail_engine.locators.state_registry import (
    NEGATIVE_SUFFIX,
    StateDefinitionError,
    StateRegistry,
)


def write(tmp_path, states):
    path = tmp_path / "states.json"
    path.write_bytes(orjson.dumps(states))
    return str(path)


# ------------------------------------------------------------ shipped table
def test_shipped_states_load_and_validate():
    registry = StateRegistry()
    rules = registry.rules()

    assert "OTP_CODE" in rules and "MAILBOX" in rules
    assert not any(name.startswith("_") for name in rules)   # doc block skipped


def test_shipped_terminal_states_reference_real_locator_keys():
    """A rule pointing at a locator key that does not exist can never confirm."""
    registry = StateRegistry()
    locators = Locators()

    for key in registry.locator_keys():
        assert locators.get_locators_safe(key), f"{key} is not in locators.json"


def test_otp_state_keeps_the_escape_hatch_guard():
    """Regression: the code prompt is only terminal with no password route."""
    rule = StateRegistry().rules()["OTP_CODE"]

    assert set(rule["absent_locator"]) == {"USE_PASSWORD", "PASSWORD_FIELD"}


# ------------------------------------------------------------- probe inputs
def test_phrase_map_namespaces_veto_phrases(tmp_path):
    path = write(tmp_path, {
        "OTP": {"any_text": ["enter the code"], "none_text": ["privacy"]},
    })
    phrases = StateRegistry(path).phrase_map()

    assert phrases == {
        "OTP": ["enter the code"],
        "OTP" + NEGATIVE_SUFFIX: ["privacy"],
    }


def test_locator_keys_cover_required_and_forbidden(tmp_path):
    path = write(tmp_path, {
        "OTP": {"any_text": ["code"], "require_locator": "IDENTITY_VERIFICATION",
                "absent_locator": ["USE_PASSWORD"]},
    })
    assert StateRegistry(path).locator_keys() == ["IDENTITY_VERIFICATION", "USE_PASSWORD"]


def test_css_probe_map_omits_keys_with_no_css_strategy():
    registry = StateRegistry()
    probes = registry.css_probe_map(Locators())

    # PASSWORD_FIELD has css in locators.json; a key that is xpath-only is left
    # out so the resolver reads it as "could not evaluate", not "absent".
    assert "PASSWORD_FIELD" in probes
    assert set(probes) <= set(registry.locator_keys())


# -------------------------------------------------------------- validation
@pytest.mark.parametrize("rule,message", [
    ({"any_text": ["x"], "colour": "red"}, "unknown field"),
    ({"any_text": ["x"], "rank": "high"}, "rank must be an integer"),
    ({"any_text": "not-a-list"}, "must be a list of non-empty strings"),
    ({"any_text": ["x"], "none_text": [""]}, "must be a list of non-empty strings"),
    ({"any_text": ["x"], "require_locator": ""}, "require_locator must be"),
    ({"rank": 5}, "needs any_text or require_locator"),
    ({"any_text": ["x"], "act": {"kind": "teleport"}}, "act.kind must be one of"),
    ({"any_text": ["x"], "act": "click"}, "act must be an object"),
])
def test_malformed_rules_raise_at_load_time(tmp_path, rule, message):
    path = write(tmp_path, {"BROKEN": rule})

    with pytest.raises(StateDefinitionError, match=message):
        StateRegistry(path)


@pytest.mark.parametrize("act,message", [
    ({"kind": "terminal"}, "needs condition in"),
    ({"kind": "terminal", "condition": "melted"}, "needs condition in"),
    ({"kind": "terminal", "condition": "verification"}, "needs verification_kind in"),
    ({"kind": "terminal", "condition": "verification", "verification_kind": "sms"},
     "needs verification_kind in"),
])
def test_terminal_acts_must_name_a_condition(tmp_path, act, message):
    path = write(tmp_path, {"T": {"any_text": ["x"], "absent_locator": [], "act": act}})

    with pytest.raises(StateDefinitionError, match=message):
        StateRegistry(path)


def test_terminal_act_must_declare_whether_an_escape_hatch_exists(tmp_path):
    """The Step 2 lesson: a terminal state fires on pages with a way out."""
    path = write(tmp_path, {
        "T": {"any_text": ["x"], "act": {"kind": "terminal", "condition": "blocked"}},
    })

    with pytest.raises(StateDefinitionError, match="must declare absent_locator"):
        StateRegistry(path)


def test_an_empty_absent_locator_records_that_there_is_genuinely_no_escape():
    """A CAPTCHA has no way out; [] says that was checked, not overlooked."""
    rules = StateRegistry().rules()

    assert rules["HUMAN_CHALLENGE"]["absent_locator"] == []
    assert rules["OTP_CODE"]["absent_locator"] == ["USE_PASSWORD", "PASSWORD_FIELD"]


def test_no_shipped_state_names_a_sender_status():
    """states.json reports conditions; RecoveryManager owns row statuses."""
    raw = open(StateRegistry().path, encoding="utf-8").read()

    for status in ("NEED_VERIFICATION", "NOT_LOGINED", "PENDING", "USED"):
        assert status not in raw.split('"_README"', 1)[-1].split("]", 1)[-1]


def test_dismiss_acts_must_name_their_container(tmp_path):
    """A page-wide Close would undo the safety the state engine adds."""
    path = write(tmp_path, {
        "CARD": {"any_text": ["x"], "act": {"kind": "dismiss", "locator": "CLOSE"}},
    })

    with pytest.raises(StateDefinitionError, match="needs container"):
        StateRegistry(path)


@pytest.mark.parametrize("kind", ["fill", "click", "dismiss"])
def test_acting_kinds_must_name_a_locator(tmp_path, kind):
    act = {"kind": kind}
    if kind == "dismiss":
        act["container"] = "CARD"
    path = write(tmp_path, {"S": {"any_text": ["x"], "act": act}})

    with pytest.raises(StateDefinitionError, match=f"a {kind} act needs locator"):
        StateRegistry(path)


def test_locator_keys_include_act_targets_and_containers():
    keys = StateRegistry().locator_keys()

    assert "DOWNLOAD_APP_MODAL" in keys and "DOWNLOAD_APP_CLOSE" in keys
    assert "NEXT_BUTTON" in keys and "SIGN_IN" in keys


def test_then_click_is_only_allowed_on_fill_acts(tmp_path):
    path = write(tmp_path, {"S": {"any_text": ["x"], "act": {
        "kind": "click", "locator": "USE_PASSWORD", "then_click": "NEXT_BUTTON",
    }}})

    with pytest.raises(StateDefinitionError, match="then_click must name a locator on a fill act"):
        StateRegistry(path)


def test_fill_act_must_name_its_value_source(tmp_path):
    path = write(tmp_path, {"S": {"any_text": ["x"], "act": {
        "kind": "fill", "locator": "EMAIL_FIELD", "then_click": "NEXT_BUTTON",
    }}})

    with pytest.raises(StateDefinitionError, match="fill act needs a value source"):
        StateRegistry(path)


@pytest.mark.parametrize("rule,field", [
    ({"any_text": ["x"], "require_locator": "NO_SUCH_KEY"}, "require_locator"),
    ({"any_text": ["x"], "absent_locator": ["NO_SUCH_KEY"]}, "absent_locator"),
    ({"any_text": ["x"], "act": {"kind": "click", "locator": "NO_SUCH_KEY"}}, "act.locator"),
    ({"any_text": ["x"], "act": {"kind": "fill", "locator": "EMAIL_FIELD",
                                 "from": "email", "then_click": "NO_SUCH_KEY"}}, "act.then_click"),
    ({"any_text": ["x"], "act": {"kind": "dismiss", "locator": "USE_PASSWORD",
                                 "container": "NO_SUCH_KEY"}}, "act.container"),
])
def test_unknown_locator_references_are_caught_at_load(tmp_path, rule, field):
    """If states.json loads, every symbolic reference in it is known to exist."""
    path = write(tmp_path, {"S": rule})

    with pytest.raises(StateDefinitionError, match=f"{re.escape(field)} names unknown locator"):
        StateRegistry(path, locators=Locators())


def test_expect_naming_an_unknown_state_is_caught_at_load(tmp_path):
    """A typo would otherwise make every transition silently look unexpected."""
    path = write(tmp_path, {
        "A": {"any_text": ["x"], "act": {"kind": "click", "locator": "USE_PASSWORD",
                                         "expect": ["TYPOED_STATE"]}},
    })

    with pytest.raises(StateDefinitionError, match="names unknown state"):
        StateRegistry(path)


def test_shipped_table_passes_the_full_reference_check():
    assert StateRegistry(locators=Locators()).rules()


def test_rank_defaults_when_omitted(tmp_path):
    path = write(tmp_path, {"OTP": {"any_text": ["code"]}})
    assert StateRegistry(path).rules()["OTP"]["rank"] == 50
