"""Translations of everything the player reads: the window, the help, the
bots' status lines and stop reasons. The diagnostic log stays English.

Two ways in:

- ``tr("Start", **values)``: the text in the chosen language now. For the
  window (labels, buttons, tooltips, dialogs), built after the language is
  set at start-up. A language picked in Settings applies after a restart.
- ``T("Keeping: {fish}", fish=name)``: a bot message. It *is* a str, whose
  value is the English text, so the diagnostic log, comparisons and
  ``str.format`` work on English as before; the window shows it with
  ``local(message)``. Values that are messages themselves, or plain texts
  the catalog knows (fish names, small words), are shown translated too.

``N_("text")`` only marks a text for the catalog (tables built at import,
translated where they are shown).

The catalogs are ``src/locales/<code>.json``: one entry per English text,
keyed by ``key(text)``, a short hash of it, so a changed English text needs a
new translation. ``tools/i18n_catalog.py`` lists the texts (``extract``) and what a
language is missing (``check``); tests/test_i18n.py fails on missing or
broken entries. Placeholders ``{name}`` / ``{name:.1f}`` must survive the
translation unchanged.
"""

import hashlib
import json
import locale
import os
import string
import threading
from typing import Dict, Optional

# Code -> name in its own language, in the order the language list shows them
LANGUAGES: Dict[str, str] = {
    "en": "English",
    "de": "Deutsch",
    "es": "Español",
    "fr": "Français",
    "it": "Italiano",
    "nl": "Nederlands",
    "pl": "Polski",
    "pt": "Português",
    "ro": "Română",
    "tr": "Türkçe",
}
SOURCE = "en"

_lock = threading.Lock()
_current = SOURCE
_catalog: Dict[str, str] = {}
_loaded: Dict[str, Dict[str, str]] = {}


def key(text: str) -> str:
    """The catalog key of an English text."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def locales_dir() -> str:
    """src/locales next to this file, or in the PyInstaller bundle."""
    import sys
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle and os.path.isdir(os.path.join(bundle, "locales")):
        return os.path.join(bundle, "locales")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "locales")


def load_catalog(code: str) -> Dict[str, str]:
    """The translations of language ``code`` (empty for English or a file
    that cannot be read: everything then shows in English)."""
    if code == SOURCE:
        return {}
    with _lock:
        if code in _loaded:
            return _loaded[code]
    data: Dict[str, str] = {}
    try:
        with open(os.path.join(locales_dir(), f"{code}.json"), encoding="utf-8") as f:
            raw = json.load(f)
        data = {k: v for k, v in raw.items() if isinstance(v, str) and v and not k.startswith("_")}
    except (OSError, ValueError):
        data = {}
    with _lock:
        _loaded[code] = data
    return data


def system_language() -> str:
    """The supported language closest to the operating system's, else English."""
    candidates = []
    for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        if os.environ.get(var):
            candidates.append(os.environ[var])
    try:
        loc = locale.getlocale()[0]
        if loc:
            candidates.append(loc)
    except Exception:
        pass
    try:
        import ctypes
        lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        candidates.append(locale.windows_locale.get(lcid, ""))
    except Exception:
        pass
    names = {"german": "de", "spanish": "es", "french": "fr", "italian": "it", "dutch": "nl",
             "polish": "pl", "portuguese": "pt", "romanian": "ro", "turkish": "tr", "english": "en"}
    for cand in candidates:
        low = cand.lower()
        code = low.replace("-", "_").split("_")[0].split(".")[0].split(":")[0]
        if code in LANGUAGES:
            return code
        for name, c in names.items():
            if low.startswith(name):
                return c
    return SOURCE


def set_language(code: Optional[str]) -> str:
    """Switches the language (None or "auto": the system's). Returns the code
    in use."""
    global _current, _catalog
    forced = os.environ.get("FISHBOT_LANGUAGE", "").strip()
    if forced:
        code = forced
    if not code or code == "auto":
        code = system_language()
    if code not in LANGUAGES:
        code = SOURCE
    catalog = load_catalog(code)
    with _lock:
        _current, _catalog = code, catalog
    return code


def current() -> str:
    return _current


class _Values(dict):
    """format_map values: a placeholder the translation names but the
    caller did not pass shows as itself instead of raising."""

    def __missing__(self, name):
        return "{" + name + "}"


def _format(text: str, values: dict) -> str:
    if not values:
        return text
    try:
        return string.Formatter().vformat(text, (), _Values(values))
    except (ValueError, IndexError, KeyError, TypeError):
        return text


def translate(text: str) -> str:
    """The catalog's translation of an English text, or the text itself."""
    if not _catalog or not text:
        return text
    return _catalog.get(key(text), text)


def tr(text: str, /, **values) -> str:
    """``text`` in the language in use, with ``values`` filled in (they are
    shown translated where the catalog knows them)."""
    return _format(translate(text), {k: local(v) for k, v in values.items()})


def N_(text: str) -> str:
    """Marks ``text`` for the catalog; translated where it is shown."""
    return text


class Msg(str):
    """A message whose value is the English text (see the module notes)."""

    __slots__ = ("template", "values")

    def __new__(cls, template: str, /, **values):
        obj = super().__new__(cls, _format(template, {k: _plain(v) for k, v in values.items()}))
        obj.template = template
        obj.values = values
        return obj

    def local(self) -> str:
        return tr(self.template, **self.values)

    def __reduce__(self):
        return (_rebuild, (self.template, self.values))


def _rebuild(template, values):
    return Msg(template, **values)


def _plain(value):
    return str.__str__(value) if isinstance(value, Msg) else value


def T(template: str, /, **values) -> Msg:
    """A bot message: English as a str, translated where it is shown."""
    return Msg(template, **values)


def local(value):
    """What the player sees of ``value``: a message translated, a plain text
    the catalog knows translated, anything else as it is."""
    if isinstance(value, Msg):
        return value.local()
    if isinstance(value, str):
        return translate(value)
    return value


def prefixed(prefix: str, message) -> Msg:
    """``prefix`` + ``message``, still translatable (the "[W1] " in front of
    a bot's status line)."""
    return Msg(prefix + "{message}", message=message)


def placeholders(text: str) -> set:
    """The placeholder fields of a text (name plus format spec), for the
    catalog check."""
    out = set()
    try:
        for _, field, spec, conv in string.Formatter().parse(text):
            if field is not None:
                out.add((field, spec or "", conv or ""))
    except ValueError:
        out.add(("<broken>", "", ""))
    return out


def untagged(message):
    """``message`` without its "[W1] " tag, still translatable."""
    if isinstance(message, Msg) and message.template.endswith("{message}") \
            and message.template.startswith("[") and "message" in message.values:
        return message.values["message"]
    text = str.__str__(message) if isinstance(message, str) else str(message)
    if text.startswith("[") and "] " in text:
        return text.split("] ", 1)[1]
    return message
