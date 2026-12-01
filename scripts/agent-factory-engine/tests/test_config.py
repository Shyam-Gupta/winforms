import tempfile
import unittest
from pathlib import Path

from af_engine import config as cfg

REPO = Path(__file__).resolve().parents[3]

MINIMAL = {"schema": 1, "forge": {"url": "https://github.com/Shyam-Gupta/winforms"}}


def parse(**overrides):
    data = {**MINIMAL, **overrides}
    return cfg.parse(data)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        c = parse()
        self.assertEqual(c.autonomy.level, "observe")
        self.assertEqual(c.autonomy.merge_strategy, "propose-only")
        self.assertEqual(c.autonomy.ready_label, "factory-ready")
        self.assertEqual((c.limits.max_jobs, c.limits.repair_rounds, c.limits.step_minutes), (1, 2, 120))
        self.assertEqual(c.forge.allow, cfg.DEFAULT_ALLOW)
        self.assertEqual(c.guardrails.human_review_paths, cfg.BUILTIN_HUMAN_REVIEW_PATHS)
        self.assertEqual(c.roles["author"].denied_tools, cfg.BUILTIN_DENIED_TOOLS)
        self.assertFalse(c.paused or c.halt)
        self.assertFalse(c.autonomy.may_merge)
        self.assertIsNone(c.forge.write_refusal())
        self.assertEqual(c.forge.base, "main")
        self.assertIsNone(c.forge.identity)

    def test_forge_base_and_identity(self):
        c = parse(forge={**MINIMAL["forge"], "base": "release/10.0", "identity": "Shyam-Gupta"})
        self.assertEqual((c.forge.base, c.forge.identity), ("release/10.0", "Shyam-Gupta"))
        for bad in ({"base": ""}, {"identity": 3}):
            with self.subTest(bad=bad), self.assertRaises(cfg.ConfigError):
                parse(forge={**MINIMAL["forge"], **bad})

    def test_unknown_keys_are_errors(self):
        cases = [
            {"surprise": 1},
            {"forge": {**MINIMAL["forge"], "token": "x"}},
            {"autonomy": {"levle": "observe"}},
            {"roles": {"author": {"modle": "m"}}},
            {"roles": {"janitor": {}}},
            {"guardrails": {"remove_paths": [".github/**"]}},
        ]
        for extra in cases:
            with self.subTest(extra=extra), self.assertRaisesRegex(cfg.ConfigError, "unknown key"):
                parse(**extra)

    def test_types_and_values_checked(self):
        cases = [
            {"schema": 2},
            {"paused": "yes"},
            {"autonomy": {"level": "yolo"}},
            {"autonomy": {"merge_strategy": "squash"}},
            {"limits": {"max_jobs": 0}},
            {"limits": {"repair_rounds": True}},
            {"roles": {"author": {"credits": "lots"}}},
            {"roles": {"author": {"denied_tools": "shell(rm)"}}},
            {"guardrails": {"human_review_paths": [1]}},
            {"forge": {"url": ""}},
            {"forge": "x"},
        ]
        for extra in cases:
            with self.subTest(extra=extra), self.assertRaises(cfg.ConfigError):
                parse(**extra)
        with self.assertRaisesRegex(cfg.ConfigError, "forge is required"):
            cfg.parse({"schema": 1})

    def test_checks_tables_and_loop_keys(self):
        c = parse(checks=[{"id": "build", "run": ["cmd", "/c", "build.cmd"], "timeout": 60}, {"id": "t", "run": ["x"]}],
                  forge={**MINIMAL["forge"], "remote": "myfork"}, limits={"retry_minutes": 3, "max_attempts": 2},
                  autonomy={"hold_label": "wait"})
        self.assertEqual(c.checks, (cfg.CheckDef("build", ("cmd", "/c", "build.cmd"), 60),
                                    cfg.CheckDef("t", ("x",), cfg.CHECK_DEFAULT_TIMEOUT)))
        self.assertEqual((c.forge.remote, c.limits.retry_minutes, c.limits.max_attempts, c.autonomy.hold_label),
                         ("myfork", 3, 2, "wait"))
        self.assertEqual(parse().checks, ())
        bad = [
            {"checks": {"id": "x", "run": ["a"]}},
            {"checks": [{"id": "x", "run": ["a"], "shell": True}]},
            {"checks": [{"id": "x"}]},
            {"checks": [{"id": "x", "run": []}]},
            {"checks": [{"id": "x", "run": "build.cmd"}]},
            {"checks": [{"id": "x y", "run": ["a"]}]},
            {"checks": [{"id": "x", "run": ["a"], "timeout": 0}]},
            {"checks": [{"id": "x", "run": ["a"]}, {"id": "x", "run": ["b"]}]},
            {"forge": {**MINIMAL["forge"], "remote": "-x"}},
            {"limits": {"max_attempts": 0}},
        ]
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(cfg.ConfigError):
                parse(**extra)

    def test_builtin_lists_only_extend(self):
        c = parse(
            guardrails={"human_review_paths": ["src/Foo/**", ".github/**"]},
            roles={"reviewer": {"denied_tools": ["shell(rm)"]}},
        )
        paths = c.guardrails.human_review_paths
        self.assertEqual(paths[: len(cfg.BUILTIN_HUMAN_REVIEW_PATHS)], cfg.BUILTIN_HUMAN_REVIEW_PATHS)
        self.assertEqual(paths[-1], "src/Foo/**")
        self.assertEqual(paths.count(".github/**"), 1)
        self.assertIn("shell(rm)", c.roles["reviewer"].denied_tools)
        self.assertTrue(set(cfg.BUILTIN_DENIED_TOOLS) <= set(c.roles["reviewer"].denied_tools))
        # An empty list does not remove the built-ins.
        self.assertEqual(parse(guardrails={"human_review_paths": []}).guardrails.human_review_paths,
                         cfg.BUILTIN_HUMAN_REVIEW_PATHS)

    def test_upstream_always_refused(self):
        for url in ("https://github.com/dotnet/winforms", "https://GitHub.com/dotnet/WinForms.git/"):
            c = parse(forge={"url": url, "allow": [url, "https://github.com/dotnet/winforms"]})
            with self.subTest(url=url):
                self.assertIn("upstream", c.forge.write_refusal())
                with self.assertRaises(cfg.ConfigError):
                    c.forge.assert_write_allowed()

    def test_url_outside_allowlist_refused(self):
        c = parse(forge={"url": "https://github.com/someone/winforms"})
        self.assertIn("not in [forge] allow", c.forge.write_refusal())
        self.assertIsNone(parse(forge={"url": "https://github.com/Shyam-Gupta/winforms.git"}).forge.write_refusal())

    def test_same_model_for_both_roles_rejected(self):
        with self.assertRaisesRegex(cfg.ConfigError, "F2"):
            parse(roles={"author": {"model": "m"}, "reviewer": {"model": "m"}})

    def test_repo_engine_toml_is_valid(self):
        c = cfg.load(REPO)
        self.assertEqual(c.autonomy.level, "propose")
        self.assertFalse(c.autonomy.may_merge)
        self.assertIsNone(c.forge.write_refusal())
        self.assertIsNotNone(c.tests)
        for t in c.tests.targets:
            self.assertTrue((REPO / t.project).is_file(), t.project)
            self.assertNotIn("integration", t.project.lower())

    def test_tests_schema(self):
        self.assertIsNone(parse().tests)
        target = {"id": "wf", "paths": ["src/a/**"], "project": "src/t/A.Tests.csproj"}
        c = parse(tests={"require_for": ["src/**/*.cs"], "exempt": ["src/x/**"]},
                  test_targets=[target, {**target, "id": "vb", "project": "src/v/B.vbproj", "timeout": 60}])
        self.assertEqual(c.tests.require_for, ("src/**/*.cs",))
        self.assertEqual(c.tests.exempt, ("src/x/**",))
        self.assertEqual([(t.id, t.project, t.timeout) for t in c.tests.targets],
                         [("wf", "src/t/A.Tests.csproj", 3600), ("vb", "src/v/B.vbproj", 60)])
        self.assertEqual(parse(test_targets=[target]).tests.require_for, ())
        t = parse(test_targets=[target]).tests
        self.assertEqual((t.retry_failures, t.baseline, t.max_retry), (True, True, cfg.TESTS_DEFAULT_MAX_RETRY))
        t = parse(tests={"retry_failures": False, "baseline": False, "max_retry": 0}, test_targets=[target]).tests
        self.assertEqual((t.retry_failures, t.baseline, t.max_retry), (False, False, 0))
        self.assertEqual(cfg.stricter_tests_policy(None, t), (False, False, 0))
        loose = parse(tests={"max_retry": 90}, test_targets=[target]).tests
        self.assertEqual(cfg.stricter_tests_policy(loose, None), (True, True, cfg.TESTS_DEFAULT_MAX_RETRY))

    def test_tests_schema_errors(self):
        target = {"id": "wf", "paths": ["src/a/**"], "project": "src/t/A.Tests.csproj"}
        bad_targets = [
            {**target, "extra": 1}, {**target, "paths": []}, {**target, "paths": ["/abs/**"]},
            {**target, "paths": ["src/../x"]}, {**target, "timeout": 0}, {**target, "id": "a b"},
            {k: v for k, v in target.items() if k != "project"},
        ]
        for project in ("../x/A.csproj", "src/../A.csproj", "C:/A.csproj", "/src/A.csproj", "src\\A.csproj",
                        "src/A.sln", "src//A.csproj", "src/./A.csproj", "-x/A.csproj", "", 3):
            bad_targets.append({**target, "project": project})
        for t in bad_targets:
            with self.assertRaises(cfg.ConfigError, msg=repr(t)):
                parse(test_targets=[t])
        for raw in ({"require_for": ["src/**"], "max": 1}, {"require_for": "src/**"}, {"exempt": ["../x"]},
                    {"retry_failures": "yes"}, {"baseline": 1}, {"max_retry": -1}, {"max_retry": True}):
            with self.assertRaises(cfg.ConfigError, msg=repr(raw)):
                parse(tests=raw, test_targets=[target])
        with self.assertRaisesRegex(cfg.ConfigError, "duplicate"):
            parse(test_targets=[target, {**target, "project": "src/t/B.csproj"}])
        with self.assertRaisesRegex(cfg.ConfigError, "already mapped"):
            parse(test_targets=[target, {**target, "id": "other", "project": "SRC/t/a.tests.csproj"}])
        with self.assertRaisesRegex(cfg.ConfigError, "reserved"):
            parse(checks=[{"id": "tests", "run": ["x"]}], test_targets=[target])
        parse(checks=[{"id": "tests", "run": ["x"]}])

    def test_load_errors(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(cfg.ConfigError, "not found"):
                cfg.load(Path(d))
            (Path(d) / ".agent-factory").mkdir()
            (Path(d) / cfg.CONFIG_PATH).write_text("schema = = 1", encoding="utf-8")
            with self.assertRaisesRegex(cfg.ConfigError, "invalid TOML"):
                cfg.load(Path(d))


if __name__ == "__main__":
    unittest.main()
