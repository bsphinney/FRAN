"""Input checks for the routes that reach an outside service (Koina, UniProt, NCBI, Unipept,
Wikipedia). Each returns the cleaned value or raises ValueError; app/main.py turns that into a 400.
Nothing here touches the network or the database.
"""
from __future__ import annotations

import math
import re

# Stripped peptide sequence: letters only (the corpus also carries B/J/X/U/O). 100 covers every
# peptide the pipelines report (the longest are ~60) and bounds what goes into a Koina request.
_PEPTIDE = re.compile(r"[A-Za-z]{1,100}")
# The leading accession of a protein group as the front end sends it (after the cRAP-/Cont_ prefix is
# stripped): UniProt (P12345, P12345-2, A0A024R161), RefSeq (XP_012345.1), GenBank (KAB1234567.1),
# an entry name or a custom-FASTA id. Deliberately the URL-safe TOKEN shape, not the strict UniProt
# accession regex: the strict one would 400 the RefSeq / custom ids the site itself links to.
_ACCESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
MAX_WIKI_TITLE = 200
# Ids and names that the corpus serves come from custom FASTAs and can hold almost anything
# (">AigG1_G1-10|6666666.879387.peg.1010", "Na(+)/H(+)", "5'-3'"). A route that serves database data
# therefore never rejects on SHAPE, only on size and control characters; whether an id is safe to send
# to an outside service is decided where that call is made (accession_token, uniprot_phrase).
MAX_PROTEIN_GROUP = 20000   # longest group in the corpus on 2026-12-15: 4,187 characters
MAX_GENE = 5000             # longest gene value in the corpus on 2026-12-15: 1,316 characters
MAX_UNIPROT_TERM = 300      # the longest term put into an outside UniProt search


def peptide(seq: str) -> str:
    s = (seq or "").strip()
    if not _PEPTIDE.fullmatch(s):
        raise ValueError("Peptide must be 1-100 amino-acid letters (no modifications or punctuation).")
    return s


def protein_group(pg: str) -> str:
    """Request-level check for a protein group id: size and control characters only."""
    s = pg or ""
    if len(s) > MAX_PROTEIN_GROUP or _CONTROL.search(s):
        raise ValueError(f"Protein group must be at most {MAX_PROTEIN_GROUP} characters with no control characters.")
    return s


def accession_token(acc: str) -> bool:
    """True when an already-cleaned accession is safe to put into an outbound URL."""
    return bool(_ACCESSION.fullmatch(acc or ""))


def gene(g: str) -> str:
    """Request-level check for a gene value: size and control characters only."""
    s = g or ""
    if len(s) > MAX_GENE or _CONTROL.search(s):
        raise ValueError(f"Gene must be at most {MAX_GENE} characters with no control characters.")
    return s


def uniprot_phrase(term: str) -> str | None:
    """A term as a double-quoted UniProt query phrase (backslash and double quote escaped), or None
    when it cannot be sent safely (empty, too long, control characters)."""
    t = (term or "").strip()
    if not t or len(t) > MAX_UNIPROT_TERM or _CONTROL.search(t):
        return None
    return '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"'


def wiki_title(title: str) -> str:
    t = (title or "").strip()
    if len(t) > MAX_WIKI_TITLE or _CONTROL.search(t):
        raise ValueError(f"Title must be at most {MAX_WIKI_TITLE} characters with no control characters.")
    return t


def collision_energy(ce: float) -> float:
    if not math.isfinite(ce) or not 0 <= ce <= 100:
        raise ValueError("ce must be a number from 0 to 100.")
    return ce
