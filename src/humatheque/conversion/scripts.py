"""Moteur des scripts de conversion (décision du 03/12, `regles/conversions/*.yaml`).

Comme les scripts WinIBW de l'Abes, les opérations s'appliquent dans l'ordre aux
lignes de la notice source au format WinIBW (« ZZZ II$a… ») : supprimer, ajouter,
remplacer, renuméroter… Aucune règle n'est dans ce module : il interprète le script.
Chaque opération qui change la notice est rendue (avant / après) pour le journal du
dossier ; les textes à compléter, points à vérifier et actions hors outil sont
remontés à part. Aucune valeur n'est inventée : un {a_completer: …} reste visible.

{nnt} (décision du 16/12) : NNT attribué par le registre de l'instance, demandé
seulement quand la ligne qui le porte est réellement ajoutée (une 029 déjà présente
dans la notice source est gardée, aucun numéro n'est consommé). Sans NNT (année
inconnue, condition non remplie), la ligne n'est pas ajoutée et un point à vérifier
le signale.

Liaison aux modèles de notice et aux variables (décision du 17/12) :
- `modele: [100, 214, 215]` : ces zones sont celles que le modèle de notice cible
  (regles/notice/) produit avec les variables du dossier (extraction, contexte), comme
  pour une création ; elles remplacent celles de la notice source. Une zone que le
  modèle ne produit pas (variable absente sans repli) laisse la notice telle quelle,
  avec un point à vérifier : un `ajouter_si_absente` qui suit peut servir de repli ;
- `{variable: annee}` dans une ligne ajoutée : valeur de la variable du dossier ;
  variable absente : la ligne n'est pas ajoutée (point à vérifier), jamais devinée.
Sans dossier (banc d'essai sur un PPN), il n'y a pas de variables : ces opérations sont
signalées et non appliquées."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from humatheque.regles.modeles import ScriptConversion

A_COMPLETER = re.compile(r"\{a_completer:\s*([^}]+)\}")
VARIABLE = re.compile(r"\{variable:\s*([\w]+)\s*\}")
REPERE = "[À COMPLÉTER : {}]"


def _etiquette(ligne: str) -> str:
    return ligne[:3]


def _gabarit(texte: str, ppn_source: str, a_completer: list[str]) -> str:
    def repere(m: re.Match) -> str:
        a_completer.append(m.group(1).strip())
        return REPERE.format(m.group(1).strip())
    return A_COMPLETER.sub(repere, texte.replace("{ppn_source}", ppn_source))


def _correspond(etiquette: str, zone: str) -> bool:
    return len(zone) == 3 and all(z == "X" or z == e for z, e in zip(zone, etiquette))


def _dans(ligne: str, zones: list[str]) -> bool:
    return not zones or any(_correspond(_etiquette(ligne), z) for z in zones)


def _position(ligne: str, v: dict) -> str:
    """Change un code dans les positions debut..fin (0 = 1er caractère) de la sous-zone codée."""
    marque = f"${v['sous_zone']}"
    i = ligne.find(marque, 6)
    if i < 0:
        return ligne
    debut = i + len(marque)
    fin = ligne.find("$", debut)
    valeur = ligne[debut:] if fin < 0 else ligne[debut:fin]
    zone = valeur[v["debut"]:v["fin"] + 1]
    if v["de"] not in zone:
        return ligne
    valeur = valeur[:v["debut"]] + zone.replace(v["de"], v["par"], 1) + valeur[v["fin"] + 1:]
    return ligne[:debut] + valeur + ("" if fin < 0 else ligne[fin:])


def _retirer_autorite(ligne: str, ppn: str) -> str:
    """Retire « $3<ppn> » et les sous-zones de libellé qui le suivent, jusqu'au prochain $3 ou $2."""
    return re.sub(r"\$3" + re.escape(ppn) + r"(\$[^32][^$]*)*", "", ligne)


def _texte_variable(v: Any) -> str | None:
    """Valeur d'une variable du contexte insérée dans une ligne : texte ou nombre ; une
    liste de textes est jointe ; une personne ou un organisme (objet) ne s'insère pas."""
    if isinstance(v, (str, int, float)) and str(v).strip():
        return str(v).strip()
    if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
        return " ; ".join(x.strip() for x in v if x.strip()) or None
    return None


def appliquer(script: ScriptConversion, texte_source: str, ppn_source: str,
              nnt: Callable[[], str | None] | None = None,
              variables: dict[str, Any] | None = None,
              zones_modele: Callable[[], list[str]] | None = None) -> dict[str, Any]:
    """Texte WinIBW de la notice source → texte converti, avec le journal des opérations,
    les textes à compléter, les points à vérifier et les actions à faire dans WinIBW.
    `variables` : valeurs du contexte du dossier ; `zones_modele` : lignes produites par
    le modèle de notice cible avec ces valeurs (calculées au premier besoin)."""
    lignes = [l for l in texte_source.splitlines() if l.strip()]
    journal: list[dict[str, Any]] = []
    a_completer: list[str] = []
    verifications: list[str] = []
    a_faire: list[str] = []

    produites: list[str] | None = None
    for n, op in enumerate(script.operations, start=1):
        avant = list(lignes)
        v = op.valeur
        if op.verbe == "supprimer":
            lignes = [l for l in lignes if not _dans(l, v)]
        elif op.verbe == "modele":
            if zones_modele is None:
                verifications.append(f"{', '.join(v)} : zones du modèle {script.notice} non appliquées "
                                     "(pas de variables : essai sans dossier)")
                continue
            if produites is None:
                produites = zones_modele()
            for zone in v:
                du_modele = [l for l in produites if _correspond(_etiquette(l), zone)]
                if du_modele:
                    lignes = [l for l in lignes if not _correspond(_etiquette(l), zone)] + du_modele
                else:
                    verifications.append(f"{zone} : non produite par le modèle {script.notice} "
                                         "(variable absente), zone de la source inchangée")
        elif op.verbe in ("ajouter", "ajouter_si_absente"):
            ligne = v.replace("{ppn_source}", ppn_source)
            if op.verbe == "ajouter_si_absente" and any(_etiquette(l) == ligne[:3] for l in lignes):
                continue
            manquantes = [m for m in VARIABLE.findall(v) if _texte_variable((variables or {}).get(m)) is None]
            if manquantes:
                verifications.append(f"{ligne[:3]} : variable {', '.join(manquantes)} absente du dossier, "
                                     "zone non ajoutée")
                continue
            v = VARIABLE.sub(lambda m: _texte_variable((variables or {})[m.group(1)]), v)
            if "{nnt}" in v:
                valeur = nnt() if nnt else None
                if not valeur:
                    verifications.append(f"{ligne[:3]} : NNT non attribué (année de soutenance absente ou "
                                         "condition d'attribution non remplie), zone non ajoutée")
                    continue
                v = v.replace("{nnt}", valeur)
            lignes.append(_gabarit(v, ppn_source, a_completer))
        elif op.verbe == "remplacer":
            lignes = [l.replace(v["texte"], v["par"]) if _dans(l, v["zones"]) else l for l in lignes]
        elif op.verbe == "retirer":
            lignes = [l.replace(v["texte"], "") if _dans(l, v["zones"]) else l for l in lignes]
        elif op.verbe == "renumeroter":
            lignes = [v[_etiquette(l)] + l[3:] if _etiquette(l) in v else l for l in lignes]
        elif op.verbe == "prefixer":
            lignes = [l[:6] + v["texte"] + l[6:] if _dans(l, v["zones"]) and len(l) > 6
                      and not l[6:].startswith(v["texte"]) else l for l in lignes]
        elif op.verbe == "position":
            lignes = [_position(l, v) if _etiquette(l) == v["zone"] else l for l in lignes]
        elif op.verbe == "retirer_autorite":
            lignes = [_retirer_autorite(l, v["ppn"]) if _dans(l, v["zones"]) else l for l in lignes]
        elif op.verbe == "verifier":
            verifications.append(_gabarit(v, ppn_source, []))
            continue
        elif op.verbe == "a_faire":
            a_faire.append(_gabarit(v, ppn_source, []))
            continue
        retirees = [l for l in avant if l not in lignes]
        ajoutees = [l for l in lignes if l not in avant]
        if retirees or ajoutees:
            journal.append({"operation": n, "regle": op.texte(), "avant": retirees, "apres": ajoutees})

    lignes = sorted(lignes, key=_etiquette)  # ordre des étiquettes, comme WinIBW (tri stable)
    return {"texte": "\n".join(lignes), "journal": journal, "a_completer": a_completer,
            "verifications": verifications, "a_faire": a_faire}


def choisir(scripts: dict[str, ScriptConversion], notice: str | None, faits: dict[str, Any]) -> ScriptConversion | None:
    """Premier script dont la notice cible et les valeurs `quand` correspondent à la décision."""
    for s in scripts.values():
        if s.notice == notice and s.correspond(faits):
            return s
    return None

