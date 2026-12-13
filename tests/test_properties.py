"""Property tests: rules that must hold for any input, checked with generated data (V1)."""
import copy
import tempfile
import unittest
from pathlib import Path

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from tools.retro_filter import EXCEPTION_PRIORITY, filter_retro_decisions
from tools.workflow_config import deep_merge, parse_yaml_text

KEYS = st.from_regex(r"[a-z][a-z0-9_]{0,8}", fullmatch=True)
SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**6, max_value=10**6),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    # shortcut: raw control chars (e.g. carriage return) are outside the documented YAML subset; widen if configs ever need them.
    st.text(
        alphabet=st.characters(blacklist_categories=("Cc", "Cs"), whitelist_characters=chr(10)),
        max_size=12,
    ),
)
NESTED = st.recursive(
    SCALARS | st.lists(SCALARS, max_size=4),
    lambda children: st.dictionaries(KEYS, children, min_size=1, max_size=4),
    max_leaves=12,
)
CONFIGS = st.dictionaries(KEYS, NESTED, max_size=5)

ALL_CATEGORIES = list("ABCDEFGHI") + ["auto", "assume", "experiment", "ask"]


def _emit_scalar(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"' + escaped + '"'


def _emit_yaml(mapping, indent=0):
    """Write the YAML subset that parse_yaml_text documents as supported."""
    lines = []
    pad = " " * indent
    for key, value in mapping.items():
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            lines.extend(_emit_yaml(value, indent + 2))
        elif isinstance(value, list):
            if not value:
                lines.append(f"{pad}{key}: []")
            else:
                lines.append(f"{pad}{key}:")
                lines.extend(f"{pad}  - {_emit_scalar(item)}" for item in value)
        else:
            lines.append(f"{pad}{key}: {_emit_scalar(value)}")
    return lines


class TestDeepMergeProperties(unittest.TestCase):
    @settings(suppress_health_check=[HealthCheck.too_slow])  # a busy machine makes generating nested configs too slow; the assertions never failed
    @given(CONFIGS)
    def test_merge_with_empty_is_identity(self, base):
        self.assertEqual(deep_merge(base, {}), base)
        self.assertEqual(deep_merge({}, base), base)

    @settings(suppress_health_check=[HealthCheck.too_slow])  # a busy machine makes generating nested configs too slow; the assertions never failed
    @given(CONFIGS)
    def test_merge_with_itself_is_unchanged(self, base):
        self.assertEqual(deep_merge(base, base), base)

    @settings(suppress_health_check=[HealthCheck.too_slow])  # a busy machine makes generating nested configs too slow; the assertions never failed
    @given(CONFIGS, CONFIGS)
    def test_merge_is_idempotent(self, base, override):
        once = deep_merge(base, override)
        self.assertEqual(deep_merge(once, override), once)

    @settings(suppress_health_check=[HealthCheck.too_slow])  # a busy machine makes generating nested configs too slow; the assertions never failed
    @given(CONFIGS, CONFIGS)
    def test_merge_does_not_mutate_inputs(self, base, override):
        base_before = copy.deepcopy(base)
        override_before = copy.deepcopy(override)
        result = deep_merge(base, override)
        self.assertEqual(base, base_before)
        self.assertEqual(override, override_before)
        for key, value in result.items():
            if isinstance(value, (dict, list)):
                self.assertIsNot(value, base.get(key))
                self.assertIsNot(value, override.get(key))


class TestParseYamlProperties(unittest.TestCase):
    @given(CONFIGS)
    @example({"path": "C:" + chr(92) + "new"})  # backslash before "n" was decoded as a newline
    def test_yaml_round_trip(self, config):
        text = "\n".join(_emit_yaml(config))
        self.assertEqual(parse_yaml_text(text), config)


class TestRetroFilterProperties(unittest.TestCase):
    @settings(max_examples=60, deadline=None)
    @given(
        st.lists(st.lists(st.sampled_from(ALL_CATEGORIES), max_size=12), min_size=1, max_size=3),
        st.integers(min_value=0, max_value=10),
    )
    def test_counts_balance_and_queue_is_capped(self, specs, max_items):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for spec_index, categories in enumerate(specs):
                rows = [
                    "| # | 問題 | 選擇 | 理由 | 在哪個階段發現 | 類別 |",
                    "|---|---|---|---|---|---|",
                ]
                rows += [f"| {i} | q | c | r | plan | {cat} |" for i, cat in enumerate(categories, 1)]
                spec_dir = root / f"{spec_index:03d}-demo"
                spec_dir.mkdir()
                (spec_dir / "decisions.md").write_text("\n".join(rows) + "\n", encoding="utf-8")

            result = filter_retro_decisions(root, max_human_items=max_items)

        total_rows = sum(len(categories) for categories in specs)
        queue = result["review_queue"]
        self.assertEqual(result["total"], total_rows)
        self.assertEqual(result["auto_passed"] + result["exception_total"], result["total"])
        self.assertEqual(len(queue), min(max_items, result["exception_total"]))
        self.assertEqual(result["overflow_count"], result["exception_total"] - len(queue))
        priorities = [item["priority"] for item in queue]
        self.assertEqual(priorities, sorted(priorities, reverse=True))
        for item in queue:
            self.assertIn(item["category"], EXCEPTION_PRIORITY)


if __name__ == "__main__":
    unittest.main()
