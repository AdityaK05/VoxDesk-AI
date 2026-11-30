import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "clinic.sqlite3"

    def command(self, *args, expected=0):
        process = subprocess.run(
            [sys.executable, "-B", "-S", "-m", "voxdesk", *args], cwd=ROOT,
            env={**os.environ, "VOXDESK_DB": str(self.path)},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, expected, process.stderr or process.stdout)
        return json.loads(process.stderr if expected else process.stdout)

    def test_inventory_and_uninitialized_list_do_not_mutate_storage(self):
        report = self.command("doctor")
        self.assertEqual(report["database"], {"path": str(self.path.resolve()), "exists": False})
        self.assertIn("ollama", report["commands_on_path"])
        self.assertEqual(report["live_call"], "not tested")
        self.assertIn("init", self.command("list", expected=1)["error"])
        self.assertFalse(self.path.exists())

    def test_db_flag_overrides_environment(self):
        other = self.path.with_name("other.sqlite3")
        self.command("--db", str(other), "init")
        self.assertTrue(other.is_file())
        self.assertFalse(self.path.exists())

    def test_workflow_across_separate_processes(self):
        self.assertEqual(self.command("init")["schema_version"], 3)
        name = "\u0905\u0928\u0941"
        booked = self.command("book", "--name", name, "--start", "2099-06-10T09:00+05:30", "--minutes", "45")
        reference = str(booked["id"])
        self.assertEqual(booked["name"], name)
        self.assertIn("overlaps", self.command("book", "--name", "Example", "--start", "2099-06-10T03:45Z", expected=1)["error"])
        moved = self.command("reschedule", reference, "--start", "2099-06-11T09:00+05:30")
        self.assertEqual(moved["ends_at"], "2099-06-11T04:15:00Z")
        self.assertEqual(self.command("list"), [moved])
        cancelled = self.command("cancel", reference)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.command("list"), [])
        self.assertEqual(self.command("list", "--all"), [cancelled])
        self.assertEqual(self.command("calls"), [])