"""Notice d'autorité IdRef d'un PPN, pour aider le catalogueur à choisir parmi les
PPN proposés par idref-linker (décision du 30/11).

Lecture de l'export public UNIMARC/XML (`https://www.idref.fr/{ppn}.xml`,
configurable : IDREF_NOTICE_URL) : forme retenue (200), dates (103), note
biographique (340) et sources consultées (810, ajoutée le 04/12). Affichage seulement : aucune décision n'en dépend, rien
n'est inscrit dans le dossier. Mise en cache par l'application (store)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import httpx
from pydantic import BaseModel, Field

PPN = re.compile(r"^\d{8}[\dXx]$")


class NoticeIdref(BaseModel):
    ppn: str
    url: str = ""
    forme: str | None = Field(None, description="200 : $a, $b (et $f)")
    dates: str | None = Field(None, description="103 : $a naissance, $b mort")
    notes: list[str] = Field(default_factory=list, description="340 $a : note biographique")
    sources: list[str] = Field(default_factory=list, description="810 : source consultée ($a) et information trouvée ($b)")
    erreur: str | None = None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _champs(racine: ET.Element, etiquette: str) -> list[dict[str, list[str]]]:
    """Zones `etiquette` d'une notice MARCXML (avec ou sans espace de noms) → {code: [valeurs]}."""
    zones = []
    for df in racine.iter():
        if _local(df.tag) == "datafield" and df.get("tag") == etiquette:
            sz: dict[str, list[str]] = {}
            for s in df:
                if _local(s.tag) == "subfield" and (s.text or "").strip():
                    sz.setdefault(s.get("code", ""), []).append(s.text.strip())
            zones.append(sz)
    return zones


def _date(v: str) -> str:
    """103 $a / $b : AAAAMMJJ ou AAAA (points pour l'inconnu) → AAAA."""
    v = v.strip()
    return v[:4] if len(v) >= 4 else v


def analyser(ppn: str, xml: str | bytes, url: str = "") -> NoticeIdref:
    racine = ET.fromstring(xml)
    n = NoticeIdref(ppn=ppn, url=url)
    for z in _champs(racine, "200")[:1]:
        nom = ", ".join(x for x in (" ".join(z.get("a", [])), " ".join(z.get("b", []))) if x)
        n.forme = nom + (f" ({' '.join(z['f'])})" if z.get("f") else "") or None
    for z in _champs(racine, "103")[:1]:
        naissance, mort = (_date(z["a"][0]) if z.get("a") else ""), (_date(z["b"][0]) if z.get("b") else "")
        n.dates = f"{naissance}-{mort}".strip("-") or None
    n.notes = [" ".join(z["a"]) for z in _champs(racine, "340") if z.get("a")]
    n.sources = [" : ".join(x for x in (" ".join(z.get("a", [])), " ".join(z.get("b", []))) if x)
                 for z in _champs(racine, "810") if z.get("a") or z.get("b")]
    return n


def lire(ppn: str, modele_url: str, client: httpx.Client | None = None, timeout: float = 10) -> NoticeIdref:
    """Notice IdRef du PPN ; une erreur (réseau, HTTP, XML) est rendue dans `erreur`, jamais levée."""
    ppn = ppn.strip()
    if not PPN.match(ppn):
        return NoticeIdref(ppn=ppn, erreur="PPN invalide")
    url = modele_url.format(ppn=ppn)
    try:
        r = (client or httpx.Client()).get(url, timeout=timeout, follow_redirects=True)
        r.raise_for_status()
        return analyser(ppn, r.content, url)
    except (httpx.HTTPError, ET.ParseError) as e:
        return NoticeIdref(ppn=ppn, url=url, erreur=f"notice IdRef indisponible ({type(e).__name__})")
