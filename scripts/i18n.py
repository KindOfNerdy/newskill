"""Maintain the translations (run from the repository root).

    python scripts/i18n.py update     # collect texts from code and templates, merge into translations/*/messages.po
    python scripts/i18n.py compile    # build the .mo files the app loads (the Docker build does this itself)
    python scripts/i18n.py check      # fail if a text has no translation or a translation is marked fuzzy

English is the source language: texts in code and templates are English, translations/de holds the German ones.
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POT = os.path.join(ROOT, "messages.pot")
DIR = os.path.join(ROOT, "translations")


def _babel(*args):
    subprocess.run([sys.executable, "-m", "babel.messages.frontend", *args], cwd=ROOT, check=True)


def update():
    _babel("extract", "-F", "babel.cfg", "-k", "_l", "--no-location", "--sort-output", "--no-wrap",
           "--project", "Newskill", "--version", "", "-o", POT, ".")
    _babel("update", "-i", POT, "-d", DIR, "--no-fuzzy-matching", "--no-wrap", "--ignore-pot-creation-date")
    os.remove(POT)
    # keep the files free of placeholder header lines and of dates that change on every run
    drop = ("Report-Msgid-Bugs-To", "POT-Creation-Date", "PO-Revision-Date", "Last-Translator", "Language-Team", "Generated-By")
    for lang in os.listdir(DIR):
        path = os.path.join(DIR, lang, "LC_MESSAGES", "messages.po")
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            lines = [line for line in f if not line.startswith(tuple(f'"{key}:' for key in drop))]
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)


def compile_():
    _babel("compile", "-d", DIR)


def check():
    from babel.messages import pofile
    bad = []
    for lang in sorted(os.listdir(DIR)):
        path = os.path.join(DIR, lang, "LC_MESSAGES", "messages.po")
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            catalog = pofile.read_po(f)
        for msg in catalog:
            if not msg.id:
                continue
            strings = msg.string if isinstance(msg.string, (tuple, list)) else [msg.string]
            if msg.fuzzy or not all(strings):
                bad.append(f"{lang}: {msg.id if isinstance(msg.id, str) else msg.id[0]}")
    if bad:
        sys.exit("Missing or fuzzy translations:\n  " + "\n  ".join(bad))
    print("All texts are translated.")


if __name__ == "__main__":
    {"update": update, "compile": compile_, "check": check}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: sys.exit(__doc__))()
