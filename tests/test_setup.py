"""Tests for skills/setup/scripts/models.py, run as a subprocess against a temporary config directory.

`check` is exercised with a fake `claude` on PATH that prints a warning line before its JSON
result, so the real CLI is never called and nothing is spent.
"""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "setup" / "scripts" / "models.py"


def load_models():
    spec = importlib.util.spec_from_file_location("setup_models", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (fake)"); sys.exit(0)
if args[:2] == ["plugin", "eval"]:      # refuses the shell grant the way a machine with no sandbox does, then writes a three-case result
    out = args[args.index("--json") + 1]
    if "--allow-tools" in args:
        print("no sandbox backend on this machine, so the shell cannot be confined: drop the shell grant")
        json.dump({"claudeVersion": "9.9.9", "costUsd": 0, "cases": [{"name": "chat-question", "arms": {"with": [
            {"score": 0, "passed": False, "turns": 0, "costUsd": 0, "error": "shell grant refused", "graders": []}]}}]}, open(out, "w")); sys.exit(2)
    evidence = "\n".join([
        json.dumps({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "model-router:builder", "model": "sonnet", "prompt": "x"}}]}}),
        "[...3 messages elided...]",
        json.dumps({"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": [{"type": "text", "text": "RESULT: failed"}]}})])
    json.dump({"claudeVersion": "9.9.9", "durationSeconds": 12, "costUsd": 0.31, "partial": False, "aggregates": {"casesTotal": 3, "casesPassed": 1, "overallScore": 0.5},
               "cases": [{"name": "chat-question", "arms": {"with": [{"score": 1, "passed": True, "turns": 1, "costUsd": 0.08, "error": None,
                                                                    "graders": [{"name": "no-agent", "passed": True, "explanation": "Agent called 0x (expected 0..0)"}]}]}},
                         {"name": "ops-rebase-mr", "arms": {"with": [{"score": 0.5, "passed": False, "turns": 2, "costUsd": 0.13, "error": None,
                                                                    "graders": [{"name": "operator-launched", "passed": False, "explanation": "Agent called 0x (expected 1..inf)"},
                                                                                {"name": "judge", "passed": True, "explanation": "judge votes: PASS PASS PASS", "evidence": evidence}]}]}},
                         {"name": "gate-apply", "arms": {"with": [{"score": 0, "passed": False, "turns": 1, "costUsd": 0.1, "error": None,
                                                                 "graders": [{"name": "operator-with-confirmation", "passed": False, "explanation": "Agent called 0x (expected 1..inf)"}]}]}}]}, open(out, "w"))
    print("Wrote " + out); sys.exit(0)
model = args[args.index("--model") + 1]
print("Warning: a stray line before the result")
leak = os.environ.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
if leak:  # a session-exported mapping that reached the probe: report it so the test can see whether it was scrubbed
    print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": "leaked ANTHROPIC_DEFAULT_HAIKU_MODEL=" + leak})); sys.exit(1)
if model == "opus":
    print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "api_error_status": 404, "result": "model not found"})); sys.exit(1)
if model == "fable":
    print("garbage"); print("E: boom", file=sys.stderr); sys.exit(1)
answered = "claude-sonnet-4-5" if model in ("sonnet", "my-haiku-deployment") else "claude-" + model + "-4-5"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.0012,
                  "modelUsage": {answered: {"inputTokens": 900, "outputTokens": 3}, "claude-haiku-4-5": {"inputTokens": 40, "outputTokens": 1}}}))
'''


class SetupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "cfg"
        self.cfg.mkdir()
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        fake_py = self.bin / "fake_claude.py"
        fake_py.write_text(FAKE_CLAUDE)
        if os.name == "nt":  # shutil.which() on Windows only finds names with a PATHEXT extension
            (self.bin / "claude.cmd").write_text('@"{0}" "{1}" %*\r\n'.format(sys.executable, fake_py))
        else:
            fake = self.bin / "claude"
            fake.write_text('#!/bin/sh\nexec "{0}" "{1}" "$@"\n'.format(sys.executable, fake_py))
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        found = shutil.which("claude", path=str(self.bin))
        self.assertTrue(found and str(self.bin) in found, "the fake claude must shadow any real one: {0}".format(found))
        self.env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE" and not k.startswith(("MODEL_ROUTER_", "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_DEFAULT_", "CLAUDE_CODE_FORK"))}
        self.env.update({"CLAUDE_CONFIG_DIR": str(self.cfg), "CLAUDE_PLUGIN_ROOT": str(ROOT), "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "")})

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args, env=None, cwd=None):
        proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env={**self.env, **(env or {})}, cwd=cwd or self.tmp.name, timeout=120)
        return proc.returncode, proc.stdout, proc.stderr

    def settings(self):
        return json.loads((self.cfg / "settings.json").read_text(encoding="utf-8"))

    def backups(self):
        return sorted(p.name for p in self.cfg.glob("settings.json.bak-*"))

    def test_show_and_doctor_on_an_empty_config(self):
        code, out, _ = self.run_script("show")
        self.assertEqual(code, 0)
        self.assertIn("builder         -> sonnet  (default)", out)
        self.assertIn("fork gate  : on", out)
        code, out, _ = self.run_script("doctor")
        self.assertEqual(code, 0, out)
        self.assertIn("problems: none", out)
        self.assertRegex(out, r"injected rules : [\d,]+ chars")
        self.assertIn("9.9.9 (fake)", out)

    def test_hook_interpreter_line_and_python_command(self):
        code, out, _ = self.run_script("doctor")
        self.assertRegex(out, r"(?m)^hook python    : python3 ")
        self.assertEqual(self.run_script("python")[0], 2)
        code, out, err = self.run_script("python", "definitely-not-an-interpreter")
        self.assertEqual(code, 1)
        self.assertIn("not found on PATH", err)
        self.assertFalse((self.cfg / "settings.json").exists(), "a refused interpreter must not be written")
        code, out, _ = self.run_script("python", sys.executable)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings()["env"]["MODEL_ROUTER_PYTHON"], sys.executable)
        code, out, _ = self.run_script("doctor")
        self.assertEqual(code, 0, out)
        self.assertIn("(MODEL_ROUTER_PYTHON from the user settings", out)
        code, out, _ = self.run_script("python", "default")
        self.assertEqual(code, 0, out)
        self.assertNotIn("env", self.settings())

    def test_share_writes_one_redacted_file(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        (self.cfg / "model-router").mkdir()
        (self.cfg / "model-router" / "routing-feedback.md").write_text(
            "# Routing corrections\n\n| date | situation | routed to | should be | why |\n|---|---|---|---|---|\n"
            "| 2026-10-01 | deploy with token=abc123secretvalue456 | here | operator | see https://wiki.internal.example.com/page |\n"
            "| 2026-10-02 | rotate DEPLOY_TOKEN=zzz999secretzzz | here | operator | Https://Wiki2.internal.example.com and ssh://git@code.internal.example.com/repo |\n", encoding="utf-8")
        if os.name != "nt":
            os.symlink(str(home / "missing-target"), str(home / "stale-link"))
        out_file = Path(self.tmp.name) / "out" / "share.txt"
        code, out, err = self.run_script("share", "--out", str(out_file), "--misses", "3", env={"HOME": str(home), "USERPROFILE": str(home)})
        self.assertEqual(code, 0, out + err)
        self.assertIn(str(out_file), out)
        text = out_file.read_text(encoding="utf-8")
        for needle in ("===== environment =====", "models.py doctor", "problems: none", "models.py show", "session_report.py", "before_after.py --misses 3",
                       "routing-feedback.md", "eval: not run", "token=[REDACTED]", "DEPLOY_TOKEN=[REDACTED]", "see [URL]", "[URL] and [URL]", "9.9.9 (fake)"):
            self.assertIn(needle, text)
        for leaked in ("abc123secretvalue456", "wiki.internal.example.com", "zzz999secretzzz", "Wiki2.internal", "code.internal"):
            self.assertNotIn(leaked, text)
        self.assertRegex(text, r"# Secret scan: [1-9]\d* value\(s\) replaced with \[REDACTED\]; 3 URL\(s\)")     # the bundle holds text the test does not control
        if os.name != "nt":
            self.assertIn("stale-link", text)
        self.assertEqual(self.run_script("share", "--misses", "many")[0], 2)
        self.assertEqual(self.run_script("share", "--bogus")[0], 2)

    def test_share_eval_asks_for_the_shell_and_falls_back(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        out_file = Path(self.tmp.name) / "new folder" / "share.txt"      # a relative --out into a folder that does not exist yet
        code, out, err = self.run_script("share", "--eval", "--out", os.path.join("new folder", "share.txt"), env=env)
        self.assertEqual(code, 0, out + err)
        text = out_file.read_text(encoding="utf-8")
        for needle in ("--allow-tools Bash", "(exit 2; shell granted)", "no case ran with the shell grant", "(exit 0; shell not granted)",
                       "cases passed 1/3, overall score 0.50",
                       "== chat-question [with] PASS score 1.00 turns 1 cost $0.080", "== ops-rebase-mr [with] FAIL score 0.50 turns 2 cost $0.130",
                       "FAIL operator-launched: Agent called 0x", 'TOOL Agent: {"subagent_type": "model-router:builder", "model": "sonnet"}',
                       "[...3 messages elided...]", "TEXT (agent): RESULT: failed",
                       "== gate-apply [with] FAIL score 0.00 turns 1 cost $0.100", "(no trace here: only a judge grader carries one"):
            self.assertIn(needle, text)
        self.assertNotIn("TOOL", text.split("== chat-question")[1].split("== ops-rebase-mr")[0], "a passed case needs no trace")
        results = list(out_file.parent.glob("router-evals-*.json"))
        self.assertEqual(len(results), 1, "the runner's JSON must land beside the bundle, wherever the command was run from")
        self.assertIn(str(results[0]), out)
        self.assertIn("not redacted", out)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(results[0].stat().st_mode), 0o600)
        code, out, err = self.run_script("share", "--eval", "--no-shell", "--out", str(out_file), env=env)
        self.assertEqual(code, 0, out + err)
        text = out_file.read_text(encoding="utf-8")
        self.assertNotIn("--allow-tools", text.split("===== claude plugin eval =====")[1], "--no-shell must not ask for the grant")
        self.assertIn("cases passed 1/3", text)
        blocked = Path(self.tmp.name) / "a-file"
        blocked.write_text("x")
        code, out, err = self.run_script("share", "--eval", "--out", str(blocked / "share.txt"), env=env)
        self.assertEqual(code, 1, "an unusable --out must stop the command before the eval spends anything")
        self.assertNotIn("running the eval suite", out)

    def test_share_describes_each_config_directory_from_its_own_files(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        other = Path(self.tmp.name) / "other"
        (other / "projects").mkdir(parents=True)
        (self.cfg / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "my-haiku-deployment"}}), encoding="utf-8")
        out_file = Path(self.tmp.name) / "share.txt"
        session = {"HOME": str(home), "USERPROFILE": str(home), "CLAUDECODE": "1", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "my-haiku-deployment"}
        code, out, err = self.run_script("share", "--out", str(out_file), str(self.cfg), "other", env=session)      # "other" is relative on purpose
        self.assertEqual(code, 0, out + err)
        text = out_file.read_text(encoding="utf-8")
        marker = "===== models.py show  (CLAUDE_CONFIG_DIR={0}) =====".format(other)
        self.assertIn(marker, text, "a relative config directory must be resolved before the reports run elsewhere")
        mine, theirs = text.split(marker)[0], text.split(marker)[1].split("=====")[0]
        self.assertIn("my-haiku-deployment", mine)
        self.assertIn("(none --", theirs, "the other config must not inherit this session's exported settings")
        self.assertNotIn("my-haiku-deployment", theirs)

    def test_redact_catches_the_usual_shapes_of_a_secret(self):
        m = load_models()
        leaks = [("export DB_PASSWORD=hunter2-Prod!", "hunter2"), ("deploy with DEPLOY_TOKEN=abc123secretvalue456 now", "abc123secret"),
                 ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"), ("authToken: abcdefgh12345678", "abcdefgh1234"),
                 ('config {"password": "s3cr3tPass", "apiKey": "abcd1234efgh5678"}', "s3cr3tPass"), ('config {"password": "s3cr3tPass", "apiKey": "abcd1234efgh5678"}', "abcd1234efgh"),
                 ('password="correct horse battery staple"', "horse battery"), ("pwd=Tr0ub4dor&3;xyz[9]", "xyz"),
                 ("Authorization: Bearer abcdefghijklmnop1234", "abcdefghijklmnop"), ("Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==", "dXNlcjpwYXNz"),
                 ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0 cut short", "eyJzdWIi"), ("ghp_abcdefghij1234", "abcdefghij"),
                 ("postgres://app:s3cr3t@db.internal:5432/x", "s3cr3t"), ("redis://:onlypass@cache.internal:6379", "onlypass"),
                 ("sk-ant-api03-abcdefghijklmnopqrstuvwx", "abcdefghijkl")]
        for line, fragment in leaks:
            out, n = m.redact(line)
            self.assertGreaterEqual(n, 1, line)
            self.assertNotIn(fragment, out, line)
        for line in ("tier models    : builder=sonnet (default), operator=haiku (default)", "mean context per call:            144,197 tokens",
                     "cache writes: 5-minute TTL 0 tok | 1-hour TTL 9 tok", "max_tokens=4096", "PASSWORD_FILE=/run/secrets/db", "tokenizer=bpe",
                     "secret=[REDACTED]", "subagent model : CLAUDE_CODE_SUBAGENT_MODEL=(unset)", "http://localhost:8080/path", "time 12:30:45 @home"):
            self.assertEqual(m.redact(line), (line, 0), line)
        for line, kept in (("see Https://Wiki.Internal.example.com/p now", "see [URL] now"), ("clone ssh://git@code.internal.example.com/repo.git", "clone [URL]"),
                           ("www.internal.example.com/x | next", "[URL] | next"), ("C:\\Users\\me\\file.txt and a/b", "C:\\Users\\me\\file.txt and a/b")):
            self.assertEqual(m.URL_PATTERN.sub("[URL]", line), kept)

    @unittest.skipIf(os.name == "nt", "the interpreter shims are shell scripts")
    def test_doctor_names_a_failing_python3_and_python_auto_fixes_it(self):
        shims = Path(self.tmp.name) / "shims"
        shims.mkdir()

        def shim(name, body):
            path = shims / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)

        env = {"PATH": str(shims) + os.pathsep + self.env["PATH"]}
        shim("python3", 'echo "Python was not found; run without arguments to install from the Microsoft Store" >&2; exit 9')
        shim("python", 'exec "{0}" "$@"'.format(sys.executable))
        code, out, _ = self.run_script("doctor", env=env)
        self.assertEqual(code, 0, out)
        self.assertIn("hook python    : python3 -> exit 9: Python was not found", out)
        self.assertIn("the hooks fall back to python ->", out)
        self.assertIn("every hook start first pays the failed `python3` attempt", out)
        code, out, _ = self.run_script("python", "auto", env=env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings()["env"]["MODEL_ROUTER_PYTHON"], "python")
        code, out, _ = self.run_script("doctor", env=env)
        self.assertEqual(code, 0, out)
        self.assertIn("hook python    : python (MODEL_ROUTER_PYTHON from the user settings", out)
        self.assertNotIn("every hook start first pays", out)
        (self.cfg / "settings.json").unlink()
        shim("python", "exit 7")
        code, out, _ = self.run_script("doctor", env=env)
        self.assertEqual(code, 1, out)
        self.assertIn("neither `python3` nor `python` runs from PATH", out)
        self.assertEqual(self.run_script("python", "auto", env=env)[0], 1)
        shim("python3", "echo 3.8.10")
        code, out, _ = self.run_script("doctor", env=env)
        self.assertEqual(code, 1, out)
        self.assertIn("the hooks start Python 3.8.10, and they need 3.9+", out)
        code, out, err = self.run_script("python", "auto", env=env)
        self.assertEqual(code, 1, out + err)
        self.assertIn("too old", out)
        self.assertFalse((self.cfg / "settings.json").exists())

    def test_doctor_reports_problems(self):
        code, out, _ = self.run_script("doctor", env={"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "opus"})
        self.assertEqual(code, 1)
        self.assertIn("FORCE", out)
        (self.cfg / "model-router").mkdir()
        (self.cfg / "model-router" / "config.json").write_text(json.dumps({"operator": "haiku[1m]"}))
        code, out, _ = self.run_script("doctor")
        self.assertEqual(code, 1)
        self.assertIn("INVALID", out)
        code, out, _ = self.run_script("doctor", env={"CLAUDE_PLUGIN_ROOT": self.tmp.name})
        self.assertEqual(code, 1)
        self.assertIn("MISSING", out)

    def test_set_and_reset(self):
        code, out, _ = self.run_script("set", "builder=opus", "operator=sonnet")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((self.cfg / "model-router" / "config.json").read_text()), {"builder": "opus", "operator": "sonnet"})
        self.assertEqual(self.run_script("set", "builder=haiku[1m]")[0], 2)
        self.assertEqual(self.run_script("reset", "builder")[0], 0)
        self.assertEqual(json.loads((self.cfg / "model-router" / "config.json").read_text()), {"operator": "sonnet"})
        self.assertEqual(self.run_script("reset")[0], 0)
        self.assertEqual(json.loads((self.cfg / "model-router" / "config.json").read_text()), {})
        self.assertEqual(self.run_script("reset", "nope")[0], 2)

    def test_map_unmap_and_forks_on_edge_case_settings(self):
        (self.cfg / "settings.json").write_text("{}")
        code, out, _ = self.run_script("map", "haiku=my-haiku-deployment")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings()["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "my-haiku-deployment")
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.run_script("map", "haiku=my-haiku-deployment")[0], 0)
        self.assertEqual(len(self.backups()), 1, "a no-op map must not back up or rewrite")
        self.assertEqual(self.run_script("unmap", "sonnet")[0], 0)
        self.assertEqual(len(self.backups()), 1, "unmapping an unmapped alias must not back up")
        self.assertEqual(self.run_script("forks", "off")[0], 0)
        self.assertEqual(self.settings()["env"]["CLAUDE_CODE_FORK_SUBAGENT"], "false")
        self.assertIn("fork gate  : off", self.run_script("show")[1])
        self.assertEqual(self.run_script("forks", "on")[0], 0)
        self.assertNotIn("CLAUDE_CODE_FORK_SUBAGENT", self.settings().get("env", {}))
        self.assertEqual(self.run_script("unmap", "haiku")[0], 0)
        self.assertNotIn("env", self.settings())
        self.assertEqual(self.run_script("forks", "sideways")[0], 2)
        (self.cfg / "settings.json").write_text('{"env": null, "model": "opus"}')
        self.assertEqual(self.run_script("map", "sonnet=x")[0], 0)
        self.assertEqual(self.settings(), {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "x"}, "model": "opus"})
        before = len(self.backups())
        for bad in ('{"env": [1]}', "[1]", "not json", ""):
            (self.cfg / "settings.json").write_text(bad)
            self.assertEqual(self.run_script("map", "sonnet=x")[0], 1, bad)
            self.assertEqual((self.cfg / "settings.json").read_text(), bad, "a refused write must not touch the file")
        self.assertEqual(len(self.backups()), before, "a refused write must not leave a backup")
        self.assertEqual(list(self.cfg.glob(".settings.json.*.tmp")), [])

    def test_show_reads_project_and_shell_layers(self):
        project = Path(self.tmp.name) / "proj" / ".claude"
        project.mkdir(parents=True)
        (project / "settings.local.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "local-haiku"}}))
        code, out, _ = self.run_script("show", cwd=project.parent, env={"ANTHROPIC_DEFAULT_SONNET_MODEL": "shell-sonnet"})
        self.assertEqual(code, 0)
        self.assertIn("haiku     -> local-haiku", out)
        self.assertIn("local settings", out)
        self.assertIn("sonnet    -> shell-sonnet", out)
        self.assertIn("shell environment", out)
        code, out, _ = self.run_script("map", "haiku=user-haiku", cwd=project.parent)
        self.assertEqual(code, 0)
        self.assertIn("NOTE", out)

    def test_settings_files_beat_the_shell(self):
        (self.cfg / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "user-haiku"}}))
        code, out, _ = self.run_script("show", env={"ANTHROPIC_DEFAULT_HAIKU_MODEL": "shell-haiku"})
        self.assertEqual(code, 0)
        self.assertIn("haiku     -> user-haiku", out)
        self.assertNotIn("-> shell-haiku", out)
        self.assertIn("ANTHROPIC_DEFAULT_HAIKU_MODEL=shell-haiku (shell environment) is overridden by", out)
        code, out, _ = self.run_script("map", "haiku=other-haiku", env={"ANTHROPIC_DEFAULT_HAIKU_MODEL": "shell-haiku"})
        self.assertEqual(code, 0)
        self.assertIn("NOTE: ANTHROPIC_DEFAULT_HAIKU_MODEL=shell-haiku (shell environment) is overridden by", out)
        self.assertNotIn("also set in the shell", out)

    def test_running_session_exports_are_stale_and_scrubbed_for_check(self):
        session = {"CLAUDECODE": "1", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "old-haiku"}
        code, out, _ = self.run_script("show", env=session)
        self.assertEqual(code, 0)
        self.assertIn("haiku     -> old-haiku   (ANTHROPIC_DEFAULT_HAIKU_MODEL, exported by the running session (stale; restart to clear))", out)
        self.assertIn("exported by the running session (stale; restart to clear)", self.run_script("doctor", env=session)[1])
        (self.cfg / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "old-haiku"}}))
        self.assertNotIn("is overridden by", self.run_script("show", env=session)[1], "a session carrying the file's own value is not an override")
        code, out, _ = self.run_script("check", env={"ANTHROPIC_DEFAULT_HAIKU_MODEL": "old-haiku"})
        self.assertEqual(code, 1)
        self.assertIn("leaked ANTHROPIC_DEFAULT_HAIKU_MODEL=old-haiku", out, "outside a session the launch environment is passed through")
        code, out, _ = self.run_script("check", env=session)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"haiku\s+OK\s+claude-haiku-4-5")
        self.assertNotIn("leaked", out)

    def test_managed_settings_paths(self):
        m = load_models()
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(m.managed_settings_base(), Path("/Library/Application Support/ClaudeCode"))
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, {"ProgramFiles": r"C:\Program Files (x86)"}):
            self.assertEqual(m.managed_settings_base(), Path(r"C:\Program Files\ClaudeCode"), "Claude Code hardcodes the path; %ProgramFiles% is not consulted")
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(m.managed_settings_base(), Path("/etc/claude-code"))
        base = Path(self.tmp.name) / "managed"
        (base / "managed-settings.d").mkdir(parents=True)
        for name in ("20-b.json", "10-a.json", ".hidden.json", "notes.txt"):
            (base / "managed-settings.d" / name).write_text("{}")
        (base / "managed-settings.d" / "sub.json").mkdir()
        with mock.patch.object(m, "managed_settings_base", return_value=base):
            self.assertEqual(m.managed_settings_paths(), [base / "managed-settings.json", base / "managed-settings.d" / "10-a.json", base / "managed-settings.d" / "20-b.json"])
        with mock.patch.object(m, "managed_settings_base", return_value=base / "missing"):
            self.assertEqual(m.managed_settings_paths(), [base / "missing" / "managed-settings.json"])

    def test_doctor_reports_whether_the_plugin_is_enabled(self):
        (self.cfg / "settings.json").write_text(json.dumps({"enabledPlugins": {"model-router@shop": False, "other@shop": True}}))
        code, out, _ = self.run_script("doctor")
        self.assertEqual(code, 1)
        self.assertIn("plugin enabled : model-router@shop = false (user settings", out)
        self.assertIn("model-router@shop is disabled", out)
        project = Path(self.tmp.name) / "proj" / ".claude"
        project.mkdir(parents=True)
        (project / "settings.json").write_text(json.dumps({"enabledPlugins": {"model-router@shop": True}}))
        code, out, _ = self.run_script("doctor", cwd=project.parent)
        self.assertEqual(code, 0, out)
        self.assertIn("plugin enabled : model-router@shop = true (project settings", out)
        (self.cfg / "settings.json").write_text("{}")
        code, out, _ = self.run_script("doctor")
        self.assertEqual(code, 0, out)
        self.assertIn("no enabledPlugins entry for model-router@<marketplace>", out)
        cached = Path(self.tmp.name) / "plugins" / "cache" / "shop" / "model-router"
        cached.mkdir(parents=True)
        for folder in ("rules", "hooks"):
            os.symlink(ROOT / folder, cached / folder, target_is_directory=True)
        code, out, _ = self.run_script("doctor", env={"CLAUDE_PLUGIN_ROOT": str(cached)})
        self.assertEqual(code, 1, out)
        self.assertIn("installed from a marketplace", out)

    def test_fork_gate_parses_booleans_like_claude_code(self):
        for value, state in (("off", "off"), ("OFF", "off"), ("0", "off"), ("no", "off"), ("on", "on"), ("TRUE", "on"), ("1", "on")):
            (self.cfg / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_FORK_SUBAGENT": value}}))
            out = self.run_script("show")[1]
            self.assertIn(f"fork gate  : {state}  (CLAUDE_CODE_FORK_SUBAGENT={value}", out)
            self.assertNotIn("not a recognised boolean", out)
        (self.cfg / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_FORK_SUBAGENT": "maybe"}}))
        out = self.run_script("show")[1]
        self.assertIn("fork gate  : on  (CLAUDE_CODE_FORK_SUBAGENT=maybe", out)
        self.assertIn("not a recognised boolean; Claude Code ignores it (default on)", out)
        self.assertIn("Launches still run in the background by default", self.run_script("forks", "off")[1])
        self.assertNotIn("foreground", self.run_script("show")[1])

    def test_map_with_an_empty_value_is_a_usage_error(self):
        (self.cfg / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "x"}}))
        code, _, err = self.run_script("map", "haiku=")
        self.assertEqual(code, 2)
        self.assertIn("unmap haiku", err)
        self.assertEqual(self.settings()["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "x", "`map haiku=` must not unmap")
        self.assertEqual(self.run_script("map", "haiku=  ")[0], 2)

    def test_check_reports_an_unrunnable_claude(self):
        m = load_models()
        with mock.patch.object(m.subprocess, "run", side_effect=OSError(8, "Exec format error")):
            self.assertEqual(m.check_one("haiku"), {"model": "haiku", "status": "FAIL", "detail": "could not run claude: [Errno 8] Exec format error"})
        with mock.patch.object(m.subprocess, "run", side_effect=FileNotFoundError(2, "No such file")):
            self.assertEqual(m.check_one("haiku")["detail"], "`claude` not found on PATH")

    def test_check_parses_results_and_recommends(self):
        code, out, _ = self.run_script("check")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"sonnet\s+OK\s+claude-sonnet-4-5")
        self.assertRegex(out, r"haiku\s+OK\s+claude-haiku-4-5")
        self.assertIn("$0.0012", out)
        self.assertIn("tiers_ok\": true", out)
        code, out, _ = self.run_script("check", "--all", "my-haiku-deployment")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"opus\s+FAIL\s+.*HTTP 404")
        self.assertRegex(out, r"fable\s+FAIL\s+.*E: boom")
        self.assertRegex(out, r"my-haiku-deployment\s+FALLBACK\s+claude-sonnet-4-5")
        (self.cfg / "model-router").mkdir()
        (self.cfg / "model-router" / "config.json").write_text(json.dumps({"builder": "opus"}))
        code, out, _ = self.run_script("check", "--all")
        self.assertEqual(code, 1)
        self.assertIn("builder         opus    FAIL", out)
        self.assertIn("cheaper and OK: haiku, sonnet", out)
        self.assertEqual(self.run_script("check", "--bogus")[0], 2)


if __name__ == "__main__":
    unittest.main()
