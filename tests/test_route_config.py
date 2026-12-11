# SPDX-License-Identifier: MIT
"""routeConfig: the strict YAML-subset settings file, its writer and the legacy .env fallback."""
import importlib.util
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "route_config", Path(__file__).resolve().parents[1] / "routeConfig.py")
cfg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cfg)

VALID = '''# top comment
openrouter:
  model: "vendor/model"   # trailing comment
  api_key: "sk-or-v1-abcdefghijkl"
local:
  url: http://127.0.0.1:11434/v1/messages
  model: 'it''s'
  allow_remote: false
  api_key:
'''


class ParseTests(unittest.TestCase):
    def test_accepts_the_documented_shapes(self):
        doc = cfg.parse(VALID)
        self.assertEqual(doc.errors, [])
        self.assertEqual(doc.sections["openrouter"]["values"],
                         {"model": "vendor/model", "api_key": "sk-or-v1-abcdefghijkl"})
        local = doc.sections["local"]["values"]
        self.assertEqual(local["url"], "http://127.0.0.1:11434/v1/messages")  # ':' and '/' are fine
        self.assertEqual(local["model"], "it's")
        self.assertEqual(local["allow_remote"], "false")  # always a string
        self.assertEqual(local["api_key"], "")

    def test_quotes_comments_and_escapes(self):
        cases = {
            'model: "a # not a comment"': "a # not a comment",
            "model: 'a # not a comment'": "a # not a comment",
            'model: "say \\"hi\\" \\\\ bye"': 'say "hi" \\ bye',
            "model: plain value # comment": "plain value",
            "model: a#b": "a#b",
            'model: ""': "",
            "model:   ": "",
            "model: 한글 모델 🚀": "한글 모델 🚀",
        }
        for line, expected in cases.items():
            doc = cfg.parse("openrouter:\n  " + line + "\n")
            self.assertEqual(doc.sections["openrouter"]["errors"], [], line)
            self.assertEqual(doc.sections["openrouter"]["values"]["model"], expected, line)

    def test_bom_and_crlf_are_accepted(self):
        doc = cfg.parse("\ufeffopenrouter:\r\n  model: \"x\"\r\n")
        self.assertEqual(doc.sections["openrouter"]["values"], {"model": "x"})

    def test_unsupported_syntax_is_rejected_with_a_line_number_and_no_value(self):
        secret = "SECRET-VALUE-123"
        bad = {
            "tab": f"openrouter:\n\tmodel: {secret}\n",
            "anchor": f"openrouter:\n  model: &a {secret}\n",
            "alias": "openrouter:\n  model: *a\n",
            "block": f"openrouter:\n  model: |\n    {secret}\n",
            "folded": "openrouter:\n  model: >\n",
            "list": f"openrouter:\n  - {secret}\n",
            "flow map": f"openrouter:\n  model: {{a: {secret}}}\n",
            "flow list": f"openrouter:\n  model: [{secret}]\n",
            "nested": f"openrouter:\n  model:\n    deeper: {secret}\n",
            "mapping in scalar": f"openrouter:\n  model: a: {secret}\n",
            "no space after colon": f"openrouter:\n  model:{secret}\n",
            "bad indent": f"openrouter:\n    model: {secret}\n",
            "odd indent": f"openrouter:\n model: {secret}\n",
            "unknown key": f"openrouter:\n  modle: {secret}\n",
            "duplicate key": f'openrouter:\n  model: "a"\n  model: "{secret}"\n',
            "duplicate section": f'openrouter:\n  model: "a"\nopenrouter:\n  model: "{secret}"\n',
            "unterminated": f'openrouter:\n  model: "{secret}\n',
            "trailing text": f'openrouter:\n  model: "a" {secret}\n',
            "unknown escape": f'openrouter:\n  model: "\\n{secret}"\n',
            "control char": f'openrouter:\n  model: "a\x01{secret}"\n',
            "line separator": f'openrouter:\n  model: "a\u2028{secret}"\n',
        }
        for name, text in bad.items():
            doc = cfg.parse(text)
            error = doc.first_error("openrouter")
            self.assertIsNotNone(error, name)
            self.assertIsInstance(error.line, int, name)
            self.assertNotIn(secret, str(error), name)

    def test_top_level_garbage_is_a_document_error(self):
        for text in ("model: x\n", "- a\n", "openrouter\n", "{a: 1}\n"):
            doc = cfg.parse(text)
            self.assertTrue(doc.errors, text)
        # and it blocks every service, unlike a section-scoped error
        self.assertIsNotNone(cfg.parse("model: x\nlocal:\n  model: m\n").first_error("local"))

    def test_an_error_in_one_section_does_not_block_the_other(self):
        doc = cfg.parse('openrouter:\n  modle: "x"\nlocal:\n  model: "m"\n')
        self.assertIsNotNone(doc.first_error("openrouter"))
        self.assertIsNone(doc.first_error("local"))

    def test_unknown_sections_are_ignored_whatever_their_syntax(self):
        text = ('openrouter:\n  model: "m"\nfuture:\n  kind: codex\n  nested:\n    - a\n    - {b: [1]}\n'
                'local:\n  model: "l"\n')
        doc = cfg.parse(text)
        self.assertEqual(doc.errors, [])
        self.assertEqual(doc.sections["openrouter"]["values"], {"model": "m"})
        self.assertEqual(doc.sections["local"]["values"], {"model": "l"})
        self.assertNotIn("future", doc.sections)

    def test_unicode_line_separators_do_not_split_lines(self):
        # str.splitlines() would turn the text after U+2028 / U+0085 / U+000B into a phantom line
        for separator in (" ", " ", "\u0085", "\x0b", "\x0c", "\x1c"):
            text = f'# note{separator} junk: here\nopenrouter:\n  model: "m"\n'
            doc = cfg.parse(text)
            self.assertEqual(doc.errors, [], repr(separator))
            self.assertEqual(doc.sections["openrouter"]["values"], {"model": "m"}, repr(separator))
            out = cfg.update_text(text, "openrouter", {"model": "n"})
            self.assertIn(f"# note{separator} junk: here\n", out, repr(separator))

    def test_fuzz_never_raises_and_always_returns_a_document(self):
        rng = random.Random(1234)
        alphabet = list('abcxyz ":\'#-&*|>[]{}\\\t\r\n\u2028é한') + ["openrouter:\n", "local:\n", "  model: "]
        for _ in range(3000):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
            doc = cfg.parse(text)
            self.assertIsInstance(doc.sections, dict)
            for name in ("openrouter", "local"):
                doc.first_error(name)


class UpdateTextTests(unittest.TestCase):
    def test_updates_in_place_and_keeps_everything_else(self):
        out = cfg.update_text(VALID, "openrouter", {"model": "vendor/new", "api_key": None})
        self.assertIn("# top comment", out)
        self.assertIn('  model: "vendor/new"', out)
        self.assertIn('  api_key: "sk-or-v1-abcdefghijkl"', out)
        self.assertIn("  url: http://127.0.0.1:11434/v1/messages", out)  # other section untouched
        self.assertEqual(cfg.parse(out).sections["openrouter"]["values"]["model"], "vendor/new")

    def test_appends_missing_keys_after_the_last_entry_and_missing_sections_at_the_end(self):
        out = cfg.update_text("openrouter:\n  model: \"m\"\n# between\nlocal:\n  model: \"l\"\n",
                              "openrouter", {"api_key": "sk-or-x"})
        self.assertLess(out.index('  api_key: "sk-or-x"'), out.index("# between"))
        out = cfg.update_text("openrouter:\n  model: \"m\"\n", "local", {"model": "l"})
        self.assertTrue(out.endswith('local:\n  model: "l"\n'))
        self.assertEqual(cfg.parse(out).sections["local"]["values"], {"model": "l"})

    def test_none_for_a_missing_key_adds_nothing_and_an_empty_string_is_written(self):
        base = 'openrouter:\n  model: "m"\n'
        self.assertEqual(cfg.update_text(base, "openrouter", {"api_key": None}), base)
        out = cfg.update_text(base, "openrouter", {"api_key": ""})
        self.assertEqual(cfg.parse(out).sections["openrouter"]["values"]["api_key"], "")

    def test_duplicate_managed_keys_are_collapsed(self):
        out = cfg.update_text('openrouter:\n  model: "a"\n  model: "b"\n', "openrouter", {"model": "c"})
        self.assertEqual(out.count("model:"), 1)

    def test_unknown_sections_and_their_content_survive_byte_for_byte(self):
        future = 'future:\n  kind: codex\n  extra:\n    - {a: 1}\n'
        out = cfg.update_text('openrouter:\n  model: "m"\n' + future, "openrouter", {"model": "n"})
        self.assertIn(future, out)

    def test_crlf_files_stay_crlf(self):
        out = cfg.update_text('openrouter:\r\n  model: "m"\r\n', "openrouter", {"model": "n"})
        self.assertEqual(out, 'openrouter:\r\n  model: "n"\r\n')

    def test_section_headers_may_carry_a_leading_bom(self):
        # parse() strips a leading BOM, so update_text must match the header
        # BOM-insensitively: without that, an update would append a second section and
        # the next read would refuse the duplicated file.
        text = '\ufeffopenrouter:\n  model: "m"\nlocal:\n  model: "l"\n'
        out = cfg.update_text(text, "openrouter", {"model": "n"})
        self.assertEqual(out.count("openrouter:"), 1)
        doc = cfg.parse(out)
        self.assertEqual(doc.errors, [])
        self.assertFalse(doc.sections["openrouter"]["errors"])
        self.assertEqual(doc.sections["openrouter"]["values"]["model"], "n")
        self.assertEqual(doc.sections["local"]["values"]["model"], "l")

    def test_values_round_trip_through_the_writer(self):
        tricky = ['plain', 'with "quotes"', "back\\slash", "# looks like a comment", "key: value", "- dash",
                  "  padded  ", "true", "false", "", "한글 🚀", "a'b", "http://h:1/p?x=1#f", "&anchor", "*alias",
                  "|block", "[list]", "{map}", "trailing:", "%percent", "@at", "`tick`"]
        for value in tricky:
            out = cfg.update_text("", "openrouter", {"model": value})
            doc = cfg.parse(out)
            self.assertEqual(doc.sections["openrouter"]["errors"], [], value)
            self.assertEqual(doc.sections["openrouter"]["values"]["model"], value, value)

    def test_unwritable_values_are_refused_before_any_text_is_produced(self):
        for value in ("a\nb", "a\x00b", "a\u2028b", "a\u2029b", "a\u0085b", "a\rb", 5, b"bytes"):
            with self.assertRaises(cfg.ConfigError):
                cfg.update_text("", "openrouter", {"model": value})


def make_store(tmp, **files):
    for name, content in files.items():
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        (Path(tmp) / name).write_bytes(data)
    return cfg.Store(Path(tmp) / "openclaude.config.yaml")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def names(self):
        # The cross-process save lock is a sibling dot-file, not a settings artifact.
        lock = "." + cfg.CONFIG_NAME + ".lock"
        return sorted(p.name for p in Path(self.tmp).iterdir() if p.name != lock)

    def test_unchanged_ticks_reuse_the_parsed_file_and_a_save_is_seen_immediately(self):
        # The dashboard snapshot loop re-reads every service every few seconds. The stat
        # cache must be transparent (same values), skip re-reading while unchanged, and
        # invalidate on save so a stored change is never served stale.
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'openrouter:\n  model: "vendor/a"\n'})
        first = store.read_provider("openrouter")
        before = store._cache
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("unchanged settings were re-read")):
            second = store.read_provider("openrouter")
        self.assertEqual(first, second)
        self.assertEqual(before, store._cache, "an unchanged tick must reuse the cached bytes")
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/b"})
        self.assertIsNone(store._cache, "a save must invalidate the cache")
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "vendor/b")
        # A file changed by something else is still detected through size+mtime.
        path = Path(self.tmp) / cfg.CONFIG_NAME
        time.sleep(0.02)
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "vendor/b")

    def test_reset_credentials_sanitizes_primary_backup_and_legacy_without_touching_other_values(self):
        main = 'openrouter:\n  model: "vendor/a"\n  api_key: "SECRET_MAIN" # SECRET_COMMENT\nlocal:\n  model: "keep"\n  api_key: "OTHER_KEY"\nrouting:\n  default_provider: "openrouter"\n'
        backup = main.replace('SECRET_MAIN', 'SECRET_BACKUP')
        store = make_store(self.tmp, **{"openclaude.config.yaml": main,
            "openclaude.config.yaml.bak": backup,
            ".env.openrouter": "ANTHROPIC_AUTH_TOKEN=SECRET_LEGACY\nOPENROUTER_MODEL=vendor/old\nEXTRA=keep\n"})
        store.reset_provider("openrouter", "credential")
        self.assertEqual(store.read_provider("openrouter"), {"OPENROUTER_MODEL": "vendor/a"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], "OTHER_KEY")
        self.assertEqual(store.default_provider(), "openrouter")
        for name in ("openclaude.config.yaml", "openclaude.config.yaml.bak", ".env.openrouter"):
            self.assertNotIn("SECRET_", (Path(self.tmp) / name).read_text(encoding="utf-8"))
        self.assertIn("EXTRA=keep", (Path(self.tmp) / ".env.openrouter").read_text(encoding="utf-8"))
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
        self.assertNotIn("SECRET_", (Path(self.tmp) / "openclaude.config.yaml.bak").read_text(encoding="utf-8"))

    def test_reset_preserves_bom_and_crlf_and_rejects_hardlinks(self):
        raw = b'\xef\xbb\xbfopenrouter:\r\n  api_key: "SECRET"\r\n  model: "vendor/a"\r\n'
        store = make_store(self.tmp, **{"openclaude.config.yaml": raw})
        store.reset_provider("openrouter", "credential")
        result = store.path.read_bytes()
        self.assertTrue(result.startswith(b'\xef\xbb\xbf'))
        self.assertNotIn(b'SECRET', result)
        self.assertNotIn(b'\n', result.replace(b'\r\n', b''))
        alias = Path(self.tmp) / "alias"
        try:
            os.link(store.path, alias)
        except OSError:
            self.skipTest("hard links unavailable")
        with self.assertRaisesRegex(cfg.ConfigError, "reset_unsafe_path"):
            store.reset_provider("openrouter", "service")
        self.assertEqual(store.path.read_bytes(), result)

    def test_reset_service_preserves_other_services_and_blocks_legacy_fallback(self):
        store = make_store(self.tmp, **{".env.local-llm": "LOCAL_LLM_MODEL=local-model\nLOCAL_LLM_API_KEY=LOCAL_SECRET\nEXTRA=keep\n",
            ".env.openrouter": "ANTHROPIC_AUTH_TOKEN=OTHER_KEY\nOPENROUTER_MODEL=vendor/a\n"})
        store.reset_provider("local", "service")
        self.assertEqual(store.read_provider("local"), {})
        self.assertEqual(store.source("local"), "yaml")
        self.assertEqual(store.read_provider("openrouter")["ANTHROPIC_AUTH_TOKEN"], "OTHER_KEY")
        self.assertEqual((Path(self.tmp) / ".env.local-llm").read_text(encoding="utf-8"), "EXTRA=keep\n")
        self.assertNotIn("LOCAL_SECRET", store.path.read_text(encoding="utf-8"))

    def test_credential_reset_preserves_legacy_non_secret_values_when_section_missing(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'openrouter:\n  model: "vendor/a"\n',
            ".env.local-llm": "LOCAL_LLM_URL=http://127.0.0.1:11434/v1/messages\nLOCAL_LLM_MODEL=llama\nLOCAL_LLM_API_KEY=SECRET\n"})
        store.reset_provider("local", "credential")
        values = store.read_provider("local")
        self.assertEqual(values["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(values["LOCAL_LLM_MODEL"], "llama")
        self.assertNotIn("LOCAL_LLM_API_KEY", values)
        self.assertNotIn("SECRET", (Path(self.tmp) / ".env.local-llm").read_text(encoding="utf-8"))

    def test_reset_rejects_invalid_backups_and_reports_partial_failure(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID, "openclaude.config.yaml.bak": "bad yaml"})
        with self.assertRaisesRegex(cfg.ConfigError, "reset_invalid_file"):
            store.reset_provider("local", "service")
        self.assertEqual(store.path.read_text(encoding="utf-8"), VALID)
        (Path(self.tmp) / "openclaude.config.yaml.bak").write_text(VALID, encoding="utf-8")
        with mock.patch.object(cfg, "_replace_with_retry", side_effect=[True, False]):
            with self.assertRaisesRegex(cfg.ConfigError, "reset_incomplete"):
                store.reset_provider("local", "credential")
        self.assertEqual(store.path.read_text(encoding="utf-8"), VALID)

    def test_reads_environment_style_names(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        self.assertEqual(store.read_provider("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/model", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(store.source("local"), "yaml")

    def test_upstream_provider_round_trip_and_clear(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        store.write_provider("openrouter", {"OPENROUTER_UPSTREAM_PROVIDER": "open-inference/fp4"})
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_UPSTREAM_PROVIDER"], "open-inference/fp4")
        self.assertIn('provider: "open-inference/fp4"', store.path.read_text(encoding="utf-8"))
        store.write_provider("openrouter", {"OPENROUTER_UPSTREAM_PROVIDER": ""})
        self.assertNotIn("OPENROUTER_UPSTREAM_PROVIDER", store.read_provider("openrouter"))

    def test_nothing_configured_reads_as_empty(self):
        store = make_store(self.tmp)
        self.assertEqual(store.read_provider("openrouter"), {})
        self.assertEqual(store.source("openrouter"), "none")

    def test_legacy_file_is_read_when_the_service_has_no_section(self):
        store = make_store(self.tmp, **{".env.openrouter": "OPENROUTER_MODEL=vendor/old\nANTHROPIC_AUTH_TOKEN='sk-or-x'\n"})
        self.assertEqual(store.read_provider("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/old", "ANTHROPIC_AUTH_TOKEN": "sk-or-x"})
        self.assertEqual(store.source("openrouter"), "legacy")

    def test_fallback_is_per_service_so_a_partial_file_does_not_hide_legacy_settings(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'local:\n  model: "l"\n',
                                        ".env.openrouter": "OPENROUTER_MODEL=vendor/old\n"})
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_MODEL": "l"})
        self.assertEqual(store.read_provider("openrouter"), {"OPENROUTER_MODEL": "vendor/old"})

    def test_a_present_section_is_authoritative_even_when_empty(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": "openrouter:\n",
                                        ".env.openrouter": "OPENROUTER_MODEL=vendor/old\n"})
        self.assertEqual(store.read_provider("openrouter"), {})

    def test_empty_values_read_as_unset(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'local:\n  url: ""\n  model: "m"\n  models_url: ""\n'})
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_MODEL": "m"})

    def test_local_context_window_round_trips(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'local:\n  model: "m"\n  context_window: "128000"\n'})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_CONTEXT_WINDOW"], "128000")

    def test_the_shipped_example_is_valid_and_configures_nothing(self):
        example = Path(__file__).resolve().parents[1] / "openclaude.config.example.yaml"
        doc = cfg.parse(example.read_text(encoding="utf-8"))
        self.assertEqual(doc.errors, [])
        for name in cfg.SECTIONS:
            self.assertEqual(doc.sections[name]["errors"], [], name)
            # every documented key is present, so users see all of them
            expected = set(cfg.SECTIONS[name]["keys"])
            self.assertEqual(set(doc.sections[name]["values"]), expected, name)
        # seeding a first save from it must not make an unconfigured service look configured
        shutil_target = Path(self.tmp) / "openclaude.config.example.yaml"
        shutil_target.write_bytes(example.read_bytes())
        store = cfg.Store(Path(self.tmp) / "openclaude.config.yaml")
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/m"})
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_ALLOW_REMOTE": "false"})
        self.assertEqual(store.read_provider("openrouter"), {"OPENROUTER_MODEL": "vendor/m"})

    def test_the_cli_section_has_no_legacy_file_and_round_trips(self):
        store = make_store(self.tmp, **{".env.openrouter": "OPENROUTER_MODEL=vendor/old\n"})
        self.assertEqual(store.source("cli"), "none")
        self.assertEqual(store.read_provider("cli"), {})
        store.write_provider("cli", {"CLI_KIND": "codex", "CLI_TIMEOUT_S": "45"})
        self.assertEqual(store.read_provider("cli"), {"CLI_KIND": "codex", "CLI_TIMEOUT_S": "45"})
        self.assertEqual(store.source("cli"), "yaml")
        # migrating the other services' legacy files still happened, and the new section did not break it
        self.assertEqual(store.read_provider("openrouter"), {"OPENROUTER_MODEL": "vendor/old"})
        with self.assertRaises(cfg.ConfigError):
            store.write_provider("cli", {"NOT_A_KEY": "x"})
        broken = make_store(tempfile.mkdtemp(dir=self.tmp), **{"openclaude.config.yaml": 'cli:\n  kinds: "x"\n'})
        with self.assertRaises(cfg.ConfigError):
            broken.read_provider("cli")

    def test_error_scope_section_versus_document(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'openrouter:\n  modle: "x"\nlocal:\n  model: "m"\n'})
        with self.assertRaises(cfg.ConfigError) as caught:
            store.read_provider("openrouter")
        self.assertEqual((caught.exception.code, caught.exception.line), ("unknown_key", 2))
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_MODEL": "m"})
        broken = make_store(self.tmp, **{"openclaude.config.yaml": 'garbage\nlocal:\n  model: "m"\n'})
        with self.assertRaises(cfg.ConfigError):
            broken.read_provider("local")

    def test_a_save_in_one_service_can_repair_a_file_broken_elsewhere(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'openrouter:\n  modle: "x"\nlocal:\n  model: "m"\n'})
        store.write_provider("local", {"LOCAL_LLM_MODEL": "n"})
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_MODEL": "n"})

    def test_a_save_cannot_repair_the_section_read_provider_would_refuse(self):
        # The save gate checks the provider's own section, not just document-level errors:
        # persisting over a broken section would make the save look accepted while the
        # next read rejects the file.
        store = make_store(self.tmp, **{"openclaude.config.yaml": 'openrouter:\n  modle: "x"\nlocal:\n  model: "m"\n'})
        with self.assertRaises(cfg.ConfigError) as caught:
            store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
        self.assertEqual(caught.exception.code, "unknown_key")
        self.assertEqual(store.read_provider("local"), {"LOCAL_LLM_MODEL": "m"})

    def test_undecodable_settings_file_is_never_rewritten(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": b'openrouter:\n  model: "\xff"\n'})
        before = (Path(self.tmp) / "openclaude.config.yaml").read_bytes()
        for action in (lambda: store.read_provider("openrouter"),
                       lambda: store.write_provider("openrouter", {"OPENROUTER_MODEL": "m"})):
            with self.assertRaises(cfg.ConfigError) as caught:
                action()
            self.assertEqual(caught.exception.code, "config_not_utf8")
        self.assertEqual((Path(self.tmp) / "openclaude.config.yaml").read_bytes(), before)
        self.assertEqual(self.names(), ["openclaude.config.yaml"])

    def test_first_save_starts_from_the_example_and_keeps_its_comments(self):
        example = '# Example\nopenrouter:\n  model: ""   # vendor/model\n  api_key: ""\nlocal:\n  url: ""\n'
        store = make_store(self.tmp, **{"openclaude.config.example.yaml": example})
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/m", "ANTHROPIC_AUTH_TOKEN": "sk-or-x"})
        text = (Path(self.tmp) / "openclaude.config.yaml").read_text(encoding="utf-8")
        self.assertIn("# Example", text)
        self.assertIn("local:", text)
        self.assertEqual(store.read_provider("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/m", "ANTHROPIC_AUTH_TOKEN": "sk-or-x"})
        self.assertNotIn("openclaude.config.yaml.bak", self.names())  # nothing to back up yet

    def test_first_save_migrates_every_legacy_service_and_leaves_legacy_files_alone(self):
        legacy_or = "ANTHROPIC_AUTH_TOKEN=sk-or-keepme\nOPENROUTER_MODEL=vendor/old\n"
        legacy_local = "LOCAL_LLM_URL=http://127.0.0.1:11434/v1/messages\nLOCAL_LLM_MODEL=llama\n"
        store = make_store(self.tmp, **{".env.openrouter": legacy_or, ".env.local-llm": legacy_local})
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
        self.assertEqual(store.read_provider("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/new", "ANTHROPIC_AUTH_TOKEN": "sk-or-keepme"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "llama")
        self.assertEqual((Path(self.tmp) / ".env.openrouter").read_text(), legacy_or)
        self.assertEqual((Path(self.tmp) / ".env.local-llm").read_text(), legacy_local)

    def test_migration_stops_without_creating_a_file_when_a_legacy_file_is_unreadable(self):
        for bad in (b"LOCAL_LLM_API_KEY=\xff\n", b"not a pair\n"):
            tmp = self.enterContext(tempfile.TemporaryDirectory())
            store = make_store(tmp, **{".env.openrouter": "OPENROUTER_MODEL=vendor/old\n", ".env.local-llm": bad})
            with self.assertRaises(cfg.ConfigError):
                store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
            # The save lock is a dot-file; no settings file may appear when migration refuses.
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir() if not p.name.endswith(".lock")),
                             [".env.local-llm", ".env.openrouter"])

    def test_legacy_parsing_keeps_the_launchers_strict_meaning(self):
        store = make_store(self.tmp, **{".env.local-llm": "LOCAL_LLM_API_KEY=abc'\n"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], "abc'")
        store.write_provider("local", {"LOCAL_LLM_MODEL": "m"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], "abc'")

    def test_second_save_keeps_a_backup_of_the_previous_text(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/other"})
        backup = (Path(self.tmp) / "openclaude.config.yaml.bak").read_text(encoding="utf-8")
        self.assertEqual(backup, VALID)
        self.assertNotIn("vendor/other", backup)

    def test_unknown_names_are_refused(self):
        store = make_store(self.tmp)
        with self.assertRaises(cfg.ConfigError):
            store.write_provider("openrouter", {"NOT_A_KEY": "x"})
        self.assertEqual(self.names(), [])

    def test_a_failed_replace_keeps_the_original_and_removes_the_staging_file(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        before = (Path(self.tmp) / "openclaude.config.yaml").read_bytes()
        locked = PermissionError(13, "in use")
        locked.winerror = 32
        with mock.patch.object(cfg.os, "replace", side_effect=locked) as replace, \
                mock.patch.object(cfg.time, "sleep"):
            with self.assertRaises(OSError):
                store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/other"})
        self.assertEqual(replace.call_count, 4)  # retried, then gave up
        self.assertEqual((Path(self.tmp) / "openclaude.config.yaml").read_bytes(), before)
        self.assertFalse([n for n in self.names() if n.endswith(".tmp")])

    def test_a_transient_sharing_violation_is_retried(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        real = os.replace
        calls = []

        def flaky(source, target):
            calls.append(1)
            if len(calls) < 3:
                error = PermissionError(13, "in use")
                error.winerror = 32
                raise error
            return real(source, target)

        with mock.patch.object(cfg.os, "replace", side_effect=flaky), mock.patch.object(cfg.time, "sleep"):
            store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/other"})
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "vendor/other")

    def test_concurrent_saves_to_different_services_do_not_lose_each_other(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        errors = []

        def hammer(provider, name):
            try:
                for index in range(40):
                    store.write_provider(provider, {name: f"value-{index}"})
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)

        threads = [threading.Thread(target=hammer, args=("openrouter", "OPENROUTER_MODEL")),
                   threading.Thread(target=hammer, args=("local", "LOCAL_LLM_MODEL"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "value-39")
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "value-39")
        self.assertFalse([n for n in self.names() if n.endswith(".tmp")])
        # the untouched keys survived every write
        self.assertEqual(store.read_provider("openrouter")["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-abcdefghijkl")

    def test_save_fails_without_cross_process_lock(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        before = store.path.read_bytes()
        with mock.patch("builtins.open", side_effect=PermissionError("lock unavailable")):
            with self.assertRaises(cfg.ConfigError) as caught:
                store.write_provider("local", {"LOCAL_LLM_MODEL": "new"})
        self.assertEqual(caught.exception.code, "config_busy")
        self.assertEqual(store.path.read_bytes(), before)

    def test_saves_from_two_processes_are_serialised(self):
        # Two dashboards on different ports can save at once; the in-process lock cannot
        # order them, so a lock file must (otherwise one update is lost or a replace fails).
        make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        config = Path(self.tmp) / "openclaude.config.yaml"
        root = Path(__file__).resolve().parents[1]
        template = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(root)!r})\n"
            "import routeConfig\n"
            f"store = routeConfig.Store(Path({str(config)!r}))\n"
            "for index in range(25):\n"
            "    store.write_provider(" + repr("{PROVIDER}") + ", {" + repr("{NAME}") +
            ": 'value-%d' % index})\n")
        workers = []
        for provider, name in (("openrouter", "OPENROUTER_MODEL"), ("local", "LOCAL_LLM_MODEL")):
            path = Path(self.tmp) / f"worker-{provider}.py"
            path.write_text(template.replace("{PROVIDER}", provider).replace("{NAME}", name),
                            encoding="utf-8")
            workers.append(subprocess.Popen([sys.executable, str(path)], cwd=str(root),
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            encoding="utf-8", errors="replace"))
        results = [worker.communicate(timeout=120) for worker in workers]
        for worker, (_out, error) in zip(workers, results):
            self.assertEqual(worker.returncode, 0, error[-600:])
        store = cfg.Store(config)
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "value-24")
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "value-24")
        self.assertEqual(store.read_provider("openrouter")["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-abcdefghijkl")
        self.assertFalse([n for n in self.names() if n.endswith(".tmp")])
        self.assertTrue((Path(self.tmp) / (".openclaude.config.yaml.lock")).is_file())

    def test_a_new_section_migrates_that_services_legacy_values(self):
        # An existing file for another service must not shadow (hide) a credential that is
        # still being read from the deprecated .env file.
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        config = Path(tmp) / "openclaude.config.yaml"
        config.write_text('local:\n  model: "keep"\n', encoding="utf-8")
        (Path(tmp) / ".env.openrouter").write_text(
            "ANTHROPIC_AUTH_TOKEN=sk-or-legacy\nOPENROUTER_MODEL=vendor/old\n", encoding="utf-8")
        store = cfg.Store(config)
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new", "ANTHROPIC_AUTH_TOKEN": None})
        values = store.read_provider("openrouter")
        self.assertEqual(values["OPENROUTER_MODEL"], "vendor/new")
        self.assertEqual(values["ANTHROPIC_AUTH_TOKEN"], "sk-or-legacy")
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "keep")
        self.assertEqual(store.source("openrouter"), "yaml")

    @unittest.skipUnless(os.name != "nt" and hasattr(os, "O_NOFOLLOW"), "POSIX no-follow support required")
    def test_backup_does_not_follow_a_symlink(self):
        store = make_store(self.tmp, **{"openclaude.config.yaml": VALID})
        victim = Path(self.tmp) / "unrelated.txt"
        victim.write_text("preserve", encoding="utf-8")
        backup = store.path.with_name(store.path.name + ".bak")
        backup.symlink_to(victim)
        with self.assertRaises(OSError):
            store.write_provider("local", {"LOCAL_LLM_MODEL": "new"})
        self.assertEqual(victim.read_text(encoding="utf-8"), "preserve")
        self.assertEqual(store.path.read_text(encoding="utf-8"), VALID)

    def test_a_save_preserves_crlf_bom_comments_and_exact_backup_bytes(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        config = Path(tmp) / "openclaude.config.yaml"
        raw = (b"\xef\xbb\xbfopenrouter:\r\n  model: \"vendor/old\"  # keep me\r\n"
               b"  api_key: \"sk-or-old\"\r\nfuture:\r\n  x: \"y\"\r\n")
        config.write_bytes(raw)
        store = cfg.Store(config)
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
        written = config.read_bytes()
        self.assertTrue(written.startswith(b"\xef\xbb\xbf"), "the BOM survives")
        self.assertIn(b"\r\n", written, "CRLF survives")
        self.assertIn(b"# keep me", written, "an inline comment on a managed key survives")
        self.assertIn(b"future:", written)
        self.assertEqual((Path(tmp) / "openclaude.config.yaml.bak").read_bytes(), raw,
                         "the backup is the exact previous bytes")
        self.assertEqual(store.read_provider("openrouter")["OPENROUTER_MODEL"], "vendor/new")

    def test_yaml_leading_indicator_characters_are_rejected(self):
        for value in ("]x", "}x", ",x"):
            with self.subTest(value=value):
                doc = cfg.parse(f'openrouter:\n  model: {value}\n')
                self.assertIsNotNone(doc.first_error("openrouter"), value)


try:
    import yaml  # optional: only used to prove the subset is also valid YAML, never imported by the app
except ImportError:  # pragma: no cover
    yaml = None


class SettingsSaveRegressionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_dpapi_failure_preserves_primary_backup_and_legacy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = make_store(root)
        legacy = store._legacy("local")
        legacy.write_text("LOCAL_LLM_API_KEY=fixture-secret\n", encoding="utf-8")
        backup = store.path.with_suffix(".yaml.bak")
        backup.write_bytes(b"# previous backup\n")
        def snapshot():
            return [p.read_bytes() if p.exists() else None for p in (store.path, backup, legacy)]
        with mock.patch.object(cfg, "_dpapi", side_effect=OSError("synthetic")):
            for existing in (False, True):
                with self.subTest(existing=existing):
                    if existing:
                        store.path.write_bytes(b"routing:\n  default_provider: auto\n")
                    before = snapshot()
                    with self.assertRaises(cfg.ConfigError) as caught:
                        if existing:
                            store.write_provider("local", {"LOCAL_LLM_MODEL": "fixture"})
                        else:
                            store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "auto"})
                    self.assertEqual(caught.exception.code, "secret_encrypt_failed")
                    self.assertEqual(snapshot(), before)
        store.write_provider("local", {"LOCAL_LLM_MODEL": "fixture"})
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], "fixture-secret")

    def test_prefix_in_plaintext_credentials_roundtrips_on_migration_and_edit(self):
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as root:
                store = make_store(root)
                if existing:
                    store.path.write_bytes(b"routing:\n  default_provider: auto\n")
                key = "enc1:plain-credential"
                store._legacy("local").write_text(f"LOCAL_LLM_API_KEY={key}\n", encoding="utf-8")
                store.write_provider("local", {"LOCAL_LLM_MODEL": "fixture"})
                self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], key)
                store.write_provider("local", {"LOCAL_LLM_API_KEY": key + "-edited"})
                self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], key + "-edited")

    def test_long_lived_reader_rechecks_in_place_restore_by_next_poll(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = make_store(root, **{cfg.CONFIG_NAME: 'local:\n  model: model-a\n'})
        with mock.patch.object(cfg.time, "monotonic", return_value=10) as clock:
            stamp = store.path.stat()
            self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "model-a")
            store.path.write_bytes(store.path.read_bytes().replace(b"model-a", b"model-b"))
            os.utime(store.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            clock.return_value += 1
            self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "model-b")

    def test_already_migrated_literal_requires_matching_legacy_evidence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = "enc1:synthetic-literal"
        store = make_store(root, **{cfg.CONFIG_NAME: f'local:\n  api_key: "{key}"\n'})
        store._legacy("local").write_text("LOCAL_LLM_API_KEY=other\n", encoding="utf-8")
        with self.assertRaisesRegex(cfg.ConfigError, "secret_decrypt_failed"):
            store.read_provider("local")
        store._legacy("local").write_text(f"LOCAL_LLM_API_KEY={key}\n", encoding="utf-8")
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], key)
        store.write_provider("local", {"LOCAL_LLM_MODEL": "fixture", "LOCAL_LLM_API_KEY": None})
        store._legacy("local").unlink()
        self.assertEqual(store.read_provider("local")["LOCAL_LLM_API_KEY"], key)
        backup = store.path.with_suffix(".yaml.bak")
        if os.name == "nt":
            self.assertNotIn(key.encode(), backup.read_bytes())
        self.assertEqual(cfg.Store(backup).read_provider("local")["LOCAL_LLM_API_KEY"], key)

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_first_save_encrypts_migrated_keys_in_settings_and_next_backup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = make_store(root)
        for provider in ("local", "openrouter"):
            key = cfg.SECTIONS[provider]["keys"]["api_key"]
            store._legacy(provider).write_text(f"{key}=fixture-{provider}-credential\n", encoding="utf-8")
        store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "local"})
        store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "auto"})
        for path in (store.path, store.path.with_suffix(".yaml.bak")):
            raw = path.read_text(encoding="utf-8")
            for provider in ("local", "openrouter"):
                with self.subTest(file=path.name, provider=provider):
                    self.assertNotIn(f"fixture-{provider}-credential", raw)
                    value = cfg.parse(raw).sections[provider]["values"]["api_key"]
                    self.assertTrue(value.startswith(cfg._SECRET_PREFIX))
                    self.assertEqual(cfg._decrypt_secret(value), f"fixture-{provider}-credential")

    def test_save_preserves_same_size_and_mtime_restore_including_backup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for replace in (True, False):
            with self.subTest(atomic_replace=replace):
                store = make_store(root, **{cfg.CONFIG_NAME: 'local:\n  model: model-a\n'})
                self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "model-a")
                stamp = store.path.stat()
                restored = store.path.read_bytes().replace(b"model-a", b"model-b")
                target = root / "restored.yaml" if replace else store.path
                target.write_bytes(restored)
                os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                if replace:
                    os.replace(target, store.path)
                store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "local"})
                self.assertEqual(store.read_provider("local")["LOCAL_LLM_MODEL"], "model-b")
                self.assertEqual(store.path.with_suffix(".yaml.bak").read_bytes(), restored)


@unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
class SecretEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def test_api_key_is_encrypted_in_file_and_roundtrips(self):
        store = make_store(self.tmp)
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "v/m", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-secret-key-0000"})
        raw = (Path(self.tmp) / "openclaude.config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sk-or-v1-secret-key-0000", raw)
        self.assertIn(cfg._SECRET_PREFIX, raw)
        self.assertEqual(store.read_provider("openrouter")["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-secret-key-0000")

    def test_plaintext_secret_still_reads_and_next_save_encrypts(self):
        main = 'openrouter:\n  model: "v/m"\n  api_key: "sk-or-v1-legacy-plain-000"\n'
        store = make_store(self.tmp, **{"openclaude.config.yaml": main})
        self.assertEqual(store.read_provider("openrouter")["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-legacy-plain-000")
        # Saving unrelated fields keeps the stored value, and a key save re-encrypts it.
        store.write_provider("openrouter", {"OPENROUTER_MODEL": "v/m2"})
        store.write_provider("openrouter", {"ANTHROPIC_AUTH_TOKEN": "sk-or-v1-legacy-plain-000"})
        raw = (Path(self.tmp) / "openclaude.config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sk-or-v1-legacy-plain-000", raw)
        self.assertIn(cfg._SECRET_PREFIX, raw)

    def test_corrupt_or_foreign_ciphertext_raises_clear_error(self):
        main = 'openrouter:\n  model: "v/m"\n  api_key: "enc1:AA"\n'
        store = make_store(self.tmp, **{"openclaude.config.yaml": main})
        with self.assertRaises(cfg.ConfigError) as ctx:
            store.read_provider("openrouter")
        self.assertEqual(ctx.exception.code, "secret_decrypt_failed")


@unittest.skipUnless(yaml, "PyYAML is not installed")
class StandardYamlAgreementTests(unittest.TestCase):
    """The subset must mean the same thing to a real YAML parser, so hand edits and tools agree."""

    @staticmethod
    def normal(value):
        return str(value).lower() if isinstance(value, bool) else ("" if value is None else str(value))

    def test_valid_documents_load_identically(self):
        for text in (VALID,):
            ours = {name: s["values"] for name, s in cfg.parse(text).sections.items()}
            theirs = {name: {k: self.normal(v) for k, v in (body or {}).items()}
                      for name, body in yaml.safe_load(text).items()}
            self.assertEqual(ours, theirs)

    def test_writer_output_loads_identically(self):
        values = ["plain", 'with "quotes"', "back\\slash", "# not a comment", "key: value", "- dash", "true",
                  "", "한글 🚀", "a'b", "http://h:1/p", "&anchor", "*alias", "|block", "[list]", "{map}", "%x", "@x"]
        for value in values:
            text = cfg.update_text("", "openrouter", {"model": value, "api_key": "sk-or-1"})
            self.assertEqual(self.normal(yaml.safe_load(text)["openrouter"]["model"]), value, value)


if __name__ == "__main__":
    unittest.main()
