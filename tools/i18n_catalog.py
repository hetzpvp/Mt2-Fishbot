"""Translation catalogs (src/locales/<code>.json): what the program says to
the player, in each language (see src/i18n.py).

    .venv/bin/python tools/i18n_catalog.py extract            # the English texts, as JSON on stdout
    .venv/bin/python tools/i18n_catalog.py check              # what each language misses or breaks
    .venv/bin/python tools/i18n_catalog.py missing pt         # pt's missing texts, as JSON {key: English}
    .venv/bin/python tools/i18n_catalog.py merge pt FILE      # add FILE's {key: translation} to pt.json
    .venv/bin/python tools/i18n_catalog.py prune              # drop entries whose English text is gone

A text is collected where the code marks it: the first argument of tr(),
T() or N_() when it is a string literal. A catalog entry is keyed by
i18n.key(English) and holds the translation; "_en" in an entry file is
not used (the English is in the code).
"""

import ast
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
import i18n  # noqa: E402

MARKERS = {"tr", "T", "N_"}
SKIP_FILES = {"i18n.py"}


def source_files():
    for base, dirs, files in os.walk(SRC):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "jigsaw_solver")]
        for name in sorted(files):
            if name.endswith(".py") and name not in SKIP_FILES:
                yield os.path.join(base, name)


def extract():
    """{English text: [file:line, ...]} of every marked text."""
    texts = {}
    for path in source_files():
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name not in MARKERS:
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.strip():
                where = f"{os.path.relpath(path, ROOT)}:{node.lineno}"
                texts.setdefault(arg.value, []).append(where)
    return texts


def catalog_path(code):
    return os.path.join(SRC, "locales", f"{code}.json")


def load(code):
    try:
        with open(catalog_path(code), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(code, data):
    os.makedirs(os.path.dirname(catalog_path(code)), exist_ok=True)
    texts = extract()
    order = {i18n.key(t): n for n, t in enumerate(sorted(texts))}
    data = dict(sorted(data.items(), key=lambda kv: (order.get(kv[0], 1 << 30), kv[0])))
    with open(catalog_path(code), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")


def problems(code, texts=None):
    """(missing English texts, [(English, translation, why)] broken entries)."""
    texts = texts if texts is not None else extract()
    data = load(code)
    missing, broken = [], []
    for text in sorted(texts):
        tr_text = data.get(i18n.key(text))
        if not tr_text:
            missing.append(text)
            continue
        if i18n.placeholders(tr_text) != i18n.placeholders(text):
            broken.append((text, tr_text, "placeholders differ"))
        elif text.count("\n") and not tr_text.count("\n"):
            broken.append((text, tr_text, "line breaks lost"))
        elif text.count("<") != tr_text.count("<"):
            broken.append((text, tr_text, "markup differs"))
    return missing, broken


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "check"
    texts = extract()
    if cmd == "extract":
        json.dump({i18n.key(t): t for t in sorted(texts)}, sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    if cmd == "missing":
        missing, broken = problems(argv[2], texts)
        out = {i18n.key(t): t for t in missing}
        out.update({i18n.key(t): t for t, _, _ in broken})
        json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    if cmd == "merge":
        code, path = argv[2], argv[3]
        with open(path, encoding="utf-8") as f:
            new = json.load(f)
        data = load(code)
        keys = {i18n.key(t) for t in texts}
        unknown = [k for k in new if k not in keys]
        data.update({k: v for k, v in new.items() if k in keys and isinstance(v, str) and v})
        save(code, data)
        print(f"{code}: {len(new) - len(unknown)} merged, {len(unknown)} unknown keys ignored")
        return 0
    if cmd == "prune":
        keys = {i18n.key(t) for t in texts}
        for code in i18n.LANGUAGES:
            if code == i18n.SOURCE:
                continue
            data = load(code)
            kept = {k: v for k, v in data.items() if k in keys}
            if len(kept) != len(data):
                save(code, kept)
                print(f"{code}: {len(data) - len(kept)} dropped")
        return 0
    if cmd == "check":
        bad = 0
        print(f"{len(texts)} texts, {sum(len(t) for t in texts)} characters")
        for code in i18n.LANGUAGES:
            if code == i18n.SOURCE:
                continue
            missing, broken = problems(code, texts)
            print(f"{code}: {len(texts) - len(missing)}/{len(texts)} translated, {len(broken)} broken")
            for text, tr_text, why in broken[:10]:
                print(f"   {why}: {text[:60]!r} -> {tr_text[:60]!r}")
            bad += len(missing) + len(broken)
        return 1 if bad else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
