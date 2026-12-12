"""Calls the subscription CLIs headless. No API keys: they are stripped from the
child environment so `claude` uses the Claude login and `codex` the ChatGPT login.
"""
import json
import os
import subprocess
import tempfile
import time

from . import db, usage

# Removed from every child process, so the CLIs can only use their subscription logins: anything that
# would point them at an API key, another endpoint, or a cloud provider's credentials.
STRIP_ENV = (
    "CODEX_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
    "CLOUDSDK_CONFIG", "CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID", "VERTEX_REGION_CLAUDE_3_5_HAIKU",
)
STRIP_SUFFIXES = ("_API_KEY", "_AUTH_TOKEN", "_BASE_URL")
STRIP_PREFIXES = ("AZURE_", "ANTHROPIC_VERTEX_", "ANTHROPIC_BEDROCK_", "ANTHROPIC_FOUNDRY_", "VERTEX_REGION_")


def stripped(name):
    n = name.upper()
    return n in STRIP_ENV or n.endswith(STRIP_SUFFIXES) or n.startswith(STRIP_PREFIXES)

WORKDIR = os.path.join(db.DATA, "work")


class ProviderError(Exception):
    pass


def _env():
    env = {k: v for k, v in os.environ.items() if not stripped(k)}
    return env


def _run(cmd, prompt, timeout, cancel):
    os.makedirs(WORKDIR, exist_ok=True)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         cwd=WORKDIR, env=_env(), text=True, start_new_session=True)
    try:
        p.stdin.write(prompt)
        p.stdin.close()
    except BrokenPipeError:
        pass
    deadline = time.time() + timeout
    while p.poll() is None:
        if cancel is not None and cancel.is_set():
            p.kill()
            raise ProviderError("cancelled")
        if time.time() > deadline:
            p.kill()
            raise ProviderError(f"timed out after {timeout}s")
        time.sleep(0.25)
    return p.returncode, p.stdout.read(), p.stderr.read()


def call_claude(cfg, prompt, model, cancel):
    cmd = [cfg["claude_bin"], "-p", "--output-format", "json", "--no-session-persistence",
           "--strict-mcp-config", "--setting-sources", "project"]
    if model:
        cmd += ["--model", model]
    cmd += ["--tools", ""]
    rc, out, err = _run(cmd, prompt, int(cfg["provider_timeout_s"]), cancel)
    try:
        data = json.loads(out)
    except ValueError:
        raise ProviderError(f"claude exit {rc}: {(err or out).strip()[-600:]}")
    if rc != 0 or data.get("is_error"):
        raise ProviderError(f"claude exit {rc}: {str(data.get('result') or err).strip()[-600:]}")
    text = (data.get("result") or "").strip()
    if not text:
        raise ProviderError("claude returned an empty answer")
    return text


def call_codex(cfg, prompt, model, cancel):
    os.makedirs(WORKDIR, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix="codex-", suffix=".txt", dir=WORKDIR)
    os.close(fd)
    try:
        # No --ephemeral: the session file carries the rate_limits the usage tracker reads.
        cmd = [cfg["codex_bin"], "exec", "--skip-git-repo-check", "--sandbox", "read-only",
               "--color", "never", "-C", WORKDIR, "-o", out_path]
        if model:
            cmd += ["-m", model]
        cmd += ["-"]
        rc, out, err = _run(cmd, prompt, int(cfg["provider_timeout_s"]), cancel)
        with open(out_path, encoding="utf-8", errors="replace") as f:
            text = f.read().strip()
        if rc != 0 or not text:
            raise ProviderError(f"codex exit {rc}: {(err or out).strip()[-600:]}")
        return text
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass


CALLERS = {"claude": call_claude, "codex": call_codex}


def model_for(name, provider, model):
    model = (model or "").strip()
    if "=" in model:
        for part in model.replace(";", ",").split(","):
            k, _, v = part.partition("=")
            if k.strip() == name:
                return v.strip()
        return ""
    return model if provider == name else ""


def call(provider, prompt, model="", cancel=None):
    """provider: 'claude', 'codex' or 'auto'. Auto tries available subscriptions first, the one with the
    most forecast headroom first, and falls over to the next on any failure. Returns (provider_used, text).
    model: blank = each CLI's default; "claude=opus, codex=gpt-5.5" sets one per provider; a bare name is
    used only when the provider is explicit (with auto it could be the wrong vendor's model)."""
    cfg = db.load_config()
    if provider in CALLERS:
        order = [provider]
    else:
        configured = [p for p in cfg["providers_order"] if p in CALLERS]
        order, _snap = usage.preferred_order(configured)
    errors = []
    for i, name in enumerate(order):
        use_model = model_for(name, provider, model)
        try:
            text = CALLERS[name](cfg, prompt, use_model, cancel)
            usage.record_call(name, True)
            return name, text
        except ProviderError as e:
            if str(e) == "cancelled":
                raise
            usage.record_call(name, False, str(e))
            errors.append(f"{name}: {e}")
        except OSError as e:
            usage.record_call(name, False, str(e))
            errors.append(f"{name}: {e}")
    raise ProviderError(" | ".join(errors) or "no provider configured")
