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
# A gene symbol or protein name that is later put into a UniProt search query.
_GENE = re.compile(r"[\w.\-/+;]{1,64}")
MAX_WIKI_TITLE = 200


def peptide(seq: str) -> str:
    s = (seq or "").strip()
    if not _PEPTIDE.fullmatch(s):
        raise ValueError("Peptide must be 1-100 amino-acid letters (no modifications or punctuation).")
    return s


def accession(protein_group: str) -> str:
    """Validate the leading accession of a protein group (the part before ';'). Returns it as given."""
    a = (protein_group or "").split(";")[0].strip()
    core = re.sub(r"^(crap|cont)[-_]?", "", a, flags=re.I) or a
    if not _ACCESSION.fullmatch(core):
        raise ValueError("Not a valid protein accession.")
    return a


def accession_token(acc: str) -> bool:
    """True when an already-cleaned accession is safe to put into an outbound URL."""
    return bool(_ACCESSION.fullmatch(acc or ""))


def gene(g: str) -> str:
    s = (g or "").strip()
    if not _GENE.fullmatch(s):
        raise ValueError("Not a valid gene symbol.")
    return s


def wiki_title(title: str) -> str:
    t = (title or "").strip()
    if len(t) > MAX_WIKI_TITLE or _CONTROL.search(t):
        raise ValueError(f"Title must be at most {MAX_WIKI_TITLE} characters with no control characters.")
    return t


def collision_energy(ce: float) -> float:
    if not math.isfinite(ce) or not 0 <= ce <= 100:
        raise ValueError("ce must be a number from 0 to 100.")
    return ce
