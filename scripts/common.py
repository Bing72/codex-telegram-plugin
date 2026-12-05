#!/usr/bin/env python3
"""Shared Telegram helpers for the Codex and Hermes integrations.

This module deliberately never calls Telegram getUpdates. The polling host
remains the only long-polling consumer for the configured bot token.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import queue
import re
import secrets
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable


DEFAULT_PLUGIN_CONFIG_DIR = Path.home() / ".config/codex-telegram-plugin"
DEFAULT_SETTINGS_PATH = DEFAULT_PLUGIN_CONFIG_DIR / "config.json"
DEFAULT_PLUGIN_ENV_PATH = DEFAULT_PLUGIN_CONFIG_DIR / ".env"
DEFAULT_DATA_DIR = Path.home() / ".local/share/codex-telegram-plugin"
DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 43991
RETENTION_MS = 7 * 24 * 60 * 60 * 1000
QUESTION_TIMEOUT_SECONDS = 0  # Ordinary questions wait until answered or cancelled.
PERMISSION_TIMEOUT_SECONDS = 570
TERMINAL_EVENT_LIMIT = 6000
REDACTION_MARKER = "[REDACTED]"
SESSION_EMOJIS = (
    "🐙",
    "🦊",
    "🐼",
    "🐸",
    "🦁",
    "🐯",
    "🐨",
    "🐧",
    "🦄",
    "🐳",
    "🦋",
    "🐝",
    "🦉",
    "🦖",
    "🌵",
    "🍀",
    "🌙",
    "⭐",
    "🔥",
    "💧",
    "🍎",
    "🍋",
    "🍇",
    "🍉",
    "🚀",
    "🎯",
    "🎈",
    "🎲",
    "🧩",
    "🎨",
    "🎵",
    "💎",
)

_SECRET_ENV_KEY_RE = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|"
    r"ACCESS[_-]?KEY|AUTHORIZATION)$",
    re.IGNORECASE,
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN(?: [A-Z0-9]+)? PRIVATE KEY-----.*?"
    r"-----END(?: [A-Z0-9]+)? PRIVATE KEY-----",
    re.DOTALL,
)
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
_COMMON_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{16,}"
    r")\b"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{12,})"
)
_QUOTED_NAMED_SECRET_RE = re.compile(
    r"(?i)\b("
    r"(?:api[_-]?key|token|secret|password|passwd|authorization|"
    r"access[_-]?key|private[_-]?key)"
    r"\s*[:=]\s*)([\"'])(.*?)(\2)"
)
_UNQUOTED_NAMED_SECRET_RE = re.compile(
    r"(?i)\b("
    r"(?:api[_-]?key|token|secret|password|passwd|authorization|"
    r"access[_-]?key|private[_-]?key)"
    r"\s*[:=]\s*)([^\s,;&#]+)"
)
_SENSITIVE_URL_PARAM_RE = re.compile(
    r"(?i)([?&](?:access_token|api[_-]?key|token|secret|password|"
    r"signature|sig)=)([^&#\s]+)"
)
_NON_SECRET_PLACEHOLDERS = {
    "",
    "bearer",
    "false",
    "none",
    "null",
    "redacted",
    "[redacted]",
    "<redacted>",
    "not-set",
    "unset",
}


class TelegramBridgeError(RuntimeError):
    """Raised when the local Telegram bridge cannot complete a request."""


class RequestBodyTooLarge(ValueError):
    """Raised when a local HTTP request exceeds its accepted body limit."""


def read_bounded_json_body(handler: BaseHTTPRequestHandler, limit: int = 65536) -> Any:
    """Read exactly one bounded JSON body and reject ambiguous lengths."""
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None:
        raise ValueError("missing Content-Length")
    try:
        length = int(raw_length)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid Content-Length") from exc
    if length < 0:
        raise ValueError("negative Content-Length")
    if length > limit:
        raise RequestBodyTooLarge("request body exceeds limit")
    return json.loads(handler.rfile.read(length).decode("utf-8"))


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    chat_id: int
    allowed_user_ids: tuple[int, ...]
    env_path: Path | None

    @property
    def token_hash(self) -> str:
        return hashlib.sha256(self.bot_token.encode("utf-8")).hexdigest()[:16]


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise TelegramBridgeError(f"Telegram env file not found: {path}") from exc
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def settings_path() -> Path:
    return Path(
        os.environ.get("CODEX_TELEGRAM_CONFIG", str(DEFAULT_SETTINGS_PATH))
    ).expanduser()


def load_runtime_settings() -> dict[str, Any]:
    path = settings_path()
    value = read_json(path, {})
    return value if isinstance(value, dict) else {}


def runtime_mode() -> str:
    settings = load_runtime_settings()
    mode = str(
        os.environ.get("CODEX_TELEGRAM_MODE")
        or settings.get("mode")
        or "standalone"
    ).strip().lower()
    if mode not in {"shared", "standalone"}:
        raise TelegramBridgeError(
            "CODEX_TELEGRAM_MODE must be 'shared' or 'standalone'"
        )
    return mode


def telegram_env_path() -> Path | None:
    settings = load_runtime_settings()
    configured = os.environ.get("CODEX_TELEGRAM_ENV") or settings.get("env_path")
    if isinstance(configured, str) and configured.strip():
        return Path(configured).expanduser()
    if DEFAULT_PLUGIN_ENV_PATH.is_file():
        return DEFAULT_PLUGIN_ENV_PATH
    return None


def terminal_mirror_enabled() -> bool:
    settings = load_runtime_settings()
    configured = os.environ.get("CODEX_TELEGRAM_TERMINAL_MIRROR")
    if configured is None:
        value = settings.get("terminal_mirror", True)
        return value is not False
    return configured.strip().lower() not in {"0", "false", "no", "off"}


def _known_secret_values(extra_secrets: Iterable[str] = ()) -> tuple[str, ...]:
    values: set[str] = set()
    for key, value in os.environ.items():
        if not _SECRET_ENV_KEY_RE.search(key) or len(value) < 6:
            continue
        if value.strip().lower() in _NON_SECRET_PLACEHOLDERS:
            continue
        values.add(value)
    for value in extra_secrets:
        if not isinstance(value, str) or len(value) < 6:
            continue
        if value.strip().lower() in _NON_SECRET_PLACEHOLDERS:
            continue
        values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


def _redact_named_secret(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if match.re is _QUOTED_NAMED_SECRET_RE:
        quote = match.group(2)
        value = match.group(3)
        if value.strip().lower() in _NON_SECRET_PLACEHOLDERS:
            return match.group(0)
        return f"{prefix}{quote}{REDACTION_MARKER}{quote}"
    value = match.group(2)
    if value.strip().lower() in _NON_SECRET_PLACEHOLDERS:
        return match.group(0)
    return f"{prefix}{REDACTION_MARKER}"


def redact_sensitive_text(
    value: Any,
    *,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Mask credentials before text leaves the local process."""

    text = str(value)
    for secret in _known_secret_values(extra_secrets):
        text = text.replace(secret, REDACTION_MARKER)
        escaped = html.escape(secret, quote=False)
        if escaped != secret:
            text = text.replace(escaped, REDACTION_MARKER)
    text = _PRIVATE_KEY_RE.sub(REDACTION_MARKER, text)
    text = _TELEGRAM_TOKEN_RE.sub(REDACTION_MARKER, text)
    text = _COMMON_TOKEN_RE.sub(REDACTION_MARKER, text)
    text = _BEARER_TOKEN_RE.sub(rf"\1{REDACTION_MARKER}", text)
    text = _QUOTED_NAMED_SECRET_RE.sub(_redact_named_secret, text)
    text = _UNQUOTED_NAMED_SECRET_RE.sub(_redact_named_secret, text)
    text = _SENSITIVE_URL_PARAM_RE.sub(rf"\1{REDACTION_MARKER}", text)

    home_paths = {str(Path.home()), os.environ.get("HOME", "")}
    for home_path in sorted(home_paths, key=len, reverse=True):
        if home_path and home_path != "/":
            text = text.replace(home_path, "~")
    hostname = socket.gethostname().strip()
    if len(hostname) >= 3:
        text = re.sub(
            rf"(?<![A-Za-z0-9_.-]){re.escape(hostname)}(?![A-Za-z0-9_.-])",
            "[LOCAL_HOST]",
            text,
            flags=re.IGNORECASE,
        )
    return text


def redact_telegram_markup(
    value: Any,
    *,
    extra_secrets: Iterable[str] = (),
) -> Any:
    """Mask user-visible strings in Telegram reply markup without changing actions."""

    if isinstance(value, list):
        return [
            redact_telegram_markup(item, extra_secrets=extra_secrets)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    redacted: dict[str, Any] = {}
    for key, item in value.items():
        if key in {"text", "input_field_placeholder"} and isinstance(item, str):
            redacted[key] = redact_sensitive_text(
                item,
                extra_secrets=extra_secrets,
            )
        else:
            redacted[key] = redact_telegram_markup(
                item,
                extra_secrets=extra_secrets,
            )
    return redacted


def _terminal_safe(value: Any) -> str:
    text = redact_sensitive_text(value)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "?", text)
    return text[:TERMINAL_EVENT_LIMIT]


def mirror_terminal_event(
    kind: str,
    request_id: str,
    title: str,
    details: Iterable[str] = (),
    *,
    state: str,
    stream: Any | None = None,
) -> bool:
    """Mirror a Telegram request or result to an interactive Codex terminal."""

    if not terminal_mirror_enabled():
        return False
    lines = [
        "",
        (
            f"┌─ Codex Telegram · {_terminal_safe(kind)} · "
            f"{_terminal_safe(request_id)}"
        ),
        f"│ {_terminal_safe(title)}",
    ]
    for detail in details:
        for line in _terminal_safe(detail).splitlines() or [""]:
            lines.append(f"│ {line}")
    lines.extend([f"│ 상태: {_terminal_safe(state)}", "└─", ""])
    payload = "\n".join(lines)

    if stream is not None:
        stream.write(payload)
        stream.flush()
        return True
    if sys.stderr.isatty():
        sys.stderr.write(payload)
        sys.stderr.flush()
        return True
    flags = os.O_WRONLY | os.O_NONBLOCK
    if hasattr(os, "O_NOCTTY"):
        flags |= os.O_NOCTTY
    try:
        fd = os.open("/dev/tty", flags)
    except OSError:
        return False
    try:
        os.write(fd, payload.encode("utf-8", errors="replace"))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def load_telegram_config(env_path: Path | None = None) -> TelegramConfig:
    path = env_path.expanduser() if env_path is not None else telegram_env_path()
    if path is not None and path.is_file() and os.name != "nt":
        metadata = path.stat()
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            raise TelegramBridgeError(
                "Telegram credential file must not be group/world accessible: "
                f"{redact_sensitive_text(path)}"
            )
        if hasattr(os, "geteuid") and metadata.st_uid != os.geteuid():
            raise TelegramBridgeError(
                "Telegram credential file must be owned by the current user: "
                f"{redact_sensitive_text(path)}"
            )
    values = load_dotenv(path) if path is not None and path.is_file() else {}
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or values.get("TELEGRAM_BOT_TOKEN")
    raw_chat_id = os.environ.get("TELEGRAM_CHAT_ID") or values.get("TELEGRAM_CHAT_ID")
    raw_allowed = (
        os.environ.get("TELEGRAM_ALLOWED_USER_IDS")
        or values.get("TELEGRAM_ALLOWED_USER_IDS")
        or ""
    )
    if not token:
        if path is not None and not path.is_file():
            raise TelegramBridgeError(
                f"Telegram env file not found: {redact_sensitive_text(path)}; "
                "restore the credential reference or rerun scripts/setup.py with --env-file"
            )
        raise TelegramBridgeError("TELEGRAM_BOT_TOKEN is not configured")
    if not raw_chat_id:
        raise TelegramBridgeError("TELEGRAM_CHAT_ID is not configured")
    try:
        chat_id = int(raw_chat_id)
        allowed = tuple(int(item.strip()) for item in raw_allowed.split(",") if item.strip())
    except ValueError as exc:
        raise TelegramBridgeError("Telegram chat/user IDs must be integers") from exc
    if not allowed:
        raise TelegramBridgeError("TELEGRAM_ALLOWED_USER_IDS must not be empty")
    if chat_id not in allowed:
        # Private chats normally use the user id as chat id. This prevents
        # accidentally targeting a different room than the authorized user.
        raise TelegramBridgeError(
            "TELEGRAM_CHAT_ID is not present in TELEGRAM_ALLOWED_USER_IDS"
        )
    return TelegramConfig(token, chat_id, allowed, path)


def data_dir() -> Path:
    path = Path(
        os.environ.get("CODEX_TELEGRAM_DATA_DIR")
        or os.environ.get("PLUGIN_DATA")
        or DEFAULT_DATA_DIR
    ).expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def atomic_write_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def read_pending_json(path: Path) -> dict[str, Any] | None:
    value = read_json(path)
    if not isinstance(value, dict):
        try:
            path.unlink()
        except OSError:
            pass
        return None
    expires_at = value.get("expiresAt")
    # Unlimited questions belong to a live waiter, not the retention sweeper.
    # Avoid heartbeat writes, which could overwrite a concurrently submitted reply.
    if type(expires_at) is int and expires_at == 0 and isinstance(value.get("questions"), list):
        owner_pid = value.get("ownerPID")
        if type(owner_pid) is int and owner_pid > 0:
            try:
                os.kill(owner_pid, 0)
            except OSError:
                pass
            else:
                return value
    if type(expires_at) is not int or expires_at <= int(time.time() * 1000):
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return value


def cleanup_expired_pending(root: Path) -> None:
    if not root.is_dir():
        return
    for path in root.glob("*.json"):
        read_pending_json(path)


def _telegram_api(
    config: TelegramConfig,
    method: str,
    payload: dict[str, Any],
    timeout: float = 20.0,
) -> Any:
    body = urllib.parse.urlencode(
        {
            key: json.dumps(value, ensure_ascii=False)
            if isinstance(value, (dict, list))
            else str(value)
            for key, value in payload.items()
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{config.bot_token}/{method}",
        data=body,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            decoded = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        safe_error = redact_sensitive_text(exc, extra_secrets=(config.bot_token,))
        raise TelegramBridgeError(f"Telegram {method} failed: {safe_error}") from exc
    if not decoded.get("ok"):
        description = redact_sensitive_text(
            decoded.get("description", "unknown"),
            extra_secrets=(config.bot_token,),
        )
        raise TelegramBridgeError(
            f"Telegram {method} rejected the request: {description}"
        )
    return decoded.get("result")


def send_message(
    config: TelegramConfig,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = None,
    silent: bool = False,
) -> int:
    secrets_to_mask = (config.bot_token,)
    safe_markup = (
        redact_telegram_markup(
            reply_markup,
            extra_secrets=secrets_to_mask,
        )
        if reply_markup is not None
        else None
    )
    return _send_prepared_message(
        config,
        redact_sensitive_text(text, extra_secrets=secrets_to_mask),
        reply_markup=safe_markup,
        parse_mode=parse_mode,
        silent=silent,
    )


def _send_prepared_message(
    config: TelegramConfig,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = None,
    silent: bool = False,
) -> int:
    """Send text that has already passed the raw-data redaction boundary."""

    payload: dict[str, Any] = {"chat_id": config.chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if silent:
        payload["disable_notification"] = True
    result = _telegram_api(config, "sendMessage", payload)
    if not isinstance(result, dict):
        raise TelegramBridgeError("Telegram sendMessage response is not an object")
    message_id = result.get("message_id")
    if not isinstance(message_id, int):
        raise TelegramBridgeError("Telegram sendMessage response has no message_id")
    return message_id


_TELEGRAM_HTML_TOKEN_RE = re.compile(
    r"(<[^>]+>|&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z]+);)"
)
_TELEGRAM_HTML_TAG_RE = re.compile(
    r"^<\s*(/?)\s*([A-Za-z][A-Za-z0-9-]*)(?:\s[^>]*)?>$"
)
_MARKDOWN_ESCAPABLE = frozenset(r"\`*_{}[]()#+-.!|>~")


def _find_unescaped(text: str, needle: str, start: int) -> int:
    offset = start
    while True:
        offset = text.find(needle, offset)
        if offset < 0:
            return -1
        backslashes = 0
        cursor = offset - 1
        while cursor >= 0 and text[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 0:
            return offset
        offset += len(needle)


def _parse_markdown_link(text: str, start: int) -> tuple[str, str, int] | None:
    label_end = _find_unescaped(text, "](", start + 1)
    if label_end < 0:
        return None
    cursor = label_end + 2
    depth = 1
    while cursor < len(text):
        character = text[cursor]
        if character == "\\" and cursor + 1 < len(text):
            cursor += 2
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                target = text[label_end + 2 : cursor]
                if (
                    re.match(r"^https?://", target, re.IGNORECASE)
                    and not re.search(r"[\s<>]", target)
                ):
                    return text[start + 1 : label_end], target, cursor + 1
                return None
        cursor += 1
    return None


def _format_markdown_inline(
    text: str,
    *,
    allow_code: bool = True,
    disabled_tags: frozenset[str] = frozenset(),
) -> str:
    rendered: list[str] = []
    cursor = 0
    while cursor < len(text):
        character = text[cursor]
        if (
            character == "\\"
            and cursor + 1 < len(text)
            and text[cursor + 1] in _MARKDOWN_ESCAPABLE
        ):
            rendered.append(html.escape(text[cursor + 1], quote=False))
            cursor += 2
            continue

        if character == "`":
            marker_end = cursor + 1
            while marker_end < len(text) and text[marker_end] == "`":
                marker_end += 1
            marker = text[cursor:marker_end]
            closing = _find_unescaped(text, marker, marker_end)
            if closing >= marker_end:
                code = text[marker_end:closing]
                escaped_code = html.escape(code, quote=False)
                rendered.append(
                    f"<code>{escaped_code}</code>" if allow_code else escaped_code
                )
                cursor = closing + len(marker)
                continue

        if character == "[" and "a" not in disabled_tags:
            link = _parse_markdown_link(text, cursor)
            if link is not None:
                label, target, cursor = link
                safe_label = _format_markdown_inline(
                    label,
                    allow_code=False,
                    disabled_tags=disabled_tags | {"a"},
                )
                rendered.append(
                    f'<a href="{html.escape(target, quote=True)}">{safe_label}</a>'
                )
                continue

        delimiter = ""
        tag = ""
        if text.startswith("**", cursor) or text.startswith("__", cursor):
            delimiter, tag = text[cursor : cursor + 2], "b"
        elif text.startswith("~~", cursor):
            delimiter, tag = "~~", "s"
        elif character == "*":
            delimiter, tag = "*", "i"
        elif character == "_" and (
            cursor == 0 or not (text[cursor - 1].isalnum() or text[cursor - 1] == "_")
        ):
            delimiter, tag = "_", "i"

        if delimiter and tag not in disabled_tags:
            content_start = cursor + len(delimiter)
            if content_start < len(text) and not text[content_start].isspace():
                closing = _find_unescaped(text, delimiter, content_start)
                while closing >= 0 and (
                    closing == content_start
                    or text[closing - 1].isspace()
                    or (
                        delimiter == "_"
                        and closing + 1 < len(text)
                        and (text[closing + 1].isalnum() or text[closing + 1] == "_")
                    )
                ):
                    closing = _find_unescaped(text, delimiter, closing + len(delimiter))
                if closing >= 0:
                    content = text[content_start:closing]
                    safe_content = _format_markdown_inline(
                        content,
                        allow_code=False,
                        disabled_tags=disabled_tags | {tag},
                    )
                    rendered.append(f"<{tag}>{safe_content}</{tag}>")
                    cursor = closing + len(delimiter)
                    continue

        rendered.append(html.escape(character, quote=False))
        cursor += 1
    return "".join(rendered)


def _is_markdown_table_separator(line: str) -> bool:
    stripped = line.strip().strip("|")
    if "|" not in line:
        return False
    cells = [cell.strip() for cell in stripped.split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def format_codex_markdown_for_telegram(text: str) -> str:
    """Convert a conservative Markdown subset to Telegram-safe HTML."""

    lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rendered: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]

        fence = re.match(r"^\s*(`{3,}|~{3,})([^`]*)$", line)
        if fence is not None:
            marker = fence.group(1)
            closing = index + 1
            while closing < len(lines):
                if re.fullmatch(
                    rf"\s*{re.escape(marker[0])}{{{len(marker)},}}\s*",
                    lines[closing],
                ):
                    break
                closing += 1
            if closing < len(lines):
                code = "\n".join(lines[index + 1 : closing])
                rendered.append(f"<pre><code>{html.escape(code, quote=False)}</code></pre>")
                index = closing + 1
                continue
            rendered.extend(html.escape(item, quote=False) for item in lines[index:])
            break

        if (
            index + 1 < len(lines)
            and "|" in line
            and _is_markdown_table_separator(lines[index + 1])
        ):
            closing = index + 2
            while (
                closing < len(lines)
                and "|" in lines[closing]
                and lines[closing].strip()
            ):
                closing += 1
            table = "\n".join(lines[index:closing])
            rendered.append(f"<pre>{html.escape(table, quote=False)}</pre>")
            index = closing
            continue

        quote_match = re.match(r"^\s*>\s?(.*)$", line)
        if quote_match is not None:
            quote_lines: list[str] = []
            while index < len(lines):
                quote_match = re.match(r"^\s*>\s?(.*)$", lines[index])
                if quote_match is None:
                    break
                quote_lines.append(
                    _format_markdown_inline(
                        quote_match.group(1),
                        allow_code=False,
                    )
                )
                index += 1
            quote_body = "\n".join(quote_lines)
            rendered.append(f"<blockquote>{quote_body}</blockquote>")
            continue

        heading = re.match(
            r"^\s{0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$",
            line,
        )
        if heading is not None:
            heading_body = _format_markdown_inline(
                heading.group(1),
                allow_code=False,
                disabled_tags=frozenset({"b"}),
            )
            rendered.append(f"<b>{heading_body}</b>")
            index += 1
            continue

        unordered = re.match(r"^(\s*)[-+*]\s+(.+)$", line)
        if unordered is not None:
            rendered.append(
                f"{html.escape(unordered.group(1), quote=False)}• "
                f"{_format_markdown_inline(unordered.group(2))}"
            )
            index += 1
            continue

        ordered = re.match(r"^(\s*)(\d+)[.)]\s+(.+)$", line)
        if ordered is not None:
            rendered.append(
                f"{html.escape(ordered.group(1), quote=False)}{ordered.group(2)}. "
                f"{_format_markdown_inline(ordered.group(3))}"
            )
            index += 1
            continue

        rendered.append(_format_markdown_inline(line))
        index += 1

    return "\n".join(rendered)


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _html_token_visible_units(token: str) -> int:
    if token.startswith("<"):
        return 0
    return _utf16_units(html.unescape(token))


def _split_text_by_utf16_units(text: str, limit: int) -> tuple[str, str]:
    used = 0
    offset = 0
    boundary_offset = 0
    boundary_units = 0
    for character in text:
        units = _utf16_units(character)
        if used + units > limit:
            break
        used += units
        offset += len(character)
        if character.isspace():
            boundary_offset = offset
            boundary_units = used
    if (
        offset < len(text)
        and boundary_offset
        and boundary_units >= max(1, used // 2)
    ):
        offset = boundary_offset
    return text[:offset], text[offset:]


def split_telegram_html(text: str, max_visible_units: int) -> list[str]:
    """Split safe Telegram HTML into independently valid UTF-16-sized chunks."""

    if max_visible_units < 1:
        raise ValueError("max_visible_units must be positive")
    if not text:
        return [""]

    raw_tokens = _TELEGRAM_HTML_TOKEN_RE.split(text)
    tokens = [token for token in raw_tokens if token]
    chunks: list[str] = []
    current: list[str] = []
    open_tags: list[tuple[str, str]] = []
    visible_units = 0

    def finish_chunk() -> None:
        nonlocal current, visible_units
        if not current:
            return
        chunks.append("".join(current + [f"</{name}>" for name, _ in reversed(open_tags)]))
        current = [opening for _, opening in open_tags]
        visible_units = 0

    for token in tokens:
        tag_match = _TELEGRAM_HTML_TAG_RE.match(token) if token.startswith("<") else None
        if tag_match is not None:
            closing, name = tag_match.groups()
            name = name.lower()
            current.append(token)
            if closing:
                if open_tags and open_tags[-1][0] == name:
                    open_tags.pop()
            else:
                open_tags.append((name, token))
            continue

        remaining = token
        while remaining:
            available = max_visible_units - visible_units
            if available <= 0:
                finish_chunk()
                available = max_visible_units

            if remaining.startswith("&") and remaining.endswith(";"):
                token_units = _html_token_visible_units(remaining)
                if token_units > available and visible_units:
                    finish_chunk()
                    continue
                if token_units > available:
                    raise ValueError(
                        "max_visible_units cannot contain one HTML entity"
                    )
                current.append(remaining)
                visible_units += token_units
                remaining = ""
                continue

            prefix, suffix = _split_text_by_utf16_units(remaining, available)
            if not prefix:
                if visible_units:
                    finish_chunk()
                    continue
                raise ValueError(
                    "max_visible_units cannot contain one Unicode character"
                )
            current.append(prefix)
            visible_units += _utf16_units(prefix)
            remaining = suffix
            if remaining:
                finish_chunk()

    finish_chunk()
    return chunks or [""]


def edit_message(
    config: TelegramConfig,
    message_id: int,
    text: str,
    *,
    remove_keyboard: bool = True,
    parse_mode: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": config.chat_id,
        "message_id": message_id,
        "text": redact_sensitive_text(
            text,
            extra_secrets=(config.bot_token,),
        ),
    }
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if remove_keyboard:
        payload["reply_markup"] = {"inline_keyboard": []}
    _telegram_api(config, "editMessageText", payload)


def display_directory(directory: Any) -> str:
    """Show a working directory compactly, with the home folder as ``~``."""

    raw = str(directory or "").strip()
    if not raw:
        return ""
    path = Path(raw).expanduser()
    try:
        relative = path.relative_to(Path.home())
    except ValueError:
        return str(path)
    return "~" if relative == Path(".") else f"~/{relative.as_posix()}"


def directory_html_line(directory: Any) -> str:
    """Render the folder as Telegram inline code, which copies on tap."""

    shown = display_directory(directory)
    return f"<code>{html.escape(shown, quote=False)}</code>" if shown else ""


def session_header_lines(
    session_line: str | None,
    directory: Any = None,
    marker: str = "",
) -> list[str]:
    """Return HTML lines: ``<marker> <folder>`` first, the session line below.

    Without a folder the session line stands alone, as before.
    """

    lines: list[str] = []
    folder = directory_html_line(directory)
    if folder:
        lead = f"{html.escape(marker, quote=False)} " if marker else ""
        lines.append(f"{lead}{folder}")
    if session_line:
        lines.append(html.escape(session_line, quote=False))
    return lines


def session_header_html(
    session_name: str | None,
    directory: Any = None,
    marker: str = "",
) -> list[str]:
    """Return the folder line (after the session marker) and session title line."""

    return session_header_lines(
        f"🧵 세션: {session_name}" if session_name else None,
        directory,
        marker,
    )


def permission_session_line(session_name: str | None, session_id: str) -> str:
    return f"🧵 세션: {session_name}" if session_name else f"세션: {session_id}"


def permission_header_html(
    session_id: str,
    session_name: str | None,
    directory: Any,
) -> list[str]:
    """Header shared by a permission request and every later edit of it."""

    return session_header_lines(
        permission_session_line(session_name, session_id),
        directory,
        session_emoji(session_id),
    )


def header_status_html(header_lines: list[str], status: str) -> str:
    """Render a status below a header so edits keep folder and session."""

    escaped = html.escape(str(status), quote=False)
    return "\n".join([*header_lines, "", escaped]) if header_lines else escaped


def send_codex_notification(
    text: str,
    *,
    title: str = "Codex",
    config: TelegramConfig | None = None,
    silent: bool = False,
    directory: Any = None,
    marker: str = "",
) -> int:
    cfg = config or load_telegram_config()
    secrets_to_mask = (cfg.bot_token,)
    redacted_title = redact_sensitive_text(title, extra_secrets=secrets_to_mask)
    raw_body = str(text)
    redacted_body = redact_sensitive_text(
        raw_body if raw_body.strip() else "(내용 없음)",
        extra_secrets=secrets_to_mask,
    )
    safe_title = html.escape(redacted_title, quote=False)
    formatted_body = format_codex_markdown_for_telegram(redacted_body)
    shown_directory = redact_sensitive_text(
        display_directory(directory),
        extra_secrets=secrets_to_mask,
    )
    safe_marker = html.escape(marker, quote=False)
    if shown_directory:
        # "<marker> <folder>" leads; the bold title moves to the next line.
        lead = f"{safe_marker} " if safe_marker else ""
        folder_line = (
            f"{lead}<code>{html.escape(shown_directory, quote=False)}</code>\n"
        )
        heading = safe_title
    else:
        folder_line = ""
        heading = f"{safe_marker} {safe_title}" if safe_marker else safe_title

    fixed_units = (
        _utf16_units(html.unescape(re.sub(r"<[^>]+>", "", folder_line)))
        + _utf16_units(html.unescape(heading))
        + _utf16_units("\n\n")
    )
    if fixed_units >= 4096:
        raise TelegramBridgeError("Telegram notification title is too long")
    base_budget = 4096 - fixed_units
    try:
        body_chunks = split_telegram_html(formatted_body, base_budget)
    except ValueError as exc:
        raise TelegramBridgeError(
            f"Telegram notification cannot be split safely: {exc}"
        ) from exc
    if len(body_chunks) > 1:
        while True:
            count = len(body_chunks)
            suffix_units = _utf16_units(f" ({count}/{count})")
            numbered_budget = base_budget - suffix_units
            if numbered_budget < 1:
                raise TelegramBridgeError(
                    "Telegram notification title leaves no room for chunk numbering"
                )
            try:
                revised = split_telegram_html(
                    formatted_body,
                    numbered_budget,
                )
            except ValueError as exc:
                raise TelegramBridgeError(
                    f"Telegram notification cannot be split safely: {exc}"
                ) from exc
            if len(revised) == count:
                body_chunks = revised
                break
            body_chunks = revised

    first_message_id: int | None = None
    count = len(body_chunks)
    for index, body_chunk in enumerate(body_chunks, start=1):
        suffix = f" ({index}/{count})" if count > 1 else ""
        message_id = _send_prepared_message(
            cfg,
            f"{folder_line}<b>{heading}{suffix}</b>\n\n{body_chunk}",
            parse_mode="HTML",
            silent=silent,
        )
        if first_message_id is None:
            first_message_id = message_id
    if first_message_id is None:
        raise TelegramBridgeError("Telegram notification produced no messages")
    return first_message_id


def _short_hash(source: str) -> str:
    digest = hashlib.sha256(source.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:10]


def question_short_hash(request_id: str, session_id: str, server_url: str) -> str:
    return _short_hash(f"{server_url}:{session_id}:{request_id}")


def permission_short_hash(
    request_id: str,
    session_id: str,
    endpoint: str,
    server_url: str,
) -> str:
    return _short_hash(f"{server_url}:{endpoint}:{session_id}:{request_id}")


def shared_temp_dir() -> Path:
    """Use one host-wide rendezvous directory even if callers set different TMPDIRs."""
    if os.name == "posix" and Path("/tmp").is_dir():
        return Path("/tmp")
    return Path(tempfile.gettempdir())


def pending_question_dir(config: TelegramConfig) -> Path:
    return shared_temp_dir() / (
        f"codex-telegram-pending-questions-{config.token_hash}"
    )


def pending_permission_dir(config: TelegramConfig) -> Path:
    return shared_temp_dir() / (
        f"codex-telegram-pending-permissions-{config.token_hash}"
    )


def _question_text(
    questions: list[dict[str, Any]],
    index: int,
    *,
    session_name: str | None = None,
    agent_name: str = "Codex",
    directory: Any = None,
    marker: str = "",
) -> str:
    """Render one question as Telegram HTML (send it with parse_mode=HTML)."""

    def esc(value: Any) -> str:
        return html.escape(str(value), quote=False)

    question = questions[index]
    progress = f"질문 {index + 1}/{len(questions)} · " if len(questions) > 1 else ""
    header = str(question.get("header") or "질문")
    prompt = str(question.get("question") or "")
    lines = session_header_html(session_name, directory, marker)
    if lines:
        lines.append("")
    lines.extend([f"❓ [{esc(agent_name)}] {esc(progress)}{esc(header)}", "", esc(prompt)])
    options = question.get("options") or []
    if options:
        lines.extend(["", "Options:", ""])
        for option_index, option in enumerate(options, start=1):
            label = str(option.get("label") or f"Option {option_index}")
            description = str(option.get("description") or "").strip()
            lines.append(f"{option_index}. {esc(label)}")
            if description:
                lines.append(f"설명: {esc(description)}")
            if option_index != len(options):
                lines.append("")
    return "\n".join(lines)


def session_status_html(
    session_name: str | None,
    status: str,
    directory: Any = None,
    marker: str = "",
) -> str:
    """Render a final question status under the folder and session title."""

    return header_status_html(
        session_header_html(session_name, directory, marker),
        status,
    )


def _question_keyboard(
    short_hash: str,
    question: dict[str, Any],
    question_index: int,
) -> dict[str, Any]:
    rows = [
        [
            {
                "text": str(option.get("label") or f"Option {index + 1}"),
                "callback_data": f"q:{short_hash}:{question_index}:{index}",
            }
        ]
        for index, option in enumerate(question.get("options") or [])
    ]
    if question.get("custom", True) is not False:
        rows.append(
            [
                {
                    "text": "✏️ Custom answer",
                    "callback_data": f"q:{short_hash}:{question_index}:c",
                }
            ]
        )
    if question.get("multiple") is True:
        rows.append(
            [
                {
                    "text": "✅ Done",
                    "callback_data": f"q:{short_hash}:{question_index}:d",
                }
            ]
        )
    return {"inline_keyboard": rows}


def normalize_questions(raw_questions: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_questions):
        if not isinstance(raw, dict):
            raise TelegramBridgeError("Each question must be an object")
        prompt = raw.get("question")
        if not isinstance(prompt, str) or not prompt.strip():
            raise TelegramBridgeError("Each question needs non-empty question text")
        header = raw.get("header")
        options_raw = raw.get("options") or []
        if not isinstance(options_raw, list):
            raise TelegramBridgeError("Question options must be an array")
        options: list[dict[str, str]] = []
        for option_index, option in enumerate(options_raw):
            if isinstance(option, str):
                option = {"label": option}
            if not isinstance(option, dict) or not isinstance(option.get("label"), str):
                raise TelegramBridgeError(
                    f"Question {index + 1} option {option_index + 1} needs a label"
                )
            label = option["label"].strip()
            if not label or any(existing["label"] == label for existing in options):
                raise TelegramBridgeError("Question option labels must be non-empty and distinct")
            options.append(
                {
                    "label": label,
                    "description": str(option.get("description") or ""),
                }
            )
        question: dict[str, Any] = {
            "header": str(header or f"질문 {index + 1}"),
            "question": prompt,
            "options": options,
            "multiple": raw.get("multiple") is True,
            "custom": raw.get("custom", True) is not False,
        }
        if not options and question["custom"] is False:
            raise TelegramBridgeError("A question needs options or custom input")
        questions.append(question)
    if not questions:
        raise TelegramBridgeError("At least one question is required")
    return questions


def ask_questions(
    questions: Iterable[dict[str, Any]],
    *,
    session_id: str,
    server_url: str,
    timeout_seconds: float = QUESTION_TIMEOUT_SECONDS,
    config: TelegramConfig | None = None,
    request_id: str | None = None,
    session_name: str | None = None,
    agent_name: str = "Codex",
    cancel_event: threading.Event | None = None,
    cancel_message: str | Callable[[], str] = "✅ Codex에서 답변을 받았습니다.",
    directory: str | None = None,
) -> list[list[str]] | None:
    cfg = config or load_telegram_config()
    normalized = normalize_questions(questions)
    if cancel_event is not None and cancel_event.is_set():
        return None
    request_id = request_id or f"codex-question-{secrets.token_urlsafe(12)}"
    owner_id = f"codex-{os.getpid()}-{secrets.token_hex(6)}"
    short_hash = question_short_hash(request_id, session_id, server_url)
    display_session_name = session_name or session_title(os.getcwd(), session_id)
    marker = session_emoji(session_id)
    now_ms = int(time.time() * 1000)
    message_id = send_message(
        cfg,
        _question_text(
            normalized,
            0,
            session_name=display_session_name,
            agent_name=agent_name,
            directory=directory,
            marker=marker,
        ),
        reply_markup=_question_keyboard(short_hash, normalized[0], 0),
        parse_mode="HTML",
    )
    path = pending_question_dir(cfg) / f"{short_hash}.json"
    payload = {
        "requestID": request_id,
        "sessionID": session_id,
        "sessionTitle": display_session_name,
        "sessionDirectory": directory or "",
        "agentName": agent_name,
        "serverUrl": server_url,
        "ownerInstanceID": owner_id,
        "ownerPID": os.getpid(),
        "questions": normalized,
        "sentAt": now_ms,
        "expiresAt": 0 if timeout_seconds == 0 else now_ms + max(RETENTION_MS, int(timeout_seconds * 1000)),
        "telegramMessageIds": [message_id],
        "currentQuestionIndex": 0,
        "answersInProgress": [None for _ in normalized],
    }
    atomic_write_json(path, payload)
    terminal_details: list[str] = []
    for index, question in enumerate(normalized, start=1):
        terminal_details.append(
            f"{index}. {question['header']}: {question['question']}"
        )
        labels = [
            str(option.get("label") or "")
            for option in question.get("options") or []
        ]
        if labels:
            terminal_details.append(f"   선택지: {', '.join(labels)}")
    mirror_terminal_event(
        "질문",
        short_hash,
        "사용자 답변을 기다립니다.",
        terminal_details,
        state="Telegram과 현재 터미널에 표시됨 · Telegram 답변 대기",
    )
    deadline = None if timeout_seconds == 0 else time.monotonic() + timeout_seconds
    try:
        while deadline is None or time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                closing = cancel_message() if callable(cancel_message) else cancel_message
                try:
                    edit_message(
                        cfg,
                        message_id,
                        session_status_html(display_session_name, closing, directory, marker),
                        parse_mode="HTML",
                    )
                except TelegramBridgeError:
                    pass
                mirror_terminal_event(
                    "질문",
                    short_hash,
                    "다른 채널의 답변이 먼저 도착했습니다.",
                    state="다른 채널 응답 완료",
                )
                return None
            current = read_pending_json(path)
            if isinstance(current, dict) and isinstance(current.get("submittedAt"), int):
                answers = current.get("answersInProgress")
                if isinstance(answers, list):
                    normalized_answers = [
                        [str(value) for value in (answer or [])] for answer in answers
                    ]
                    try:
                        edit_message(
                            cfg,
                            message_id,
                            session_status_html(
                                display_session_name,
                                f"✅ {agent_name}에 답변을 전달했습니다.",
                                directory,
                                marker,
                            ),
                            parse_mode="HTML",
                        )
                    except TelegramBridgeError:
                        pass
                    answer_details = []
                    for index, answer in enumerate(normalized_answers, start=1):
                        answer_details.append(
                            f"{index}. {', '.join(answer) if answer else '(빈 답변)'}"
                        )
                    mirror_terminal_event(
                        "질문",
                        short_hash,
                        f"Telegram 답변을 {agent_name}에 전달했습니다.",
                        answer_details,
                        state="응답 완료",
                    )
                    return normalized_answers
            time.sleep(0.35)
        try:
            edit_message(
                cfg,
                message_id,
                session_status_html(
                    display_session_name,
                    f"⌛ {agent_name} 질문이 만료됐습니다.",
                    directory,
                    marker,
                ),
                parse_mode="HTML",
            )
        except TelegramBridgeError:
            pass
        mirror_terminal_event(
            "질문",
            short_hash,
            "사용자 답변을 받지 못했습니다.",
            state="만료",
        )
        raise TimeoutError("Telegram question timed out")
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


class _PermissionReplyHandler(BaseHTTPRequestHandler):
    server_version = "CodexTelegramPermission/1.0"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        server = self.server
        assert isinstance(server, _PermissionHTTPServer)
        expected = f"/permission/{urllib.parse.quote(server.request_id, safe='')}/reply"
        if urllib.parse.urlsplit(self.path).path != expected:
            self.send_error(404)
            return
        try:
            body = read_bounded_json_body(self)
            reply = body.get("reply")
            if reply not in {"once", "always", "reject"}:
                raise ValueError("invalid reply")
            if reply == "always" and not server.allow_always:
                reply = "reject"
            if reply == "once" and not server.allow_once:
                reply = "reject"
            server.replies.put_nowait(reply)
        except RequestBodyTooLarge:
            self.send_error(413)
            return
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError, queue.Full):
            self.send_error(400)
            return
        encoded = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


class _PermissionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, request_id: str, *, allow_always: bool = True, allow_once: bool = True) -> None:
        super().__init__((DEFAULT_BRIDGE_HOST, 0), _PermissionReplyHandler)
        self.request_id = request_id
        self.allow_always = allow_always
        self.allow_once = allow_once
        self.replies: queue.Queue[str] = queue.Queue(maxsize=1)


def request_permission(
    *,
    session_id: str,
    title: str,
    permission: str,
    patterns: list[str],
    directory: str,
    timeout_seconds: float = PERMISSION_TIMEOUT_SECONDS,
    config: TelegramConfig | None = None,
    cancel_event: threading.Event | None = None,
    allow_always: bool = True,
    allow_once: bool = True,
    agent_name: str = "Codex",
    session_name: str | None = None,
    cancel_message: str | Callable[[], str] | None = None,
) -> str:
    if cancel_event is not None and cancel_event.is_set():
        raise TelegramBridgeError("Permission request cancelled")
    cfg = config or load_telegram_config()
    request_id = f"codex-permission-{secrets.token_urlsafe(12)}"
    server = _PermissionHTTPServer(request_id, allow_always=allow_always, allow_once=allow_once)
    host, port = server.server_address
    server_url = f"http://{host}:{port}/"
    short_hash = permission_short_hash(request_id, session_id, "request", server_url)
    session_line = permission_session_line(session_name, session_id)

    def esc(value: Any) -> str:
        return html.escape(str(value), quote=False)

    header_lines = permission_header_html(session_id, session_name, directory)

    def status_html(status: str) -> str:
        # Keep the folder and session visible after the buttons are gone.
        return header_status_html(header_lines, status)

    detail_lines = [
        f"❓ [{esc(agent_name)}] 권한 요청",
        "",
        *header_lines,
        f"권한: {esc(permission)}",
        f"내용: {esc(title)}",
    ]
    if patterns:
        detail_lines.append(f"대상: {esc(', '.join(patterns))}")
    rows = [[{"text": "✅ 이번만 허용", "callback_data": f"p:{short_hash}:o"}]] if allow_once else []
    if allow_always:
        rows.append([{"text": "♻️ 동일 요청 항상 허용", "callback_data": f"p:{short_hash}:a"}])
    rows.append([{"text": "❌ 거부", "callback_data": f"p:{short_hash}:r"}])
    keyboard = {"inline_keyboard": rows}
    message_id = send_message(
        cfg,
        "\n".join(detail_lines),
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    now_ms = int(time.time() * 1000)
    path = pending_permission_dir(cfg) / f"{short_hash}.json"
    atomic_write_json(
        path,
        {
            "requestID": request_id,
            "sessionID": session_id,
            "serverUrl": server_url,
            "directory": directory,
            "sessionTitle": session_name or "",
            "agentName": agent_name,
            "title": title,
            "permission": permission,
            "patterns": patterns,
            "always": patterns,
            "sentAt": now_ms,
            "expiresAt": now_ms + RETENTION_MS,
            "telegramMessageId": message_id,
            "endpoint": "request",
        },
    )
    terminal_details = [
        session_line,
        f"권한: {permission}",
        f"내용: {title}",
    ]
    if patterns:
        terminal_details.append(f"대상: {', '.join(patterns)}")
    choices = (["이번만 허용"] if allow_once else []) + (["동일 요청 항상 허용"] if allow_always else []) + ["거부"]
    terminal_details.append("선택: " + " / ".join(choices))
    mirror_terminal_event(
        "권한 요청",
        short_hash,
        f"{agent_name} 실행 승인을 기다립니다.",
        terminal_details,
        state="Telegram과 현재 터미널에 표시됨 · Telegram 결정 대기",
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                closing = (
                    cancel_message() if callable(cancel_message)
                    else cancel_message or f"{agent_name} 권한 요청이 종료되었습니다."
                )
                try:
                    edit_message(cfg, message_id, status_html(closing), parse_mode="HTML")
                except TelegramBridgeError:
                    pass
                raise TelegramBridgeError("Permission request cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            try:
                reply = server.replies.get(timeout=min(0.2, remaining))
                break
            except queue.Empty:
                continue
        label = {
            "once": "이번 요청 허용",
            "always": "동일 요청을 현재 세션 동안 허용",
            "reject": "요청 거부",
        }[reply]
        mirror_terminal_event(
            "권한 요청",
            short_hash,
            f"Telegram 권한 결정을 {agent_name}에 전달했습니다.",
            [f"결정: {label}"],
            state="응답 완료",
        )
        return reply
    except queue.Empty as exc:
        try:
            edit_message(
                cfg,
                message_id,
                status_html(f"⌛ {agent_name} 권한 요청이 만료됐습니다."),
                parse_mode="HTML",
            )
        except TelegramBridgeError:
            pass
        mirror_terminal_event(
            "권한 요청",
            short_hash,
            "권한 결정을 받지 못했습니다.",
            state=f"만료 · {agent_name} 네이티브 승인 흐름으로 복귀",
        )
        raise TimeoutError("Telegram permission timed out") from exc
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def bridge_url() -> str:
    host = os.environ.get("CODEX_TELEGRAM_BRIDGE_HOST", DEFAULT_BRIDGE_HOST)
    port = int(os.environ.get("CODEX_TELEGRAM_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)))
    return f"http://{host}:{port}/"


def resolve_session_name(
    session_id: str,
    *,
    fallback: str,
    server_url: str | None = None,
) -> str:
    """Resolve the current Codex thread title from the localhost bridge."""

    normalized_fallback = " ".join(str(fallback).split())[:100] or "Codex"
    if not session_id:
        return normalized_fallback
    base = server_url or bridge_url()
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname not in {
        "127.0.0.1",
        "::1",
        "localhost",
    }:
        return normalized_fallback
    url = urllib.parse.urljoin(
        base,
        f"session/{urllib.parse.quote(session_id, safe='')}",
    )
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            session = json.load(response)
    except (OSError, TimeoutError, json.JSONDecodeError):
        return normalized_fallback
    if not isinstance(session, dict):
        return normalized_fallback
    title = " ".join(str(session.get("title") or "").split())
    return title[:100] or normalized_fallback


def is_codex_subagent(metadata: dict[str, Any]) -> bool:
    """Recognize app-server and rollout metadata without treating user forks as agents."""
    if metadata.get("parentThreadId") or metadata.get("parent_thread_id"):
        return True
    source = metadata.get("source")
    return isinstance(source, dict) and any(key in source for key in ("subAgent", "subagent"))


def session_title(cwd: str, session_id: str) -> str:
    name = Path(cwd).name or cwd or "Codex"
    return f"Codex · {name} · {session_id[:8]}"


def session_emoji(session_id: str) -> str:
    """Return a random-looking marker that stays stable for one session."""

    normalized = str(session_id).strip()
    if not normalized:
        return "💬"
    digest = hashlib.sha256(normalized.encode("utf-8")).digest()
    index = int.from_bytes(digest[:2], "big") % len(SESSION_EMOJIS)
    return SESSION_EMOJIS[index]


def permission_fingerprint(tool_name: str, tool_input: Any) -> str:
    encoded = json.dumps(
        {"tool_name": tool_name, "tool_input": tool_input},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _always_path() -> Path:
    return data_dir() / "always-permissions.json"


def is_always_allowed(session_id: str, fingerprint: str) -> bool:
    data = read_json(_always_path(), {})
    if not isinstance(data, dict):
        return False
    values = data.get(session_id)
    return isinstance(values, list) and fingerprint in values


def remember_always_allowed(session_id: str, fingerprint: str) -> None:
    path = _always_path()
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    values = data.get(session_id)
    if not isinstance(values, list):
        values = []
    if fingerprint not in values:
        values.append(fingerprint)
    data[session_id] = values[-200:]
    atomic_write_json(path, data)


def clear_session_permissions(session_id: str) -> None:
    path = _always_path()
    data = read_json(path, {})
    if not isinstance(data, dict) or session_id not in data:
        return
    data.pop(session_id, None)
    atomic_write_json(path, data)


def summarize_tool_input(tool_input: Any, limit: int = 1200) -> tuple[str, list[str]]:
    if isinstance(tool_input, dict):
        description = tool_input.get("description")
        command = tool_input.get("command")
        title = (
            str(description)
            if isinstance(description, str) and description.strip()
            else str(command)
            if isinstance(command, str) and command.strip()
            else json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
        )
        patterns = []
        if isinstance(command, str) and command.strip():
            patterns.append(command.strip()[:500])
    else:
        title = str(tool_input)
        patterns = []
    title = re.sub(r"\s+", " ", title).strip()
    return (title[:limit] or "(세부 정보 없음)", patterns)
