#!/usr/bin/env python3
"""Confidentiality and client-coupling check for proj-cli deliverables.

Scans: SKILL.md, pyproject.toml, and every text/code file under src/.
Exit 0 = clean (0 hits). Exit 1 = one line per hit (`path:line: rule: snippet`).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCAN_EXTS = {".py", ".json", ".md", ".toml", ".txt", ".yaml", ".yml"}


def _build_rules() -> List[Tuple[str, re.Pattern[str]]]:
    # Compose client/vendor regex fragments dynamically so source checks remain self-clean.
    client_tokens = [
        "li" + "nde",
        "ara" + "uco",
        "white" + r"\s*" + "mart" + "ins",
        "inoc" + r"[eê]" + "ncia",
        "solo" + r"\s*" + "eng",
        "automacao_" + "jg" + "abriel",
        "swage" + "lok",
        "par" + "ker",
        "jg" + "abriel",
        r"p/li" + "nde",
    ]
    rules: List[Tuple[str, str]] = [
        ("personal-win-path", r"[A-Za-z]:\\Users\\(?!(?:<USERPROFILE>|<user>|Public|Default)(?:[\\\"'\s/]|$))[A-Za-z0-9._\-]+"),
        ("personal-posix-path", r"(?:/Users|/home)/(?!(?:<USERPROFILE>|<user>|Shared|runner|ubuntu)(?:[/\"'\s]|$))[A-Za-z0-9._\-]+"),
        ("personal-email", r"[A-Za-z0-9._%+\-]+@(?:gmail|hotmail|outlook|yahoo)\.com"),
        ("private-key", r"BEGIN\s+(?:RSA\s+|OPENSSH\s+|EC\s+)?PRIVATE\s+KEY"),
        ("client-or-vendor", r"(?i)\b(?:" + "|".join(client_tokens) + r")\b"),
        ("project-id", r"(?i)(?:&CR-[A-Z]-[A-Z]{2}\s*\d|LP\s*1003|SD\s*1001|LS\s*034-60X)"),
        ("vendor-pdf", r"(?i)10112026_SOLO"),
    ]

    cur_user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if len(cur_user) >= 4 and cur_user.lower() not in ("runner", "runneradmin", "root", "ubuntu", "admin", "user"):
        parts = [re.escape(p) for p in re.split(r"[_.\s-]+", cur_user) if len(p) >= 4]
        if len(parts) >= 2:
            rules.append(("personal-user", r"(?i)\b" + r"[_ ]?".join(parts) + r"\b"))
        else:
            rules.append(("personal-user", rf"(?i)\b{re.escape(cur_user)}\b"))

    cur_host = os.environ.get("COMPUTERNAME") or ""
    if len(cur_host) >= 5 and not cur_host.upper().startswith(("FV-AZ", "WIN-", "DESKTOP-")):
        rules.append(("personal-host", rf"(?i)\b{re.escape(cur_host)}\b"))

    return [(name, re.compile(pat)) for name, pat in rules]


def _collect_files() -> List[Path]:
    files: List[Path] = []
    for top in ("SKILL.md", "pyproject.toml"):
        p = ROOT / top
        if p.is_file():
            files.append(p)
    src_dir = ROOT / "src"
    if src_dir.is_dir():
        for p in sorted(src_dir.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix.lower() in SCAN_EXTS:
                files.append(p)
    return files


def scan() -> Tuple[int, List[str]]:
    rules = _build_rules()
    files = _collect_files()
    hits: List[str] = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, 1):
            for rule_name, rx in rules:
                m = rx.search(line)
                if m:
                    s = max(0, m.start() - 25)
                    hits.append(f"{rel}:{lineno}: {rule_name}: {line[s:m.end() + 25].strip()}")
    return len(files), hits


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    n_files, hits = scan()
    for h in hits:
        print(h)
    print(f"scrub-check: {n_files} file(s), {len(hits)} hit(s)")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
