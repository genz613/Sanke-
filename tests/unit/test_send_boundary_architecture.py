"""Keep known Send controls out of unguarded native-click call sites."""

import ast
from pathlib import Path

import pytest


SEND_KEYS = {'SEND_BUTTON', 'ATTACHMENT_REMINDER_SEND'}


def unguarded_send_lookups(source):
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {'get_locators', '_retry_find', 'get_js_inject_safe'}:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        if node.args[0].value not in SEND_KEYS:
            continue
        ancestor = node
        while ancestor in parents and not isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ancestor = parents[ancestor]
        if isinstance(ancestor, ast.FunctionDef) and ancestor.name == '_click_send':
            continue
        parent = parents.get(node)
        # Reading Send visibility in the result observer is allowed. Locating a
        # clickable control anywhere else must go through _click_send instead.
        if (isinstance(ancestor, ast.FunctionDef) and ancestor.name == '_wait_for_send_result'
                and isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute)
                and parent.func.attr == 'safe_find_any'):
            continue
        violations.append(node.lineno)
    return violations


def test_production_send_locators_are_confined_to_guard_or_result_observer():
    root = Path(__file__).resolve().parents[2] / 'mail_engine'
    violations = {
        str(path.relative_to(root)): lines
        for path in root.rglob('*.py')
        if (lines := unguarded_send_lookups(path.read_text(encoding='utf-8')))
    }
    assert violations == {}


@pytest.mark.parametrize('key', sorted(SEND_KEYS))
def test_architecture_check_rejects_legacy_direct_send_click(key):
    source = f'''
def modal(self):
    self.utils.safe_click_any(self.loc.get_locators({key!r}), timeout=1)
'''
    assert unguarded_send_lookups(source) == [3]
