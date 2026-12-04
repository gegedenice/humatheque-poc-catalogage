"""Migration des règles d'avant le 04/12 : socle commun + variantes → un modèle de notice
complet par variante (`notice/<variante>.yaml`).

Travaille sur le YAML brut (aucune règle interprétée) : zones du socle dans l'ordre, celles
que la variante remplace mises à sa place, celles qu'elle retire enlevées, celles qu'elle
ajoute à la suite ; le rendu des autorités du socle est recopié dans chaque modèle. Les
anciens fichiers sont archivés (`archives/<horodatage>-socle/`) puis retirés. Idempotent.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import yaml

from humatheque.regles.chargement import DOSSIER_NOTICES, ENTETE_NOTICE

ANCIEN_SOCLE = "notice/socle.yaml"
ANCIENNES_VARIANTES = "notice/variantes"


def fusionner_socle(dossier: Path) -> list[str]:
    """Rend les opérations faites (vide si rien à migrer)."""
    socle_f = dossier / ANCIEN_SOCLE
    if not socle_f.exists():
        return []
    socle = yaml.safe_load(socle_f.read_text(encoding="utf-8")) or {}
    zones_socle = list(socle.get("zones") or [])
    rendus = dict(socle.get("rendus") or {})
    faites = []
    for f in sorted((dossier / ANCIENNES_VARIANTES).glob("*.yaml")):
        v = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        nom = str(v.get("variante") or f.stem)
        cible = dossier / DOSSIER_NOTICES / f"{nom}.yaml"
        if cible.exists():
            continue
        retirer = {str(i) for i in v.get("retirer") or []}
        remplacer = {str(z.get("id")): z for z in v.get("remplacer") or []}
        zones = [remplacer.get(str(z.get("id")), z) for z in zones_socle if str(z.get("id")) not in retirer]
        zones += list(v.get("ajouter") or [])
        zones.sort(key=lambda z: str(z.get("zone")))  # ordre de la notice (tri stable)
        donnees = {"notice": nom, "libelle": v.get("libelle") or nom}
        if v.get("description"):
            donnees["description"] = v["description"]
        donnees |= {"rendus": rendus, "zones": zones}
        cible.write_text(ENTETE_NOTICE + "\n" + yaml.safe_dump(donnees, allow_unicode=True, sort_keys=False, width=110),
                         encoding="utf-8")
        faites.append(f"{ANCIEN_SOCLE} + {f.relative_to(dossier).as_posix()} → {cible.relative_to(dossier).as_posix()}")
    archive = dossier / "archives" / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-socle") / "notice"
    archive.mkdir(parents=True, exist_ok=True)
    shutil.move(str(socle_f), str(archive / "socle.yaml"))
    if (dossier / ANCIENNES_VARIANTES).is_dir():
        shutil.move(str(dossier / ANCIENNES_VARIANTES), str(archive / "variantes"))
    faites.append(f"socle et variantes archivés dans {archive.parent.relative_to(dossier).as_posix()}")
    return faites
