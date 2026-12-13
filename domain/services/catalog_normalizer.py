"""Normalización determinista de títulos de obras y nombres de personas al alta.

Se aplica automáticamente al crear obras (`SqlWorkRepository.create`) y personas
(`SqlPersonRepository.create`) para evitar que entren títulos con formato MARC21/ISBD,
autor/tonalidad pegados o nombres de personas con prefijos de rol, `@CPDL` o MAYÚSCULAS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_NOTE_MAP = {
    "c": "C", "d": "D", "e": "E", "f": "F", "g": "G", "a": "A", "b": "B", "h": "B",
    "do": "C", "re": "D", "ré": "D", "mi": "E", "fa": "F", "sol": "G", "la": "A", "si": "B",
}
_ACC_MAP = {
    "": "", "#": "♯", "♯": "♯", "sharp": "♯", "sostenido": "♯", "dièse": "♯", "diese": "♯",
    "b": "♭", "♭": "♭", "flat": "♭", "bemol": "♭", "bémol": "♭",
}
_MODE_MAP = {
    "major": "major", "mayor": "major", "majeur": "major", "dur": "major",
    "minor": "minor", "menor": "minor", "mineur": "minor", "moll": "minor",
}

_KEY_RE = re.compile(
    r"\b(?:in|en)\s+(do|re|r[eé]|mi|fa|sol|la|si|[A-Ga-g])"
    r"(?:\s*[-]?\s*(flat|sharp|bemol|b[eé]mol|sostenido|di[eè]se|♭|♯|#))?"
    r"\s+(major|minor|mayor|menor|majeur|mineur)\b",
    re.IGNORECASE,
)
_KEY_TAIL_RE = re.compile(
    r"(?:\s*[-–—]\s*|\s*\(\s*)(?:in|en)\s+(?:do|re|r[eé]|mi|fa|sol|la|si|[A-Ga-g])"
    r"(?:\s*[-]?\s*(?:flat|sharp|bemol|b[eé]mol|sostenido|di[eè]se|♭|♯|#))?"
    r"\s+(?:major|minor|mayor|menor|majeur|mineur)\s*\)?\s*$",
    re.IGNORECASE,
)
_INST_TAIL_RE = re.compile(
    r"\s*[:;]\s*(?:para|per\s+a|for|pour)\s+([^:;.\[\]]{3,80})\.?\s*$",
    re.IGNORECASE,
)

_CPDL_AT_RE = re.compile(
    r"\s*@[a-zA-Z0-9_]+(?:\s+(?:author|era|composer|publisher|tenor|bass|soprano|alto|priest|monk|king|duke|bishop|poet|organist|violinist|pianist|jr|sr|the\s+\w+))?\s*",
    re.IGNORECASE,
)
_ROLE_PREFIX_RE = re.compile(
    r"^(?:composer|arranger|editor|transcriber|lyricist|librettist|music\s+by|arranged\s+by|edited\s+by|by)\s*[:\-]?\s+",
    re.IGNORECASE,
)
_PAREN_DATES_RE = re.compile(
    r"\s*\(\s*(?:(?:b\.|c\.|ca\.|fl\.)\s*)?(1[0-9]{3}|20[0-2][0-9])\s*[-–—]\s*(1[0-9]{3}|20[0-2][0-9])?\s*\)\s*$"
)
_MOJIBAKE_RE = re.compile(r"[ÃÂÐÑ][\x80-\xbf]|ãã|Â½|1⁄2")
_ROMAN_RE = re.compile(r"^(?:I|II|III|IV|V|VI|VII|VIII|IX|X)$")
_PARTICLES = {
    "da", "de", "del", "della", "di", "du", "la", "le", "van", "von",
    "zu", "zum", "zur", "y", "e", "d'", "l'",
}


@dataclass(frozen=True)
class NormalizedWorkFields:
    title: str
    song_name: str | None
    subtitle: str | None
    musical_key: str | None
    instrumentation: str | None


@dataclass(frozen=True)
class NormalizedPersonFields:
    name: str
    birth_year: str | None
    death_year: str | None


def extract_musical_key(text: str | None) -> str | None:
    m = _KEY_RE.search(text or "")
    if not m:
        return None
    note = _NOTE_MAP.get(m.group(1).lower())
    acc = _ACC_MAP.get((m.group(2) or "").lower(), "")
    mode = _MODE_MAP.get(m.group(3).lower())
    if note and mode:
        return f"{note}{acc} {mode}"
    return None


def _strip_composer(title: str, composer: str | None) -> str:
    name = (composer or "").strip()
    if not name or len(name) < 4:
        return title
    low_title = title.lower()
    candidates = [name]
    parts = name.split()
    if len(parts) >= 2 and len(parts[-1]) >= 4:
        candidates.append(parts[-1])
    out = title
    for idx, cand in enumerate(candidates):
        if cand.lower() not in low_title:
            continue
        esc = re.escape(cand)
        out2 = re.sub(rf"\s+[-–—|]\s+{esc}\s*$", "", out, flags=re.IGNORECASE).strip()
        if len(out2) >= 3:
            out = out2
        if idx == 0:
            out2 = re.sub(rf"^{esc}\s*[-–—:|]\s+", "", out, flags=re.IGNORECASE).strip()
            if len(out2) >= 3:
                out = out2
    return out


def normalize_work_fields(
    title: str,
    *,
    song_name: str | None = None,
    subtitle: str | None = None,
    musical_key: str | None = None,
    instrumentation: str | None = None,
    composer_name: str | None = None,
    origin: str | None = None,
) -> NormalizedWorkFields:
    orig_title = (title or "").strip()
    if not orig_title:
        return NormalizedWorkFields(
            title=orig_title,
            song_name=song_name,
            subtitle=subtitle,
            musical_key=musical_key,
            instrumentation=instrumentation,
        )

    out_title = orig_title
    out_sub = (subtitle or "").strip() or None
    out_inst = (instrumentation or "").strip() or None
    out_key = (musical_key or "").strip() or None

    if not out_key:
        out_key = extract_musical_key(out_title)

    if "::" in out_title or ": :" in out_title:
        parts = [p.strip(" []") for p in re.split(r"\s*:\s*:\s*", out_title, maxsplit=1)]
        main = parts[0].strip(" ,;:/.-")
        rest = parts[1].strip(" .") if len(parts) > 1 else ""
        if main:
            out_title = main
        if rest:
            m_inst = _INST_TAIL_RE.search(rest)
            if m_inst:
                if not out_inst:
                    out_inst = m_inst.group(1).strip(" .")[:120]
                rest = rest[: m_inst.start()].strip(" :;.,")
            elif re.match(r"^(?:para|per\s+a|for|pour)\s+", rest, re.IGNORECASE):
                if not out_inst:
                    out_inst = re.sub(r"^(?:para|per\s+a|for|pour)\s+", "", rest, flags=re.IGNORECASE).strip(" .")[:120]
                rest = ""
            if rest and not out_sub:
                out_sub = rest[:255]

    if out_title.startswith("[") and out_title.endswith("]") and "[" not in out_title[1:-1]:
        out_title = out_title[1:-1].strip()

    m_inst2 = _INST_TAIL_RE.search(out_title)
    if m_inst2:
        cand_title = out_title[: m_inst2.start()].strip(" :;.-")
        if len(cand_title) >= 4:
            if not out_inst:
                out_inst = m_inst2.group(1).strip(" .")[:120]
            out_title = cand_title

    out_title = _strip_composer(out_title, composer_name)

    m_kt = _KEY_TAIL_RE.search(out_title)
    if m_kt:
        cand_title = out_title[: m_kt.start()].strip(" :;.-")
        if len(cand_title) >= 4:
            out_title = cand_title

    out_title = re.sub(r"\s+", " ", out_title).strip()
    out_title = re.sub(r"\s*/\s*$", "", out_title).strip()
    origin_up = (origin or "").upper()
    if (
        origin_up in {"BNE", "BNE_BDH", "MDC_CAT"}
        and out_title.endswith(".")
        and len(out_title) >= 5
        and not out_title.endswith("...")
        and not re.search(
            r"\b(?:op|no|nr|vol|bwv|kv|hob|st|jr|sr|bros|coll|clav|regt|ed|arr|trans|trad|[A-Z])\.$",
            out_title,
            re.IGNORECASE,
        )
    ):
        out_title = out_title[:-1].strip()

    if not out_title:
        out_title = orig_title

    out_song_name = (song_name or "").strip() or None
    if out_title != orig_title and not out_song_name:
        out_song_name = orig_title[:512]

    return NormalizedWorkFields(
        title=out_title[:512],
        song_name=out_song_name,
        subtitle=out_sub,
        musical_key=out_key,
        instrumentation=out_inst,
    )


def _smart_title_case(s: str) -> str:
    tokens = s.split()
    out = []
    for i, tok in enumerate(tokens):
        if _ROMAN_RE.match(tok) or re.match(r"^[A-Z]\.$", tok):
            out.append(tok)
        elif i > 0 and tok.lower() in _PARTICLES:
            out.append(tok.lower())
        else:
            out.append(tok.capitalize())
    return " ".join(out)


def normalize_person_fields(
    name: str,
    *,
    birth_year: str | None = None,
    death_year: str | None = None,
) -> NormalizedPersonFields:
    s = (name or "").strip()
    out_birth = (birth_year or "").strip() or None
    out_death = (death_year or "").strip() or None
    if not s:
        return NormalizedPersonFields(name=s, birth_year=out_birth, death_year=out_death)

    if "http://" in s.lower() or "https://" in s.lower() or "http //" in s.lower() or _MOJIBAKE_RE.search(s):
        return NormalizedPersonFields(name=s, birth_year=out_birth, death_year=out_death)
    if re.search(r"[ØÙÐÑ]{2,}", s):
        return NormalizedPersonFields(name=s, birth_year=out_birth, death_year=out_death)

    if "@" in s and " " in s and not re.search(r"\S+@\S+\.\S+", s):
        s2 = _CPDL_AT_RE.sub(" ", s)
        s2 = re.sub(r"\s+", " ", s2).strip()
        if len(s2) >= 4:
            s = s2

    if not re.match(r"^by\s+(?:permission|courtesy|request|the|a|an)\b", s, re.IGNORECASE):
        s2 = _ROLE_PREFIX_RE.sub("", s).strip()
        if len(s2) >= 3 and len(s2.split()) <= 4:
            s = s2

    m = _PAREN_DATES_RE.search(s)
    if m:
        cand = s[: m.start()].strip(" ,;:-")
        if len(cand) >= 4:
            if not out_birth:
                out_birth = m.group(1)
            if not out_death and m.group(2):
                out_death = m.group(2)
            s = cand

    s = re.sub(r"^[\s/,:;\-]+|[\s/,:;\-]+$", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()

    if len(s) >= 6 and " " in s and s.isupper() and not any(ch.isdigit() for ch in s):
        s = _smart_title_case(s)

    return NormalizedPersonFields(name=s[:1024], birth_year=out_birth, death_year=out_death)
