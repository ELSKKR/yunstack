"""The one way yunstack reads what an external CLI answers and finds a program an environment variable names.

Every caller passes its own error class (a subclass of ExternalError, itself a ValueError), so a bad answer or a
missing program fails loudly with the caller's usual [FAIL] handling and nothing here is silently swallowed:
- parse_json: the raw answer must be JSON text; None, bytes, an empty string or broken JSON raise.
- field: one field of a JSON object, of the given type; a required text field must not be empty, and a bool never
  passes for a number.
- find_program: the environment variable first, and a path it names that is not a file raises with the variable's
  name and the path, never falling back to PATH; then PATH; then the fallbacks.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


class ExternalError(ValueError):
    pass


def parse_json(raw: Any, what: str, error: type[ExternalError] = ExternalError) -> Any:
    if not isinstance(raw, str) or not raw.strip():
        raise error(f"{what} 回傳非預期格式（不是 JSON 文字）：{str(raw)[:200]!r}")
    try:
        return json.loads(raw)
    except ValueError:
        raise error(f"{what} 回傳非預期格式（不是 JSON）：{raw.strip()[:200]!r}") from None


def field(data: Any, name: str, kind: type, what: str, optional: bool = False,
          error: type[ExternalError] = ExternalError) -> Any:
    """data[name] when it is a `kind`; optional: missing or null comes back as None (an empty text is kept)."""
    value = data.get(name) if isinstance(data, dict) else None
    if isinstance(data, dict):
        if optional and value is None:
            return None
        wrong_bool = isinstance(value, bool) and kind is not bool
        empty_text = kind is str and value == "" and not optional
        if isinstance(value, kind) and not wrong_bool and not empty_text:
            return value
    raise error(f"{what} 回傳非預期格式（{name} 應為{'非空的 ' if kind is str else ' '}{kind.__name__}）：{str(data)[:200]}")


def find_program(name: str, env_var: str, *, env: Mapping[str, str], which: Callable[[str], str | None] = shutil.which,
                 fallbacks: Iterable[Path] = (), error: type[ExternalError] = ExternalError) -> str | None:
    """The program's path, or None when it is nowhere; a named path that is not a file raises."""
    if chosen := env.get(env_var):
        if Path(chosen).is_file():
            return chosen
        raise error(f"{env_var} 指到的檔案不存在：{chosen}（不會改用 PATH 上的 {name}）")
    if found := which(name):
        return found
    return next((str(path) for path in fallbacks if Path(path).is_file()), None)
