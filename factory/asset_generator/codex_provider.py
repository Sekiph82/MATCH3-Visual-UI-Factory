"""IMG-V3-02: local Codex CLI image provider adapter (owner ChatGPT session only).

Design boundaries
* Only a locally installed Codex CLI is used, authenticated with the owner's
  ChatGPT session. API-key authentication is REFUSED: there is no paid API
  fallback, no network client and no other provider in this module.
* Missing CLI, missing/unsupported authentication and exhausted quota raise
  typed, non-retryable ``ProviderError`` subclasses so the queue stops safely.
  Any quota/limit/usage-cap wording on stderr or in stdout JSON error events
  halts the run (stderr is captured separately; plain stdout is never
  scanned). Once exec has started, nothing is retryable: unrecognised
  output, a missing result.png or a timeout raise ``ProviderReviewRequiredError``
  (fail closed; the job waits for an owner requeue).
* Sizes outside ``CODEX_NATIVE_SIZES`` are refused before any CLI call.
* The child process environment is an allow-list (OS/runtime plumbing only;
  credential-like names and credentialed proxy URLs dropped), and every
  log line or error excerpt passes through ``redact`` so tokens are never
  written to disk, the queue database or exception messages.
* Nothing here runs at import time. Tests inject a fake ``runner``/``which``;
  the live smoke test (IMG-V3-03) is BLOCKED on the owner's session/quota.

Python 3.11+ standard library only.
"""
from __future__ import annotations

import json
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
# Child environment is an ALLOW-LIST: only OS/runtime plumbing the native CLI
# needs is passed through. Everything else (API keys, tokens, CODEX_HOME,
# base URLs) is dropped. The live smoke test must confirm nothing is missing.
ENV_ALLOWLIST = frozenset(name.upper() for name in (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "USERNAME", "USERDOMAIN", "COMPUTERNAME",
    "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
))
_PROXY_ENV = frozenset(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
# Second layer: even an allow-listed name is dropped if it looks credential-like.
_SECRET_ENV_NAME = re.compile(
    r"(?i)(token|secret|passw|api[_-]?key|credential|auth|(?:^|_)key(?:$|_)|(?:^|_)pat(?:$|_))")
# Assumed native output sizes of the built-in image tool (gpt-image family).
# UNVERIFIED until the live smoke test; other sizes are refused before any call.
CODEX_NATIVE_SIZES = frozenset(((1024, 1024), (1536, 1024), (1024, 1536)))
MAX_EXCERPT = 240
DEFAULT_TIMEOUT_S = 1200

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-~+/=]{8,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)(\"?(?:access|refresh|id)_token\"?\s*[:=]\s*\"?)[^\s\",}]+"),
    re.compile(r"(?i)((?:api[_-]?key|authorization|password|secret)\"?\s*[:=]\s*\"?)[^\s\",}]+"),
)
# Matched against stderr lines and stdout JSON *error* events only (see
# _diagnostic_text), so echoed prompts, item text and usage/token-count events
# are never read as quota. Any quota/limit/usage-cap wording halts the run.
_QUOTA = re.compile(
    r"(?i)(usage[ _-]?(?:limit|cap)|rate[ _-]?limit|quota|insufficient_quota|"
    r"too many requests|\b429\b|limit (?:reached|exceeded|hit)|"
    r"(?:reached|hit|exceeded) (?:your |the )?(?:[\w']+ )?(?:[\w']+ )?limit|"
    r"out of credits|credits? (?:exhausted|depleted|remaining: 0)|plan limit|"
    r"try again (?:in|later|after)|resets? (?:at|in) )")
_AUTH = re.compile(
    r"(?i)(not logged in|login required|please (?:log|sign) ?in|unauthori[sz]ed|"
    r"authentication (?:failed|required)|token (?:expired|invalid))")
_CHATGPT_LOGIN = re.compile(r"(?i)logged in (?:using|with|via) chatgpt")
_APIKEY_LOGIN = re.compile(r"(?i)logged in (?:using|with|via) (?:an )?api[ _-]?key")


def _json_error_events(stdout: str) -> list[str]:
    keep = []
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue  # plain stdout text may be an echoed prompt: never scanned
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        msg = event.get("msg")
        kind = str(event.get("type", ""))
        if isinstance(msg, dict):
            kind += " " + str(msg.get("type", ""))
        if "error" in kind.lower() or "error" in event:
            keep.append(stripped)
    return keep


def _diagnostic_text(stdout: str, stderr: str = "") -> str:
    """Text the CLI emitted as errors: every stderr line plus JSON error events
    on stdout. Plain stdout lines and non-error JSON events (prompt echoes,
    item text, usage/token counts) are never scanned for quota/auth wording."""
    keep = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    keep.extend(_json_error_events(stdout))
    return "\n".join(keep)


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
    """Typed provider failure. ``retryable`` False means: stop the whole run.

    ``attempt_consumed`` is True when the generation command actually ran, so the
    queue charges the attempt even for non-retryable stops (hard call bound).
    ``needs_review`` True parks the job in NEEDS_REVIEW (owner requeue only).
    """
    code = "PROVIDER_ERROR"
    retryable = False
    needs_review = False

    def __init__(self, message: str, *, attempt_consumed: bool = False):
        super().__init__(redact(message))
        self.attempt_consumed = bool(attempt_consumed)


class CliUnavailableError(ProviderError):
    code = "CLI_UNAVAILABLE"


class AuthUnavailableError(ProviderError):
    code = "AUTH_UNAVAILABLE"


class QuotaExhaustedError(ProviderError):
    code = "QUOTA_EXHAUSTED"


class ProviderReviewRequiredError(ProviderError):
    """Exec started but the outcome is unrecognised/ambiguous: stop, never retry."""
    code = "PROVIDER_STOP_REVIEW"
    needs_review = True


class SizeNotNativeError(ProviderError):
    """Requested size is not a native provider size; refused before any call."""
    code = "SIZE_NOT_NATIVE"


class ProviderTransientError(ProviderError):
    code = "PROVIDER_TRANSIENT"
    retryable = True


class ProviderOutputError(ProviderError):
    code = "PROVIDER_OUTPUT_INVALID"
    retryable = True


@dataclass(frozen=True)
class RunResult:
    returncode: int
    output: str          # stdout (the `--json` event stream)
    stderr: str = ""     # captured separately; the CLI's error channel


Runner = Callable[[Sequence[str], Optional[bytes], dict, int], RunResult]
Which = Callable[[str], Optional[str]]


def _default_runner(args: Sequence[str], stdin: Optional[bytes], env: dict,
                    timeout: int) -> RunResult:
    try:
        proc = subprocess.run(list(args), input=stdin, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise ProviderTransientError("Codex CLI timed out after %ss" % timeout) from None
    except FileNotFoundError:
        raise CliUnavailableError("Codex CLI executable could not be launched") from None
    except OSError as exc:
        raise CliUnavailableError("Codex CLI launch failed: " + exc.__class__.__name__) from None
    return RunResult(proc.returncode, proc.stdout.decode("utf-8", errors="replace"),
                     (proc.stderr or b"").decode("utf-8", errors="replace"))


def sanitized_env(base: Optional[dict] = None) -> dict:
    """Allow-list the child environment; drop credential-like names and proxy
    URLs that embed credentials."""
    source = dict(os.environ if base is None else base)
    env = {}
    for key, value in source.items():
        upper = key.upper()
        if upper not in ENV_ALLOWLIST or _SECRET_ENV_NAME.search(key):
            continue
        if upper in _PROXY_ENV and "@" in str(value):
            continue
        env[key] = value
    return env


class CodexCliProvider:
    """Adapter around the owner's local Codex CLI. Never billable by design."""
    provider_id = "codex_cli_chatgpt"
    supports_ai_generation = True
    requires_credentials = False  # uses the owner's existing local login only
    billable = False
    native_sizes = CODEX_NATIVE_SIZES
    # Never set test_only_auto_retry here: any failed real run already spent quota.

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
        text = (result.output or "") + "\n" + (result.stderr or "")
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
    def _classify_failure(self, result: RunResult, why: str) -> ProviderError:
        """Exec started and did not deliver a PNG. Never returns a retryable error:
        quota/auth halt the run; anything unrecognised fails closed for review."""
        diagnostic = _diagnostic_text(result.output or "", result.stderr or "")
        if _QUOTA.search(diagnostic):
            return QuotaExhaustedError("Codex usage/quota/limit reached: " + _excerpt(diagnostic),
                                       attempt_consumed=True)
        if _AUTH.search(diagnostic):
            return AuthUnavailableError("Codex authentication failed: " + _excerpt(diagnostic),
                                        attempt_consumed=True)
        return ProviderReviewRequiredError(
            "%s (exit %d); unrecognised output, owner review required: %s"
            % (why, result.returncode, _excerpt(diagnostic)), attempt_consumed=True)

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
        size = (request.width, request.height)
        if size not in self.native_sizes:
            raise SizeNotNativeError("requested %dx%d is not a native size %s; resizing is an "
                                     "owner decision" % (size[0], size[1], sorted(self.native_sizes)))
        if not self._preflight_ok:
            self.preflight()
        cli = self.resolve_cli()
        with tempfile.TemporaryDirectory(prefix="vuf-imagegen-") as work:
            args = cli + [
                "-c", 'model_provider="openai"', "-c", 'web_search="disabled"',
                "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "workspace-write", "--json", "-C", work, "-",
            ]
            try:
                result = self._run(args, self.build_prompt(request).encode("utf-8"))
            except CliUnavailableError:
                raise  # launch failure: Codex never ran, attempt not consumed
            except ProviderError as exc:
                # Timeout after launch: ambiguous work, fail closed for review.
                raise ProviderReviewRequiredError(
                    "Codex exec did not finish: " + str(exc), attempt_consumed=True) from None
            self._write_log(request_hash, "[stdout]\n" + (result.output or "")
                            + "\n[stderr]\n" + (result.stderr or ""))
            produced = Path(work) / "result.png"
            if result.returncode != 0:
                raise self._classify_failure(result, "Codex exec failed")
            if not produced.is_file() or produced.is_symlink():
                raise self._classify_failure(result, "Codex finished without result.png")
            return produced.read_bytes()
