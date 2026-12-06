import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYNC = Path(__file__).resolve().parents[2] / "deploy/openclaw/sync-agents.py"
BEGIN = b"<!-- BEGIN ROBERT OPERATOR INSTRUCTIONS -->"
END = b"<!-- END ROBERT OPERATOR INSTRUCTIONS -->"


class OpenClawAgentsSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temp)
        self.source = root / "source.md"
        self.source.write_text("# Robert\n", encoding="utf-8")
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "AGENTS.md"

    def sync(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SYNC), "--source", str(self.source), str(self.workspace), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_updates_only_managed_section_and_preserves_permissions(self) -> None:
        bom = b"\xef\xbb\xbf"
        personal = b"# Personal settings\r\nKeep these exact bytes.\r\n"
        self.target.write_bytes(bom + personal)
        self.target.chmod(0o640)

        self.assertEqual(self.sync("--check").returncode, 1)
        self.assertEqual(self.target.read_bytes(), bom + personal)
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.target.read_bytes(), bom + BEGIN + b"\n# Robert\n" + END + b"\n\n" + personal)

        self.source.write_text("# Updated instructions\n", encoding="utf-8")
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(
            self.target.read_bytes(), bom + BEGIN + b"\n# Updated instructions\n" + END + b"\n\n" + personal
        )
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
        inode = self.target.stat().st_ino
        self.assertEqual(self.sync("--check").returncode, 0)
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.target.stat().st_ino, inode)

    def test_refuses_ambiguous_markers_without_rewriting(self) -> None:
        broken = BEGIN + b"\nIncomplete block\n"
        self.target.write_bytes(broken)

        result = self.sync()

        self.assertEqual(result.returncode, 2)
        self.assertIn("ambiguous Robert block", result.stderr)
        self.assertEqual(self.target.read_bytes(), broken)

    def test_refuses_a_symlinked_workspace_file(self) -> None:
        original = self.workspace / "other.md"
        original.write_text("Personal settings\n", encoding="utf-8")
        self.target.symlink_to(original)

        self.assertEqual(self.sync().returncode, 2)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(original.read_text(encoding="utf-8"), "Personal settings\n")
