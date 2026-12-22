#!/usr/bin/env python3
"""model-router setup helper: show, check and set the models behind each routing tier; a doctor for the router.

  models.py show                        tier models, alias mappings (with the file that sets each), overrides
  models.py check [--all] [model ...]   one minimal request per model through `claude -p`: who answered, cost
  models.py set builder=<alias> operator=<alias> senior_operator=<alias>
  models.py reset [tier ...]            forget the stored tier models (all when none named) -> defaults
  models.py map <alias>=<model-id>      point an alias at a model id / deployment name (settings.json env)
  models.py unmap <alias>
  models.py forks off|on                off: CLAUDE_CODE_FORK_SUBAGENT=false in settings.json env; on: remove it
  models.py doctor                      read-only self-check: is the router installed, injected and active?
  models.py python auto|default|<cmd>   the interpreter the hooks start (MODEL_ROUTER_PYTHON in settings.json env)
  models.py share [--out FILE] [--eval [--no-shell]] [--misses N] [CONFIG_DIR ...]
                                        one text file of diagnostics for whoever tunes the router (default
                                        ~/router-share-<host>.txt, readable by its owner only); --eval also runs the eval
                                        suite, which spends usage: with the shell grant first, without it if refused; the
                                        runner's raw JSON stays beside the file, unredacted, and is not meant to be sent

Everything is per config directory (CLAUDE_CONFIG_DIR, default ~/.claude), because different
configs can sit behind different providers. `check` runs in the environment it is called from,
so run it from inside the session whose gateway you want to test. It always probes the three
tier aliases; named models are probed as well and `--all` adds the remaining aliases. Its exit
code is 0 iff every tier's current alias answered OK -- the extra probes never change it.
`doctor` exits 1 when it found a problem. Writers exit 2 on a usage error, 1 when they refuse a file.

Settings precedence, lowest to highest, as Claude Code merges the `env` blocks: user settings
(<config dir>/settings.json), <cwd>/.claude/settings.json, <cwd>/.claude/settings.local.json,
managed settings (managed-settings.json, then managed-settings.d/*.json). Claude Code applies
each layer's env block over the launch environment, so a settings file beats the shell for the
variables handled here; the shell only counts when no settings file sets the variable. A
--settings file or JSON given on the command line sits between the local and the managed layer
and is not visible from here. `map`, `unmap` and `forks` write the user file only.

Inside a running session (the Bash tool sets CLAUDECODE=1) the settings env is already exported
into the process: `check` scrubs those variables from the child's environment so `claude -p`
re-reads the settings files, and `show`/`doctor` call an exported value that no settings file
sets any more stale.

Forks: in Claude Code 2.1.28x every Agent launch is asynchronous while the fork feature is on
(the Agent tool has no run_in_background parameter) and its own prompt tells the model to "fork
yourself" while this plugin's hook denies forks. `forks off` (CLAUDE_CODE_FORK_SUBAGENT=false)
removes the fork agent type (so there is nothing to deny) and puts the run_in_background
parameter back on the Agent tool; launches still run in the background by default, and the
routing rules then tell the main session to pass run_in_background: false for builders and the
coordinator (operators keep background: true regardless).
"""
import datetime
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ALIASES = ("haiku", "sonnet", "opus", "fable")  # what the Agent tool's `model` parameter accepts, cheapest first
TIERS = {"builder": "sonnet", "operator": "haiku", "senior_operator": "sonnet"}
ALIAS_ENV = {a: f"ANTHROPIC_DEFAULT_{a.upper()}_MODEL" for a in ALIASES}
FORK_VAR, SUBAGENT_VAR, FORCE_VAR = "CLAUDE_CODE_FORK_SUBAGENT", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE"
PYTHON_VAR = "MODEL_ROUTER_PYTHON"  # the interpreter the hook commands try first; they are written as "${MODEL_ROUTER_PYTHON:-python3}" ... || python ...
SLOW_START_MS = 250  # a Python start slower than this is worth a line in `doctor`
STALE_SOURCE = "exported by the running session (stale; restart to clear)"
CHECK_TIMEOUT = 120  # per model; the pool runs CHECK_WORKERS at a time
CHECK_WORKERS = 4
PROBE_BUDGET_USD = "0.25"


def config_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def router_dir():
    return config_dir() / "model-router"


def router_config_path():
    return router_dir() / "config.json"


def load_json(path, default=None):
    """Parsed JSON, or `default` when the file is missing, unreadable or not valid JSON."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def stored_tiers():
    saved = load_json(router_config_path(), {})
    return saved if isinstance(saved, dict) else {}


def tier_models():
    """Tier -> alias in effect: the stored value when it is a known alias, else the default (as the hooks do)."""
    saved = stored_tiers()
    return {tier: saved.get(tier) if saved.get(tier) in ALIASES else default for tier, default in TIERS.items()}


def invalid_tiers():
    """Tier -> stored value that is not one of the aliases (ignored by the hooks)."""
    return {tier: value for tier, value in stored_tiers().items() if tier in TIERS and value not in ALIASES}


# --- settings files, merged the way Claude Code merges them ---------------------------------

def managed_settings_base():
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform.startswith("win"):
        return Path(r"C:\Program Files\ClaudeCode")  # hardcoded in Claude Code; it does not consult %ProgramFiles%
    return Path("/etc/claude-code")


def managed_settings_paths():
    """managed-settings.json, then the managed-settings.d/*.json drop-ins (regular files, by name) -- on every platform."""
    base = managed_settings_base()
    try:
        drop_ins = sorted(e.name for e in os.scandir(base / "managed-settings.d") if e.name.endswith(".json") and not e.name.startswith(".") and e.is_file())
    except OSError:
        drop_ins = []
    return [base / "managed-settings.json"] + [base / "managed-settings.d" / name for name in drop_ins]


def settings_files():
    """(label, path) lowest to highest precedence."""
    cwd = Path.cwd()
    files = [("user settings", config_dir() / "settings.json"), ("project settings", cwd / ".claude" / "settings.json"),
             ("local settings", cwd / ".claude" / "settings.local.json")]
    return files + [("managed settings", p) for p in managed_settings_paths()]


_LAYERS = None


def settings_layers():
    """(label, path, settings dict) lowest to highest precedence; files that are missing or not a JSON object are skipped."""
    global _LAYERS
    if _LAYERS is None:
        _LAYERS = [(label, path, data) for label, path in settings_files() for data in [load_json(path, None)] if isinstance(data, dict)]
    return _LAYERS


def env_layers():
    """(label, path, env dict) lowest to highest precedence, for the files whose `env` is an object."""
    return [(label, path, data["env"]) for label, path, data in settings_layers() if isinstance(data.get("env"), dict)]


def settings_env(name):
    """(value, source) of `name` from the highest settings file whose env block sets it, else (None, None)."""
    for label, path, env in reversed(env_layers()):
        if env.get(name) not in (None, ""):
            value = env[name]
            return (json.dumps(value) if isinstance(value, bool) else str(value)), f"{label} {path}"
    return None, None


def session_var(name):
    """True for the variables a running session has already exported from its settings (and `check` scrubs)."""
    return (name.startswith("ANTHROPIC_DEFAULT_") and name.endswith("_MODEL")) or name in (FORK_VAR, SUBAGENT_VAR, FORCE_VAR, PYTHON_VAR)


def in_session():
    return bool(os.environ.get("CLAUDECODE"))


def shell_source(name):
    return STALE_SOURCE if in_session() and session_var(name) else "shell environment"


def env_setting(name):
    """(value, source) of an environment variable as Claude Code sees it: the highest settings file that sets it (Claude Code
    applies the settings env over the launch environment), else the shell."""
    value, src = settings_env(name)
    if value is not None:
        return value, src
    if os.environ.get(name):
        return os.environ[name], shell_source(name)
    return None, None


def shell_override_note(name):
    """A line when the launch environment also carries `name` but a settings file overrides it; None otherwise."""
    shell = os.environ.get(name)
    value, src = settings_env(name)
    if not shell or value is None or (in_session() and shell == value):  # a session exports the files' own value: not an override
        return None
    return f"{name}={shell} ({shell_source(name)}) is overridden by {name}={value} in the {src}: Claude Code applies the settings env over the launch environment."


def effective_env(name):
    return env_setting(name)[0]


def top_setting(key):
    """(value, source) of a top-level settings key from the highest file that sets it."""
    for label, path, data in reversed(settings_layers()):
        if data.get(key) not in (None, ""):
            return data[key], f"{label} {path}"
    return None, None


def higher_env_sources(name, above="user settings"):
    """Settings layers above `above` that also set `name` (they win over what `map`/`forks` write); never the shell, which loses to every file."""
    labels = [label for label, _ in settings_files()]
    return [f"{label} {path}" for label, path, env in env_layers() if labels.index(label) > labels.index(above) and env.get(name) not in (None, "")]


def provider():
    for flag, label in (("CLAUDE_CODE_USE_FOUNDRY", "Microsoft Foundry"), ("CLAUDE_CODE_USE_BEDROCK", "Amazon Bedrock"),
                        ("CLAUDE_CODE_USE_VERTEX", "Google Vertex AI")):
        if effective_env(flag):
            return label
    return "Anthropic API gateway" if effective_env("ANTHROPIC_BASE_URL") else "Anthropic (direct)"


def main_model_line():
    model, src = top_setting("model")
    env_model, env_src = env_setting("ANTHROPIC_MODEL")
    if model and env_model:
        return f'{model}   ("model" in {src}; ANTHROPIC_MODEL={env_model} is also set in {env_src})'
    if model:
        return f'{model}   ("model" in {src})'
    if env_model:
        return f"{env_model}   (ANTHROPIC_MODEL from {env_src})"
    return "(default)"


def fork_gate():
    """(state, detail): the fork feature is off when CLAUDE_CODE_FORK_SUBAGENT parses as false, the way Claude Code parses booleans."""
    value, src = env_setting(FORK_VAR)
    if value is None:
        return "on", ("Claude Code default: Agent launches are asynchronous and the fork agent type exists; `forks off` removes that type "
                      "and puts run_in_background back on the Agent tool")
    word = value.strip().lower()
    if word in ("0", "false", "no", "off"):
        return "off", f"{FORK_VAR}={value} ({src}): no fork agent type; the Agent tool has run_in_background again, launches still default to the background"
    if word in ("1", "true", "yes", "on"):
        return "on", f"{FORK_VAR}={value} ({src})"
    return "on", f"{FORK_VAR}={value} ({src}) is not a recognised boolean; Claude Code ignores it (default on)"


def subagent_model_lines():
    """Lines about CLAUDE_CODE_SUBAGENT_MODEL(_FORCE); the second element says whether _FORCE is set."""
    lines, forced = [], False
    value, src = env_setting(FORCE_VAR)
    if value:
        forced = True
        lines.append(f"WARNING    : {FORCE_VAR}={value} ({src}) forces every subagent onto that model: the Agent tool ignores the "
                     "model parameter and the agents' frontmatter, so tier routing has no effect until it is unset.")
    value, src = env_setting(SUBAGENT_VAR)
    if value:
        lines.append(f"note       : {SUBAGENT_VAR}={value} ({src}) is only the default for agents that name no model; "
                     "the router's agents all do and its hook sets one on every launch, so routing is unaffected.")
    return lines, forced


def cmd_show(_args):
    print(f"config dir : {config_dir()}")
    print(f"provider   : {provider()}")
    print(f"main model : {main_model_line()}")
    print("tiers      :")
    invalid = invalid_tiers()
    for tier, model in tier_models().items():
        if tier in invalid:
            print(f"  {tier:15} -> {model}  (default; stored value {invalid[tier]!r} is INVALID and ignored)")
        else:
            print(f"  {tier:15} -> {model}{'' if tier in stored_tiers() else '  (default)'}")
    print("alias maps :")
    mapped = {alias: env_setting(var) for alias, var in ALIAS_ENV.items() if effective_env(var)}
    for alias, (value, src) in mapped.items():
        print(f"  {alias:9} -> {value}   ({ALIAS_ENV[alias]}, {src})")
    if not mapped:
        print("  (none -- each alias resolves to Claude Code's default model id)")
    state, detail = fork_gate()
    print(f"fork gate  : {state}  ({detail})")
    lines, _ = subagent_model_lines()
    for line in lines:
        print(line)
    watched = list(ALIAS_ENV.values()) + [FORK_VAR, SUBAGENT_VAR, FORCE_VAR]
    for note in filter(None, map(shell_override_note, watched)):
        print(f"note       : {note}")
    if any("settings" in (env_setting(v)[1] or "") for v in watched):
        print("note       : a --settings file or JSON passed on the command line overrides the user, project and local files (not managed settings) and is not visible here.")
    return 0


# --- check -----------------------------------------------------------------------------------

def family(model_id):
    """The alias a model id belongs to; None when unknown or when the id names more than one."""
    found = [a for a in ALIASES if a in (model_id or "").lower()]
    return found[0] if len(found) == 1 else None


def result_record(stdout):
    """The `{"type": "result", ...}` object from `claude -p --output-format json`: the last JSON line, warnings before it ignored."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    for candidate in [line.strip() for line in reversed(lines)] + [stdout.strip()]:
        if not candidate or candidate[0] not in "{[":
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, list):
            data = next((d for d in reversed(data) if isinstance(d, dict) and d.get("type") == "result"), None)
        if isinstance(data, dict) and data.get("type") == "result":
            return data
    return None


def last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def check_one(model):
    argv = [shutil.which("claude") or "claude", "-p", "Reply with the single word OK.", "--model", model, "--output-format", "json", "--max-turns", "1",
            "--tools", "", "--system-prompt", "Answer with exactly what is asked.", "--no-session-persistence", "--strict-mcp-config",
            "--max-budget-usd", PROBE_BUDGET_USD]
    env = dict(os.environ)
    if env.get("CLAUDECODE"):  # the session exported its settings env; drop it so the child applies the settings files itself
        for key in [k for k in env if session_var(k)]:
            del env[key]
    started = time.time()
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CHECK_TIMEOUT, env=env)
    except FileNotFoundError:
        return {"model": model, "status": "FAIL", "detail": "`claude` not found on PATH"}
    except OSError as exc:
        return {"model": model, "status": "FAIL", "detail": f"could not run claude: {exc}"[:200]}
    except subprocess.TimeoutExpired:
        return {"model": model, "status": "FAIL", "detail": f"no answer within {CHECK_TIMEOUT}s"}
    seconds = time.time() - started

    result = result_record(proc.stdout)
    if result is None:
        detail = last_line(proc.stderr) or last_line(proc.stdout) or f"exit code {proc.returncode}"
        return {"model": model, "status": "FAIL", "detail": detail[:200]}
    out = {"model": model, "seconds": round(seconds, 1), "cost_usd": result.get("total_cost_usd")}
    if result.get("is_error") or result.get("subtype") != "success":
        detail = str(result.get("result") or result.get("subtype") or "error")
        if result.get("api_error_status"):
            detail = f"HTTP {result['api_error_status']}: {detail}"
        return {**out, "status": "FAIL", "detail": detail[:200]}

    # Claude Code also makes small helper calls on its fast model; the model that answered is
    # the one that carried the conversation context, not the one with the most output tokens.
    def context_tokens(usage):
        return sum(usage.get(k) or 0 for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))

    answered = sorted((result.get("modelUsage") or {}).items(), key=lambda kv: -context_tokens(kv[1]))
    answered_by = answered[0][0] if answered else "?"
    out.update(status="OK", answered_by=answered_by)
    wanted = family(effective_env(ALIAS_ENV[model]) or model) if model in ALIASES else family(model)
    got = family(answered_by)
    if wanted and got and got != wanted:
        out["status"] = "FALLBACK"
        out["detail"] = f"asked for {wanted}, but {answered_by} answered"
    return out


def money(value):
    return f"${value:.4f}" if isinstance(value, (int, float)) else "-"


def tier_summary(results):
    """Per-tier status lines plus a ready-to-copy `set` line; the second element is True iff every tier's alias is OK."""
    status = {r["model"]: r["status"] for r in results}
    lines, fixes, all_ok = [], [], True
    for tier, alias in tier_models().items():
        state = status.get(alias, "not checked")
        all_ok = all_ok and state == "OK"
        line = f"  {tier:15} {alias:7} {state}"
        if state != "OK":
            better = next((a for a in ALIASES[ALIASES.index(alias):] if status.get(a) == "OK"), None)
            if better:
                line += f"  -> cheapest alias at or above {alias} that answered OK: {better}"
                fixes.append(f"{tier}={better}")
            else:
                unprobed = [a for a in ALIASES[ALIASES.index(alias):] if a not in status]
                cheaper = [a for a in ALIASES[:ALIASES.index(alias)] if status.get(a) == "OK"]
                line += "  -> no alias at or above it answered OK" + (f"; try `check --all` (not probed: {', '.join(unprobed)})" if unprobed else "; map it to a working deployment")
                line += f"; cheaper and OK: {', '.join(cheaper)}" if cheaper else ""
        lines.append(line)
    if fixes:
        lines.append(f"to apply: python3 {Path(__file__).resolve()} set {' '.join(fixes)}")
    return lines, all_ok


def cmd_check(args):
    everything = "--all" in args
    named = [a for a in args if a != "--all"]
    if any(a.startswith("-") for a in named):
        print("usage: models.py check [--all] [model ...]", file=sys.stderr)
        return 2
    aliases = ALIASES if everything else ("haiku", "sonnet")
    models = list(dict.fromkeys([a for a in ALIASES if a in list(tier_models().values()) + list(aliases)] + named))
    rounds = -(-len(models) // CHECK_WORKERS)
    print(f"provider: {provider()}   config dir: {config_dir()}")
    print(f"checking {', '.join(models)} -- one minimal request each, {CHECK_WORKERS} at a time, up to {CHECK_TIMEOUT}s per model "
          f"(worst case about {rounds * CHECK_TIMEOUT}s)\n")
    with ThreadPoolExecutor(max_workers=CHECK_WORKERS) as pool:
        results = list(pool.map(check_one, models))
    print(f"{'requested':28} {'status':9} {'answered by':34} {'time':>6} {'cost':>8}  detail")
    for r in results:
        print(f"{r['model']:28} {r['status']:9} {r.get('answered_by', '-'):34} {(str(r['seconds']) + 's') if 'seconds' in r else '-':>6} {money(r.get('cost_usd')):>8}  {r.get('detail', '')}")
    total = sum(r["cost_usd"] for r in results if isinstance(r.get("cost_usd"), (int, float)))
    print(f"{'total':28} {'':9} {'':34} {'':>6} {money(total):>8}")
    lines, all_ok = tier_summary(results)
    print("\ntiers:")
    print("\n".join(lines))
    print("\n" + json.dumps({"results": results, "tiers": tier_models(), "tiers_ok": all_ok}))
    return 0 if all_ok else 1


# --- writers ---------------------------------------------------------------------------------

def write_router_config(saved):
    path = router_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
    return path


def cmd_set(args):
    chosen = {}
    for arg in args:
        tier, _, model = arg.partition("=")
        if tier not in TIERS or model not in ALIASES:
            print(f"invalid: {arg!r} -- use <tier>=<alias>, tier one of {', '.join(TIERS)}, alias one of {', '.join(ALIASES)}", file=sys.stderr)
            return 2
        chosen[tier] = model
    if not chosen:
        print("nothing to set", file=sys.stderr)
        return 2
    saved = stored_tiers()
    saved.update(chosen)
    print(f"saved {chosen} -> {write_router_config(saved)}\nTakes effect in sessions started from now on.")
    return 0


def cmd_reset(args):
    bad = [a for a in args if a not in TIERS]
    if bad:
        print(f"unknown tier(s) {', '.join(bad)}; one of {', '.join(TIERS)}", file=sys.stderr)
        return 2
    saved = stored_tiers()
    removed = {tier: saved.pop(tier) for tier in (args or list(TIERS)) if tier in saved}
    if not removed:
        print(f"nothing stored for {', '.join(args or TIERS)}; the defaults already apply ({TIERS})")
        return 0
    write_router_config(saved)
    print(f"removed {removed} from {router_config_path()}; defaults apply: " +
          ", ".join(f"{t}={TIERS[t]}" for t in removed) + "\nTakes effect in sessions started from now on.")
    return 0


def backup_path(path):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S.%f")
    candidate, n = path.with_name(f"{path.name}.bak-{stamp}"), 1
    while candidate.exists():
        candidate, n = path.with_name(f"{path.name}.bak-{stamp}-{n}"), n + 1
    return candidate


def atomic_write(path, text):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_settings_env(key, value):
    """Set `key` (remove it when value is None) in the env block of the user's settings.json: validate, then back up, then write atomically."""
    global _LAYERS
    path = config_dir() / "settings.json"
    settings = load_json(path, None) if path.exists() else {}
    if settings is None:
        print(f"{path} exists but could not be parsed; not touching it", file=sys.stderr)
        return 1
    if not isinstance(settings, dict):
        print(f"{path} is not a JSON object; not touching it", file=sys.stderr)
        return 1
    env = settings.get("env")
    env = {} if env is None else env
    if not isinstance(env, dict):
        print(f'{path}: "env" is not an object; not touching it', file=sys.stderr)
        return 1
    others = higher_env_sources(key)
    if (value is None and key not in env) or (value is not None and env.get(key) == value):
        print(f"{key} {'is not set in' if value is None else 'already = ' + value + ' in'} {path}; nothing to change")
    else:
        if path.exists():
            backup = backup_path(path)
            shutil.copy2(path, backup)
            print(f"backup: {backup}")
        env = dict(env)
        if value is None:
            env.pop(key)
        else:
            env[key] = value
        if env:
            settings["env"] = env
        else:
            settings.pop("env", None)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
        _LAYERS = None
        print(f"{key} {'removed from' if value is None else '= ' + value + ' in'} {path}\nTakes effect in sessions started from now on.")
    for src in others:
        print(f"NOTE: {key} is also set in the {src}, which overrides {path}.")
    note = shell_override_note(key)
    if note:
        print(f"NOTE: {note}")
    return 0


def write_alias_map(alias, value):
    if alias not in ALIASES:
        print(f"unknown alias {alias!r}; one of {', '.join(ALIASES)}", file=sys.stderr)
        return 2
    return write_settings_env(ALIAS_ENV[alias], value)


def cmd_map(args):
    if len(args) != 1 or "=" not in args[0]:
        print("usage: models.py map <alias>=<model-id>", file=sys.stderr)
        return 2
    alias, _, value = args[0].partition("=")
    if not value.strip():
        print(f"usage: models.py map <alias>=<model-id> -- the value is empty; `unmap {alias}` removes a mapping", file=sys.stderr)
        return 2
    return write_alias_map(alias, value.strip())


def cmd_unmap(args):
    if len(args) != 1:
        print("usage: models.py unmap <alias>", file=sys.stderr)
        return 2
    return write_alias_map(args[0], None)


def cmd_forks(args):
    if args not in (["off"], ["on"]):
        print("usage: models.py forks off|on", file=sys.stderr)
        return 2
    code = write_settings_env(FORK_VAR, "false" if args == ["off"] else None)
    if code == 0:
        print("Fork feature off: no fork agent type (nothing left to deny) and the Agent tool has its run_in_background parameter back. "
              "Launches still run in the background by default; the routing rules tell the main session to pass run_in_background: false "
              "for builders and the coordinator (operators keep background: true)."
              if args == ["off"] else "Fork feature back to Claude Code's default: every Agent launch is asynchronous and the fork agent type exists.")
    return code


# --- doctor ----------------------------------------------------------------------------------

def plugin_root():
    return Path(os.environ.get("CLAUDE_PLUGIN_ROOT") or Path(__file__).resolve().parent.parent.parent.parent)


def count_files(folder):
    try:
        return sum(1 for e in os.scandir(folder) if e.is_file())
    except OSError:
        return 0


def claude_version():
    exe = shutil.which("claude")
    if not exe:
        return None, None
    try:
        proc = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        return exe, (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else "(no version output)"
    except (OSError, subprocess.SubprocessError) as exc:
        return exe, f"could not run --version: {exc}"


def plugin_enabled():
    """(key, value, source) of the highest settings file's enabledPlugins entry for model-router@<marketplace>, else (None, None, None)."""
    found = (None, None, None)
    for label, path, data in settings_layers():
        plugins = data.get("enabledPlugins")
        for key, value in (plugins.items() if isinstance(plugins, dict) else ()):
            if key.startswith("model-router@"):
                found = (key, value, f"{label} {path}")
    return found


# --- the interpreter the hooks start ----------------------------------------------------------

def interpreter_probe(name):
    """(path, version, milliseconds, detail) for one interpreter name as a hook's shell would find it; version is None when it does not run."""
    exe = shutil.which(name)
    if not exe:
        return None, None, 0.0, "not found on PATH"
    started = time.perf_counter()
    try:
        proc = subprocess.run([exe, "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return exe, None, (time.perf_counter() - started) * 1000, f"could not run: {exc}"
    ms = (time.perf_counter() - started) * 1000
    version = proc.stdout.strip() if proc.returncode == 0 else ""
    return exe, version or None, ms, "" if version else f"exit {proc.returncode}: {last_line(proc.stderr or proc.stdout) or 'no output'}"


def too_old(version):
    """True when a "3.8.10"-style version is below the 3.9 the hooks need."""
    try:
        return tuple(int(x) for x in str(version).split(".")[:2]) < (3, 9)
    except ValueError:
        return False


def hook_python():
    """How the hook commands start Python: "${MODEL_ROUTER_PYTHON:-python3}" first, `python` as the fallback.
    Returns (lines to print, notes, problems). A first name that exists but fails (the Microsoft Store stub that Windows
    installs as python3.exe) is paid on every hook start before the fallback runs."""
    chosen, src = env_setting(PYTHON_VAR)
    first = chosen or "python3"
    label = first + (f" ({PYTHON_VAR} from the {src})" if chosen else "")
    lines, notes, problems = [], [], []
    exe, version, ms, detail = interpreter_probe(first)
    working_ms, working_version = None, version
    if version:
        lines.append(f"hook python    : {label} -> {exe} ({version}, {ms:.0f} ms to start)")
        working_ms = ms
    else:
        lines.append(f"hook python    : {label} -> {detail}" + (f" ({exe}, {ms:.0f} ms)" if exe else ""))
        if first != "python":
            fexe, fversion, fms, fdetail = interpreter_probe("python")
            if fversion:
                lines.append(f"                 the hooks fall back to python -> {fexe} ({fversion}, {fms:.0f} ms to start)")
                working_ms, working_version = fms, fversion
                if exe:
                    notes.append(f"every hook start first pays the failed `{first}` attempt ({ms:.0f} ms); `models.py python auto` points the hooks at python")
            else:
                lines.append(f"                 fallback python -> {fdetail}")
        if working_ms is None:
            problems.append(f"neither `{first}` nor `python` runs from PATH; no hook can start, so nothing is injected or routed")
    if working_version and too_old(working_version):
        problems.append(f"the hooks start Python {working_version}, and they need 3.9+; `models.py python <command or path>` names another interpreter")
    if working_ms is not None and working_ms > SLOW_START_MS:
        notes.append(f"starting Python takes about {working_ms:.0f} ms here; a session start runs two hooks, each prompt four, each Bash call one, "
                     "each agent launch three, each tool batch one")
    return lines, notes, problems


def cmd_python(args):
    if len(args) != 1 or not args[0].strip():
        print("usage: models.py python auto|default|<command or path>   (no arguments after the command)", file=sys.stderr)
        return 2
    want = args[0].strip()
    if want == "default":
        return write_settings_env(PYTHON_VAR, None)
    if want == "auto":
        for name in ("python3", "python"):
            exe, version, ms, detail = interpreter_probe(name)
            print(f"{name:8}: {f'{exe} ({version}, {ms:.0f} ms to start)' if version else detail}" + ("  -- too old, the hooks need 3.9+" if version and too_old(version) else ""))
            if version and not too_old(version):
                return write_settings_env(PYTHON_VAR, None if name == "python3" else name)
        print("neither python3 nor python runs Python 3.9+ from PATH; install it or name an interpreter: models.py python <path>", file=sys.stderr)
        return 1
    exe, version, ms, detail = interpreter_probe(want)
    if not version:
        print(f"{want}: {detail}; not written", file=sys.stderr)
        return 1
    if too_old(version):
        print(f"{want} is Python {version}; the hooks need 3.9+; not written", file=sys.stderr)
        return 1
    print(f"{want}: {exe} ({version}, {ms:.0f} ms to start)")
    return write_settings_env(PYTHON_VAR, want)


# --- share: one file of diagnostics -----------------------------------------------------------

SECRET_PATTERNS = (
    # known token prefixes; short minimums, because a prompt excerpt is cut at 80 characters and may hold only the start of one
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|glpat-[A-Za-z0-9_-]{15,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*){0,2}"), "[REDACTED]"),                    # a JWT, whole or cut short
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/-]{16,}=*"), r"\1 [REDACTED]"),
    # NAME=value and "name": "value" where the name ends in a secret word: DB_PASSWORD=, authToken:, "apiKey": "...". No \b before
    # the word, since "_" is a word character; the value runs to the closing quote, or to the next blank or table pipe.
    (re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret)(?![A-Za-z0-9])([\"']?\s*[=:]\s*)(\"[^\"\n]*\"|'[^'\n]*'|(?!\[)[^\s|]+)"), r"\1\2[REDACTED]"),
    (re.compile(r"(://)[^/\s@]*:[^/\s@]*@"), r"\1[REDACTED]@"),                                        # user:password@ in a URL, either part empty
)
URL_PATTERN = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.)[^\s|)>\]\"']+")                        # any scheme, any case
SHELL_REFUSED = "Bash-granting evaluation cannot run here"  # how `claude plugin eval` ends its refusal of --allow-tools Bash


def write_private(path, text):
    """Write a file only its owner can read (mode 0600 where the platform has modes). The text goes to a sibling first and
    replaces the target in one step, so a failed write never leaves an emptied bundle behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as f:   # a lone surrogate from a file name must not stop the write
            f.write(text)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def redact(text):
    """(text with token-, key- and password-looking values replaced, number of replacements)."""
    total = 0
    for pattern, replacement in SECRET_PATTERNS:
        text, n = pattern.subn(replacement, text)
        total += n
    return text, total


def run_capture(argv, env=None, cwd=None, timeout=600):
    """(output, exit code) of a command, stderr appended when there is any; a one-line note and None when it could not run."""
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"(could not run {argv[0]}: {exc})\n", None
    return (proc.stdout or "") + ("\n[stderr]\n" + proc.stderr if (proc.stderr or "").strip() else ""), proc.returncode


def share_config_dirs(named):
    """The config directories to report: the ones named, else the current one plus every ~/.claude* folder that holds transcripts."""
    if named:
        return [Path(os.path.abspath(Path(a).expanduser())) for a in named]
    found = [Path(os.path.abspath(config_dir()))]
    try:
        candidates = sorted(Path.home().glob(".claude*"))
    except OSError:
        candidates = []
    for p in candidates:
        try:
            if p.is_dir() and (p / "projects").is_dir() and all(p.resolve() != f.resolve() for f in found):
                found.append(p)
        except OSError:
            continue
    return found


def is_link(entry):
    """A symlink, or a Windows directory junction, which DirEntry.is_symlink() does not report (os.path.isjunction is 3.12+)."""
    if entry.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        return getattr(os.lstat(entry.path), "st_reparse_tag", 0) == 0xA0000003      # IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def dangling_links(home, depth=3, budget=15.0):
    """(links whose target is missing, True when the time budget cut the walk). Looks at the entries of `home` itself and, down to
    `depth`, inside its dot-folders: that is where the credential pointer files live (.aws, .config/gcloud, .kube, .docker), and it
    keeps the walk out of Documents, Pictures and the like. `claude plugin eval` refuses the shell grant when such a file is a
    dangling link."""
    out, deadline, cut = [], time.monotonic() + budget, False

    def walk(folder, level):
        nonlocal cut
        if time.monotonic() > deadline:
            cut = True
            return
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            try:
                if is_link(entry):
                    if not os.path.exists(entry.path):
                        out.append(entry.path)
                elif level < depth and entry.is_dir(follow_symlinks=False) and (level > 1 or entry.name.startswith(".")):
                    walk(entry.path, level + 1)
            except OSError:
                continue

    walk(str(home), 1)
    return out, cut


def trace_lines(evidence):
    """The assistant's text and tool calls from a grader's trace evidence (stream-json lines); "(agent)" marks a launched agent's records."""
    out = []
    for line in (evidence or "").split("\n"):
        line = line.strip()
        if not line.startswith("{"):
            if "elided" in line:
                out.append("      " + line)
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        who = " (agent)" if rec.get("parent_tool_use_id") else ""
        content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                out.append(f"      TEXT{who}: " + " ".join(str(block.get("text") or "").split())[:300])
            elif block.get("type") == "tool_use":
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                keep = {k: str(v)[:160] for k, v in inp.items() if k in ("subagent_type", "model", "description", "command", "file_path", "pattern", "run_in_background")}
                out.append(f"      TOOL{who} {block.get('name')}: {json.dumps(keep, ensure_ascii=False)}")
    return out


def eval_summary(path):
    """Per case: verdict, score, turns, cost and every grader with its explanation; for a failed case, what the session said and called."""
    data = load_json(path, None)
    if not isinstance(data, dict):
        return f"(could not read {path})\n"
    agg = data.get("aggregates") if isinstance(data.get("aggregates"), dict) else {}

    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    out = [f"claude {data.get('claudeVersion')}, {data.get('durationSeconds')}s, cost ${number(data.get('costUsd')):.2f}, partial={data.get('partial')}",
           f"cases passed {agg.get('casesPassed')}/{agg.get('casesTotal')}, overall score {number(agg.get('overallScore')):.2f}", ""]
    for case in data.get("cases") if isinstance(data.get("cases"), list) else []:
        arms = case.get("arms") if isinstance(case, dict) else None
        for arm, runs in (arms.items() if isinstance(arms, dict) else ()):
            for run in runs if isinstance(runs, list) else []:
                if not isinstance(run, dict):
                    continue
                out.append(f"== {case.get('name')} [{arm}] {'PASS' if run.get('passed') else 'FAIL'} score {number(run.get('score')):.2f} turns {run.get('turns')} cost ${number(run.get('costUsd')):.3f}"
                           + (f"  ERROR: {str(run.get('error'))[:200]}" if run.get("error") else ""))
                evidence = None
                for grader in run.get("graders") if isinstance(run.get("graders"), list) else []:
                    if isinstance(grader, dict):
                        out.append(f"   {'PASS' if grader.get('passed') else 'FAIL'} {grader.get('name')}: {str(grader.get('explanation') or '')[:140]}")
                        evidence = grader.get("evidence") or evidence
                if not run.get("passed"):
                    out.extend(trace_lines(evidence) or ["      (no trace here: only a judge grader carries one; the runner's JSON has the full run)"])
    return "\n".join(out) + "\n"


def no_case_ran(result_text):
    """True when an eval result holds no run that reached the model: no JSON, no cases, or every run at 0 turns and no cost."""
    try:
        data = json.loads(result_text)
    except ValueError:
        return True
    for case in data.get("cases") if isinstance(data, dict) and isinstance(data.get("cases"), list) else []:
        arms = case.get("arms") if isinstance(case, dict) else None
        for runs in (arms.values() if isinstance(arms, dict) else ()):
            for run in runs if isinstance(runs, list) else []:
                if isinstance(run, dict) and (run.get("turns") or run.get("costUsd")):
                    return False
    return True


def cmd_share(args):
    """Write one text file with what whoever tunes the router needs, and nothing a transcript or a settings file would leak."""
    usage = "usage: models.py share [--out FILE] [--eval [--no-shell]] [--misses N] [CONFIG_DIR ...]"
    out_path, run_eval, shell, misses, named = None, False, True, "10", []
    rest = iter(args)
    for a in rest:
        if a == "--out" or a.startswith("--out="):
            out_path = a.split("=", 1)[1] if "=" in a else next(rest, "")
            if not out_path:
                print(usage, file=sys.stderr)
                return 2
        elif a == "--misses" or a.startswith("--misses="):
            misses = a.split("=", 1)[1] if "=" in a else next(rest, "")
            if not misses.isdigit():
                print(usage, file=sys.stderr)
                return 2
        elif a == "--eval":
            run_eval = True
        elif a == "--no-shell":
            shell = False
        elif a.startswith("-"):
            print(usage, file=sys.stderr)
            return 2
        else:
            named.append(a)
    host = re.sub(r"[^A-Za-z0-9._-]", "_", socket.gethostname() or "host")
    root = plugin_root()
    out_file = Path(os.path.abspath(Path(out_path).expanduser())) if out_path else Path.home() / f"router-share-{host}.txt"
    try:                                    # before anything is collected, and before --eval spends usage
        if out_file.is_dir():
            raise IsADirectoryError(f"{out_file} is a directory")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        probe = out_file.with_name(f"{out_file.name}.probe-{os.getpid()}")
        os.close(os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.unlink(str(probe))
    except OSError as exc:
        print(f"cannot write {out_file}: {exc}", file=sys.stderr)
        return 1
    configs = share_config_dirs(named)
    child_env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    # Inside a session the current config's settings env is already exported; drop it, so each config directory is described by
    # its own settings files and not by this session's (the same scrub `check` does).
    report_env = {k: v for k, v in child_env.items() if not (in_session() and session_var(k))}
    sections, urls = [], 0

    def add(title, body, strip_urls=False):
        nonlocal urls
        if strip_urls:
            body, n = URL_PATTERN.subn("[URL]", body)
            urls += n
        sections.append((title, body.rstrip("\n") + "\n"))

    exe, version = claude_version()
    commit, code = run_capture(["git", "-C", str(root), "log", "--oneline", "-1"], timeout=20) if (root / ".git").exists() else ("", 1)   # git would walk up to an enclosing repository
    manifest = load_json(root / ".claude-plugin" / "plugin.json", {})
    add("environment", "\n".join([
        f"host        : {host}",
        f"platform    : {platform.platform()}",
        f"python      : {sys.version.split()[0]} ({sys.executable})",
        f"claude      : {f'{exe} -- {version}' if exe else 'not found on PATH'}",
        f"plugin      : model-router {manifest.get('version') if isinstance(manifest, dict) else None} at {root}",
        f"commit      : {commit.strip().splitlines()[0] if code == 0 and commit.strip() else '(not a git checkout)'}",
        f"config dirs : {', '.join(str(c) for c in configs)}",
    ]))
    with tempfile.TemporaryDirectory() as empty:   # an empty cwd, so no project settings file colours the report
        for cfg in configs:
            env = {**report_env, "CLAUDE_CONFIG_DIR": str(cfg)}
            for sub in ("doctor", "show"):
                body, _ = run_capture([sys.executable, str(Path(__file__).resolve()), sub], env=env, cwd=empty, timeout=180)
                add(f"models.py {sub}  (CLAUDE_CONFIG_DIR={cfg})", body)
            for tool, extra in (("session_report.py", []), ("before_after.py", ["--misses", misses])):
                script = root / "tools" / tool
                body = run_capture([sys.executable, str(script), *extra, str(cfg)], env=child_env, cwd=empty, timeout=900)[0] if script.is_file() else f"(not found: {script})\n"
                add(" ".join([tool, *extra, str(cfg)]), body, strip_urls=True)
            feedback = cfg / "model-router" / "routing-feedback.md"
            try:
                body = feedback.read_text(encoding="utf-8", errors="replace") if feedback.is_file() else "(not created yet)\n"
            except OSError as exc:
                body = f"(could not read: {exc})\n"
            add(f"routing-feedback.md  ({feedback})", body, strip_urls=True)
    links, cut = dangling_links(Path.home())
    add("dangling symlinks in the home directory and its dot-folders, depth 3  (one of these on a credential file makes `claude plugin eval` refuse the shell grant)",
        ("\n".join(links) or "(none)") + ("\n(stopped after 15 seconds; the list may be incomplete)" if cut else ""))
    kept_json = None
    if run_eval:
        claude = shutil.which("claude")
        json_path = out_file.with_name(f"router-evals-{host}.json")
        if not claude:
            body = "eval: not run (`claude` not found on PATH)\n"
        else:
            base = [claude, "plugin", "eval", ".", "--trust-plugin", "--scaffold", "--ablation", "none", "--runs", "1", "--max-cost-usd", "5",
                    "--threshold", "0.8", "--no-publish", "--json", str(json_path)]
            eval_env = {k: v for k, v in child_env.items() if k != "CLAUDECODE"}
            body = ""
            # Ask for the shell first: with it the operators really run their commands, inside the runner's sandbox. The runner
            # refuses the grant before any case runs (no cost) when it cannot confine the shell: a credential pointer file it cannot
            # follow, no sandbox backend on this machine. Then run without it, which still grades every routing decision. The
            # refusal has several wordings, so it is recognised by its outcome: a failed run in which no case reached the model.
            for grant in ((True, False) if shell else (False,)):
                cmd = base + (["--allow-tools", "Bash"] if grant else [])
                try:
                    json_path.unlink()          # never summarise an earlier run's file
                except OSError:
                    pass
                print(f"running the eval suite (about $2.50 to $5 of usage, 10 to 20 minutes): {' '.join(cmd)}", flush=True)
                console, code = run_capture(cmd, env=eval_env, cwd=str(root), timeout=3600)
                try:
                    result_text = json_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    result_text = ""
                body += f"$ {' '.join(cmd)}\n(exit {code}; shell {'granted' if grant else 'not granted'})\n{console}\n"
                if grant and no_case_ran(result_text) and (code != 0 or SHELL_REFUSED in console + result_text):
                    body += "(no case ran with the shell grant, at no cost: the runner refused it or could not start; running again without it)\n\n"
                    continue
                if result_text:
                    try:
                        os.chmod(str(json_path), 0o600)     # full traces, not redacted: owner-only like the bundle
                    except OSError:
                        pass
                    kept_json = json_path
                    body += eval_summary(json_path)
                else:
                    body += "(no JSON was written)\n"
                break
        add("claude plugin eval", body)
    else:
        add("claude plugin eval", "eval: not run (add --eval; it spends about $2.50 to $5 of usage and takes 10 to 20 minutes)\n")
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    text = (f"model-router diagnostics for {host}\ncollected {stamp} by `models.py share`\n"
            "Holds versions, doctor and show per config directory, usage aggregates, the costliest prompts that ran 3+ commands in the main\n"
            "session (the first 80 characters of real prompts), the correction rows, dangling symlinks and, when asked for, an eval run.\n"
            "Holds no transcript, no settings file and no saved agent report.\n"
            + "".join(f"\n===== {title} =====\n{body}" for title, body in sections))
    text, secrets = redact(text)
    text += f"\n# Secret scan: {secrets} value(s) replaced with [REDACTED]; {urls} URL(s) in prompt excerpts and correction rows replaced with [URL].\n"
    try:
        write_private(out_file, text)
    except (OSError, ValueError) as exc:
        print(f"could not write {out_file}: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {out_file}  ({len(text):,} characters, {len(sections)} sections; {secrets} secret-looking value(s) and {urls} URL(s) replaced)")
    print("It quotes the first 80 characters of your costliest prompts and your correction rows: read it before you send it.")
    if kept_json:
        print(f"The eval runner's raw result stays at {kept_json}: full traces, not redacted, not part of the bundle and not meant to be sent.")
    print(f'To publish it privately, ask a Claude session: "publish {out_file} as a private artifact, one section per ===== heading".')
    return 0


def cmd_doctor(_args):
    """Read-only self-check. It reads the settings files on disk, so it cannot see a --settings file/JSON or a policy layer passed on the command line."""
    problems = []
    root = plugin_root()
    print(f"config dir     : {config_dir()}")
    print(f"python         : {sys.version.split()[0]} ({sys.executable})")
    if sys.version_info < (3, 9):
        problems.append("python is older than 3.9; the hooks need 3.9+")
    hook_lines, hook_notes, hook_problems = hook_python()
    for line in hook_lines:
        print(line)
    for note in hook_notes:
        print(f"note           : {note}")
    problems.extend(hook_problems)
    print(f"plugin root    : {root}  ({'CLAUDE_PLUGIN_ROOT' if os.environ.get('CLAUDE_PLUGIN_ROOT') else 'from this script location'})")
    rules = root / "rules" / "routing.md"
    if rules.is_file():
        print(f"rules file     : {rules} ({len(rules.read_text(encoding='utf-8', errors='replace')):,} chars)")
    else:
        print(f"rules file     : MISSING -- {rules}")
        problems.append("rules/routing.md is missing; nothing is injected into sessions")
    sys.path.insert(0, str(root / "hooks"))
    try:
        import router_context as rc
        cap = getattr(rc, "MAX_CONTEXT_CHARS", None)
        cap_text = f"Claude Code caps a hook's context at 8,000 chars; the hooks keep under {cap:,}" if isinstance(cap, int) else "Claude Code caps a hook's context at 8,000 chars"
        try:
            rules_text = rc.build_rules()
            print(f"injected rules : {len(rules_text):,} chars ({cap_text}" + ("; AT the cap, the tail may be cut" if isinstance(cap, int) and len(rules_text) >= cap else "") + ")")
        except Exception as exc:
            print(f"injected rules : build_rules() failed: {exc}")
            problems.append(f"build_rules() failed: {exc}")
        try:
            print(f"corrections    : {len(rc.build_corrections()):,} chars injected")
        except Exception as exc:
            print(f"corrections    : build_corrections() failed: {exc}")
        feedback = rc.feedback_path()
        rows = len(rc.correction_rows(feedback.read_text(encoding="utf-8", errors="replace"))) if feedback.is_file() else None
        print(f"feedback file  : {feedback} -- {'not created yet' if rows is None else f'{rows} correction row(s)'}")
    except Exception as exc:
        print(f"hooks          : cannot import hooks/router_context.py from {root / 'hooks'}: {exc}")
        problems.append(f"hooks/router_context.py could not be imported ({exc}); the hooks cannot inject the rules")
    print(f"session markers: {count_files(router_dir() / 'sessions')} in {router_dir() / 'sessions'}")
    print(f"reports        : {count_files(router_dir() / 'reports')} in {router_dir() / 'reports'}")
    invalid = invalid_tiers()
    parts = []
    for tier, model in tier_models().items():
        parts.append(f"{tier}={model}" + (f" (stored {invalid[tier]!r} INVALID, default used)" if tier in invalid else ("" if tier in stored_tiers() else " (default)")))
        if tier in invalid:
            problems.append(f"{router_config_path()}: {tier}={invalid[tier]!r} is not one of {', '.join(ALIASES)}; run `set` or `reset`")
    print(f"tier models    : {', '.join(parts)}")
    mapped = [f"{alias} -> {env_setting(var)[0]} ({env_setting(var)[1]})" for alias, var in ALIAS_ENV.items() if effective_env(var)]
    print(f"alias maps     : {'; '.join(mapped) if mapped else 'none'}")
    state, detail = fork_gate()
    print(f"fork gate      : {state}  ({detail})")
    lines, forced = subagent_model_lines()
    print(f"subagent model : {SUBAGENT_VAR}={effective_env(SUBAGENT_VAR) or '(unset)'}, {FORCE_VAR}={effective_env(FORCE_VAR) or '(unset)'}")
    for line in lines:
        print(line)
    for note in filter(None, map(shell_override_note, list(ALIAS_ENV.values()) + [FORK_VAR, SUBAGENT_VAR, FORCE_VAR])):
        print(f"note           : {note}")
    key, enabled, src = plugin_enabled()
    if key:
        print(f"plugin enabled : {key} = {json.dumps(enabled)} ({src})")
        if not enabled:
            problems.append(f"{key} is disabled in {src}; its hooks do not run")
    else:
        from_cache = "/plugins/cache/" in str(root) or "\\plugins\\cache\\" in str(root)
        print(f"plugin enabled : no enabledPlugins entry for model-router@<marketplace> in the settings files"
              + (" -- the plugin root is a marketplace install, so it should have one" if from_cache else " (expected for a --plugin-dir checkout)"))
        if from_cache:
            problems.append("no enabledPlugins entry for model-router@<marketplace> although it is installed from a marketplace; run `/plugin` and enable it")
    if forced:
        problems.append(f"{FORCE_VAR} is set; every subagent runs on that model and tier routing has no effect")
    exe, version = claude_version()
    print(f"claude on PATH : {f'{exe} -- {version}' if exe else 'not found (the `check` command needs it; the hooks do not)'}")
    print("problems: none" if not problems else "problems:")
    for p in problems:
        print(f"  - {p}")
    return 1 if problems else 0


COMMANDS = {"show": cmd_show, "check": cmd_check, "set": cmd_set, "reset": cmd_reset, "map": cmd_map, "unmap": cmd_unmap,
            "forks": cmd_forks, "doctor": cmd_doctor, "python": cmd_python, "share": cmd_share}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]](sys.argv[2:]))
