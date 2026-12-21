import json
import tempfile
import unittest
from pathlib import Path

from tools.session_archive import keep_reason, unreported


class TestKeepReason(unittest.TestCase):
    def test_unwritten_archives_every_role(self):
        for config in ({}, {"runtime": None}, {"runtime": {}}):
            self.assertIsNone(keep_reason(config, "implementer"))

    def test_off_keeps_all_and_a_listed_role_is_kept_alone(self):
        self.assertIn("auto_archive", keep_reason({"runtime": {"auto_archive": False}}, "advisor"))
        kept = {"runtime": {"auto_archive_keep": ["advisor"]}}
        self.assertIn("advisor", keep_reason(kept, "advisor"))
        self.assertIsNone(keep_reason(kept, "implementer"))


class TestUnreported(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()

    def write(self, workflow, sessions):
        (self.root / ".yunstack" / "workflow.yaml").write_text(workflow, encoding="utf-8")
        (self.root / ".yunstack" / "state.json").write_text(json.dumps({"sessions": sessions}), encoding="utf-8")

    def test_no_state_gives_no_lines(self):
        self.assertEqual(unreported(self.root, lambda spec, role: True), [])

    def test_names_picked_sessions_but_never_the_coordinator(self):
        self.write("preset: personal-app\nruntime:\n  platform: mira\n",
                   [{"address": "impl-1", "role": "implementer", "spec": "s"},
                    {"address": "main", "role": "coordinator", "spec": None},
                    {"address": "other", "role": "implementer", "spec": "t"}, "junk", {"role": 3}])
        lines = unreported(self.root, lambda spec, role: spec == "s" or role == "coordinator")
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[1], r"impl-1（implementer）：.*platform_ctl\.py.* accept impl-1$")

    def test_broken_settings_give_one_line_and_none_platform_gives_none(self):
        rows = [{"address": "impl-1", "role": "implementer", "spec": "s"}]
        self.write("preset: personal-app\nruntime:\n  auto_archive: maybe\n", rows)
        self.assertEqual(len(unreported(self.root, lambda spec, role: True)), 1)
        self.write("preset: personal-app\nruntime:\n  platform: none\n", rows)
        self.assertEqual(unreported(self.root, lambda spec, role: True), [])


if __name__ == "__main__":
    unittest.main()
