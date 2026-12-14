"""IMG-V3-02: local Codex CLI image provider adapter (owner ChatGPT session only).

Design boundaries
* Only a locally installed Codex CLI is used, authenticated with the owner's
  ChatGPT session. API-key authentication is REFUSED: there is no paid API
  fallback, no network client and no other provider in this module.
* Missing CLI, missing/unsupported authentication and exhausted quota raise
  typed, non-retryable ``ProviderError`` subclasses so the queue stops safely.
* The child process environment is stripped of API keys/base URLs, and every
  log line or error excerpt passes through ``redact`` so tokens are never
  written to disk, the queue database or exception messages.
* Nothing here runs at import time. Tests inject a fake ``runner``/``which``;
  the live smoke test (IMG-V3-03) is BLOCKED on the owner's session/quota.

Python 3.11+ standard library only.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

# Preferred: the owner-named global `codex-imagegen` CLI; fallback: native `codex`.
CLI_CANDIDATES = ("codex-imagegen", "codex-imagegen.exe", "codex.exe", "codex")
SHIM_SUFFIXES = frozenset((".cmd", ".bat", ".ps1"))
STRIPPED_ENV = frozenset((
    "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
    "OPENAI_ORG_ID", "OPENAI_ORGANIZATION", "OPENAI_PROJECT_ID", "CODEX_HOME",
    "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT",
))
MAX_EXCERPT = 240
DEFAULT_TIMEOUT_S = 1200

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-~+/=]{8,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)(\"?(?:access|refresh|id)_token\"?\s*[:=]\s*\"?)[^\s\",}]+"),
    re.compile(r"(?i)((?:api[_-]?key|authorization|password|secret)\"?\s*[:=]\s*\"?)[^\s\",}]+"),
)
_QUOTA = re.compile(
    r"(?i)(usage limit|rate[ _-]?limit(?:ed| reached| exceeded)|insufficient_quota|"
    r"quota (?:exceeded|exhausted|reached)|too many requests|\b429\b|limit reached)")
_AUTH = re.compile(
    r"(?i)(not logged in|login required|please (?:log|sign) ?in|unauthori[sz]ed|"
    r"\b401\b|authentication (?:failed|required)|token (?:expired|invalid))")
_CHATGPT_LOGIN = re.compile(r"(?i)logged in (?:using|with|via) chatgpt")
_APIKEY_LOGIN = re.compile(r"(?i)logged in (?:using|with|via) (?:an )?api[ _-]?key")


def redact(text: str) -> str:
    """Remove token-like material. Applied to every log line and error excerpt."""
    if not isinstance(text, str):
        text = str(text)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(lambda m: m.group(1) + "[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    return text


def _excerpt(text: str) -> str:
    clean = redact(text or "").strip().replace("\r", " ").replace("\n", " ")
    return clean[-MAX_EXCERPT:]


class ProviderError(RuntimeError):
    """Typed provider failure. ``retryable`` False means: stop the whole run."""
    code = "PROVIDER_ERROR"
    retryable = False

    def __init__(self, message: str):
        super().__init__(redact(message))


class CliUnavailableError(ProviderError):
    code = "CLI_UNAVAILABLE"


class AuthUnavailableError(ProviderError):
    code = "AUTH_UNAVAILABLE"


class QuotaExhaustedError(ProviderError):
    code = "QUOTA_EXHAUSTED"


class ProviderTransientError(ProviderError):
    code = "PROVIDER_TRANSIENT"
    retryable = True


class ProviderOutputError(ProviderError):
    code = "PROVIDER_OUTPUT_INVALID"
    retryable = True


@dataclass(frozen=True)
class RunResult:
    returncode: int
    output: str


Runner = Callable[[Sequence[str], Optional[bytes], dict, int], RunResult]
Which = Callable[[str], Optional[str]]


def _default_runner(args: Sequence[str], stdin: Optional[bytes], env: dict,
                    timeout: int) -> RunResult:
    try:
        proc = subprocess.run(list(args), input=stdin, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        raise ProviderTransientError("Codex CLI timed out after %ss" % timeout) from None
    except FileNotFoundError:
        raise CliUnavailableError("Codex CLI executable could not be launched") from None
    except OSError as exc:
        raise CliUnavailableError("Codex CLI launch failed: " + exc.__class__.__name__) from None
    return RunResult(proc.returncode, proc.stdout.decode("utf-8", errors="replace"))


def sanitized_env(base: Optional[dict] = None) -> dict:
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if key.upper() in STRIPPED_ENV:
            env.pop(key)
    return env


class CodexCliProvider:
    """Adapter around the owner's local Codex CLI. Never billable by design."""
    provider_id = "codex_cli_chatgpt"
    supports_ai_generation = True
    requires_credentials = False  # uses the owner's existing local login only
    billable = False

    def __init__(self, executable: Optional[str] = None, *,
                 runner: Optional[Runner] = None, which: Optional[Which] = None,
                 log_dir: Optional[Path] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                 base_env: Optional[dict] = None):
        self._explicit = executable
        self._runner = runner or _default_runner
        self._which = which or shutil.which
        self._log_dir = Path(log_dir) if log_dir else None
        self._timeout = int(timeout_s)
        self._base_env = base_env
        self._preflight_ok = False

    # -- discovery -------------------------------------------------------
    def resolve_cli(self) -> list[str]:
        candidates = [self._explicit] if self._explicit else list(CLI_CANDIDATES)
        for name in candidates:
            if self._explicit and Path(name).is_file():
                found = name
            else:
                found = self._which(name)
            if not found:
                continue
            if Path(found).suffix.lower() in SHIM_SUFFIXES:
                # Script shims are not launched; the native executable is required.
                continue
            return [str(found)]
        raise CliUnavailableError(
            "local Codex CLI not found on PATH (looked for: %s); live generation BLOCKED"
            % ", ".join(candidates))

    def _run(self, args: Sequence[str], stdin: Optional[bytes] = None) -> RunResult:
        return self._runner(list(args), stdin, sanitized_env(self._base_env), self._timeout)

    # -- preflight -------------------------------------------------------
    def preflight(self) -> dict:
        """Verify CLI + ChatGPT session. Raises typed errors; never prints secrets."""
        cli = self.resolve_cli()
        result = self._run(cli + ["login", "status"])
        text = result.output or ""
        if _APIKEY_LOGIN.search(text):
            raise AuthUnavailableError(
                "Codex is authenticated with an API key; paid API usage is refused. "
                "Owner must log in with ChatGPT")
        if _QUOTA.search(text):
            raise QuotaExhaustedError("Codex reports usage/quota exhaustion")
        if result.returncode != 0 or not _CHATGPT_LOGIN.search(text):
            raise AuthUnavailableError("ChatGPT login for local Codex not verified")
        self._preflight_ok = True
        return {"provider_id": self.provider_id, "cli": Path(cli[0]).name,
                "auth": "CHATGPT_SESSION", "billable": False}

    # -- generation ------------------------------------------------------
    def _classify_failure(self, result: RunResult) -> ProviderError:
        text = result.output or ""
        if _QUOTA.search(text):
            return QuotaExhaustedError("Codex usage/quota exhausted: " + _excerpt(text))
        if _AUTH.search(text):
            return AuthUnavailableError("Codex authentication failed: " + _excerpt(text))
        return ProviderTransientError(
            "Codex exited %d: %s" % (result.returncode, _excerpt(text)))

    def _write_log(self, request_hash: str, text: str) -> None:
        if self._log_dir is None:
            return
        self._log_dir.mkdir(parents=True, exist_ok=True)
        path = self._log_dir / (request_hash[:16] + ".log")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(redact(text))
            handle.write("\n")

    def build_prompt(self, request) -> str:
        return (
            "Use the built-in image generation only; no API, web, alternate provider "
            "or procedural substitute. Save exactly one PNG named result.png in the "
            "current workspace. Target game profile: %s. Asset key: %s. Style version: %s. "
            "Size: %dx%d.%s Brief: %s" % (
                request.profile_id, request.asset_key, request.style_version,
                request.width, request.height,
                " Transparent background required." if request.require_alpha else "",
                request.prompt))

    def generate(self, request, request_hash: str) -> bytes:
        """Run one generation in an isolated temp workspace; return PNG bytes."""
        if not self._preflight_ok:
            self.preflight()
        cli = self.resolve_cli()
        with tempfile.TemporaryDirectory(prefix="vuf-imagegen-") as work:
            args = cli + [
                "-c", 'model_provider="openai"', "-c", 'web_search="disabled"',
                "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "workspace-write", "--json", "-C", work, "-",
            ]
            result = self._run(args, self.build_prompt(request).encode("utf-8"))
            self._write_log(request_hash, result.output or "")
            produced = Path(work) / "result.png"
            if result.returncode != 0:
                raise self._classify_failure(result)
            if not produced.is_file() or produced.is_symlink():
                if _QUOTA.search(result.output or ""):
                    raise QuotaExhaustedError("Codex usage/quota exhausted (no output)")
                raise ProviderOutputError("Codex finished without result.png")
            return produced.read_bytes()
