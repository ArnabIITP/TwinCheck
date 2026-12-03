from __future__ import annotations
import unittest
from twincheck.cli import build_parser


class NounVerbCliTests(unittest.TestCase):
    def test_diff_cli_alias_parses(self):
        args = build_parser().parse_args([
            "diff", "cli", "--reference", "python old.py", "--candidate", "python new.py",
        ])
        self.assertEqual(args.subcommand, "diff")
        self.assertEqual(args.diff_command, "cli")

    def test_diff_http_alias_parses(self):
        args = build_parser().parse_args([
            "diff", "http", "--reference-url", "http://127.0.0.1:8001",
            "--candidate-url", "http://127.0.0.1:8002", "--schema", "schema.json",
        ])
        self.assertEqual(args.diff_command, "http")
        self.assertEqual(args.method, "POST")

    def test_explore_and_pack_aliases_parse(self):
        explore = build_parser().parse_args([
            "explore", "--reference-url", "http://127.0.0.1:8001",
            "--candidate-url", "http://127.0.0.1:8002",
            "--sequence", "sequence.json", "--reset-sequence", "reset.json",
        ])
        self.assertEqual(explore.subcommand, "explore")
        pack = build_parser().parse_args([
            "pack", "to-pytest", "report.json", "--output", "test_repro.py",
        ])
        self.assertEqual(pack.pack_command, "to-pytest")
        self.assertEqual(pack.export_format, "pytest")

    def test_legacy_flat_commands_are_hidden_from_help_but_parseable(self):
        parser = build_parser()
        help_text = parser.format_help()
        self.assertNotIn("compare-http-sequence", help_text)
        args = parser.parse_args(["compare", "--reference", "python a", "--candidate", "python b"])
        self.assertEqual(args.subcommand, "compare")


if __name__ == "__main__":
    unittest.main()
