"""Chargement des règles (SPEC §8) : `regles/*.yaml` (PyYAML).

`construire` lit des textes YAML (fichiers ou brouillons de l'interface) :
une erreur de syntaxe ou de structure lève `ReglesInvalides` avec le fichier
et la ligne, sans rien deviner.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from humatheque.config import Reglages, reglages as reglages_par_defaut
from humatheque.regles.modeles import (
    EtapePipeline, FamilleAlerte, ModeleNotice, Regles, ScriptConversion, Variable, ZoneRegle,
)

FICHIER_VARIABLES = "variables.yaml"
FICHIER_PIPELINE = "pipeline.yaml"
FICHIER_ALERTES = "alertes.yaml"
DOSSIER_NOTICES = "notice"  # un fichier par modèle de notice (décision du 04/12)
ENTETE_NOTICE = """\
# Modèle de notice (studio, onglet « Notice UNIMARC ») : toutes les zones de la
# notice, champ par champ. Fichier écrit par le studio ; un nouveau modèle se crée
# en dupliquant celui-ci. Chaque zone a un identifiant, une étiquette, des
# indicateurs et des sous-zones configurables :
#   constante | variable (attribut) | parties (composition) | autorite (rendu)
#   prefixe, suffixe ; liste : repeter | joindre (separateur, dernier)
#   si_absente : omettre | repli (valeur) | verification (humaine)
# rendus : mode de rendu d'une autorité selon son type (personne, organisme).
"""
DOSSIER_CONVERSIONS = "conversions"


class ReglesInvalides(Exception):
    """Fichier de règles illisible : liste de (fichier, ligne, message)."""

    def __init__(self, problemes: list[tuple[str, str, str]]) -> None:
        self.problemes = problemes
        super().__init__("; ".join(f"{f} {l} : {m}".replace("  ", " ") for f, l, m in problemes))




def fichiers_regles(dossier: Path) -> list[str]:
    """Chemins relatifs des fichiers de règles, dans l'ordre de lecture."""
    notices = sorted(p.relative_to(dossier).as_posix() for p in (dossier / DOSSIER_NOTICES).glob("*.yaml"))
    conversions = sorted(p.relative_to(dossier).as_posix() for p in (dossier / DOSSIER_CONVERSIONS).glob("*.yaml"))
    return [FICHIER_VARIABLES, FICHIER_PIPELINE, FICHIER_ALERTES, *notices, *conversions]


def lire_textes(dossier: Path) -> dict[str, str]:
    if not dossier.is_dir():
        raise ReglesInvalides([(str(dossier), "", "dossier des règles introuvable (REGLES_DIR)")])
    textes = {}
    for rel in fichiers_regles(dossier):
        chemin = dossier / rel
        if not chemin.exists():
            raise ReglesInvalides([(rel, "", "fichier manquant")])
        textes[rel] = chemin.read_text(encoding="utf-8")
    return textes


def _yaml(rel: str, texte: str) -> Any:
    try:
        return yaml.safe_load(texte)
    except yaml.YAMLError as e:
        marque = getattr(e, "problem_mark", None)
        ligne = f"ligne {marque.line + 1}" if marque else ""
        raise ReglesInvalides([(rel, ligne, f"YAML invalide : {getattr(e, 'problem', None) or e}")]) from e


def _attendu(rel: str, condition: bool, message: str, problemes: list) -> bool:
    if not condition:
        problemes.append((rel, "", message))
    return condition


def _erreurs_pydantic(rel: str, lieu: str, e: ValidationError) -> list[tuple[str, str, str]]:
    return [(rel, lieu, f"{'.'.join(str(x) for x in err['loc'])} : {err['msg']}") for err in e.errors()]


def _empreinte(textes: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(textes):
        h.update(rel.encode() + b"\0" + textes[rel].encode("utf-8") + b"\0")
    return h.hexdigest()[:12]


def _zones(rel: str, brutes: list, origine: str, problemes: list) -> list[ZoneRegle]:
    zones = []
    for i, z in enumerate(brutes, start=1):
        try:
            zones.append(ZoneRegle.model_validate({**(z or {}), "origine": origine}))
        except ValidationError as e:
            problemes += _erreurs_pydantic(rel, f"zone {i} ({(z or {}).get('id', '?')})", e)
    return zones


def construire(textes: dict[str, str], *, emplacement: str) -> Regles:
    problemes: list[tuple[str, str, str]] = []

    # --- variables.yaml
    brut = _yaml(FICHIER_VARIABLES, textes.get(FICHIER_VARIABLES, ""))
    variables: dict[str, Variable] = {}
    if _attendu(FICHIER_VARIABLES, isinstance(brut, dict), "dictionnaire des variables attendu", problemes):
        for nom, v in brut.items():
            try:
                variables[str(nom)] = Variable.model_validate({**(v or {}), "nom": str(nom)})
            except ValidationError as e:
                problemes += _erreurs_pydantic(FICHIER_VARIABLES, str(nom), e)

    # --- pipeline.yaml
    brut = _yaml(FICHIER_PIPELINE, textes.get(FICHIER_PIPELINE, ""))
    communes: dict[str, list[str]] = {}
    etapes: dict[str, EtapePipeline] = {}
    if _attendu(FICHIER_PIPELINE, isinstance(brut, dict) and isinstance(brut.get("etapes"), dict),
                "clés communes et etapes attendues", problemes):
        communes = {str(k): [str(x) for x in (v or [])] for k, v in (brut.get("communes") or {}).items()}
        for nom, e in brut["etapes"].items():
            try:
                etapes[str(nom)] = EtapePipeline.model_validate({**(e or {}), "id": str(nom)})
            except ValidationError as err:
                problemes += _erreurs_pydantic(FICHIER_PIPELINE, f"étape {nom}", err)

    # --- alertes.yaml
    brut = _yaml(FICHIER_ALERTES, textes.get(FICHIER_ALERTES, "")) or {}
    alertes: dict[str, FamilleAlerte] = {}
    if _attendu(FICHIER_ALERTES, isinstance(brut, dict) and isinstance(brut.get("familles") or {}, dict),
                "clé familles attendue", problemes):
        for code, v in (brut.get("familles") or {}).items():
            try:
                alertes[str(code)] = FamilleAlerte.model_validate(v or {"libelle": str(code)})
            except ValidationError as err:
                problemes += _erreurs_pydantic(FICHIER_ALERTES, str(code), err)

    # --- notice/*.yaml : un modèle de notice complet par fichier
    notices: dict[str, ModeleNotice] = {}
    for rel in sorted(k for k in textes if k.startswith(DOSSIER_NOTICES + "/") and k.count("/") == 1):
        m = _yaml(rel, textes[rel])
        if not _attendu(rel, isinstance(m, dict) and m.get("notice") and isinstance(m.get("zones") or [], list),
                        "clés notice et zones attendues", problemes):
            continue
        nom = str(m["notice"])
        try:
            modele = ModeleNotice.model_validate({
                **{k: x for k, x in m.items() if k not in ("zones", "rendus")}, "notice": nom, "fichier": rel,
                "rendus": {str(k): str(v) for k, v in (m.get("rendus") or {}).items()},
                "zones": _zones(rel, m.get("zones") or [], nom, problemes)})
        except ValidationError as e:
            problemes += _erreurs_pydantic(rel, "", e)
            continue
        if nom in notices:
            problemes.append((rel, "", f"modèle de notice « {nom} » déjà défini dans {notices[nom].fichier}"))
        notices[nom] = modele

    # --- conversions/*.yaml (scripts de conversion, décision du 03/12)
    conversions: dict[str, ScriptConversion] = {}
    for rel in sorted(k for k in textes if k.startswith(DOSSIER_CONVERSIONS + "/")):
        c = _yaml(rel, textes[rel])
        if not _attendu(rel, isinstance(c, dict) and c.get("conversion") and isinstance(c.get("operations"), list),
                        "clés conversion et operations attendues", problemes):
            continue
        nom = str(c["conversion"])
        try:
            conversions[nom] = ScriptConversion.model_validate(
                {**{k: x for k, x in c.items() if k != "conversion"}, "id": nom, "fichier": rel})
        except ValidationError as e:
            problemes += _erreurs_pydantic(rel, "", e)

    if problemes:
        raise ReglesInvalides(problemes)
    return Regles(variables=variables, communes=communes, etapes=etapes, notices=notices,
                  alertes=alertes, conversions=conversions,
                  emplacement=emplacement, horodatage=datetime.now(UTC), empreinte=_empreinte(textes),
                  textes=dict(textes))


def charger_regles(reglages: Reglages | None = None, *, dossier: Path | None = None,
                   brouillons: dict[str, str] | None = None) -> Regles:
    """Charge `REGLES_DIR` (ou `dossier`) ; `brouillons` remplace le texte de certains fichiers."""
    r = reglages or reglages_par_defaut()
    dossier = dossier or r.dossier_regles
    textes = {**lire_textes(dossier), **(brouillons or {})}
    return construire(textes, emplacement=str(dossier))
