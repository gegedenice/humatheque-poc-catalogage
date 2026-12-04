"""Studio de catalogage (SPEC §9.3) : édition des modèles de notice, champ par champ.

Décision du 04/12 : plus de socle commun. Chaque modèle de notice est un fichier complet
`regles/notice/<notice>.yaml` (zones, sous-zones, rendu des autorités) ; un nouveau
modèle se crée en dupliquant un modèle existant. Chaque enregistrement réécrit un seul
fichier par `enregistrer_regles` (vérification, archive, journal, rechargement). Aucune
règle ici : seulement la lecture et l'écriture des objets configurés dans l'interface.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, Field

from humatheque.application import ActionImpossible, Introuvable
from humatheque.regles.chargement import DOSSIER_NOTICES, ENTETE_NOTICE
from humatheque.regles.modeles import ModeleNotice, Noeud, ZoneRegle
from humatheque.regles.notice import RENDUS, productible

if TYPE_CHECKING:
    from humatheque.application import Application
    from humatheque.application.regles_admin import EnregistrementRegles

IDENT_MODELE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")


class ZoneVue(BaseModel):
    zone: ZoneRegle
    productible: bool = True


class VueNotice(BaseModel):
    modele: str = Field(description="identifiant du modèle de notice affiché")
    libelle: str = ""
    description: str = ""
    modeles: list[dict[str, str]] = Field(description="tous les modèles (onglets) : nom, libelle")
    zones: list[ZoneVue]
    rendus: dict[str, str]
    modes_rendu: dict[str, str]
    fichier: str
    utilise_par: list[str] = Field(default_factory=list, description="branches du pipeline et scripts qui y mènent")


def _propre(z: ZoneRegle) -> dict[str, Any]:
    """Zone → dict YAML sans valeurs par défaut ni origine."""
    d = z.model_dump(exclude_defaults=True, by_alias=True, exclude={"origine"})
    d["id"], d["zone"] = z.id, z.zone
    if z.sous_zones:
        d["sous_zones"] = [{"code": sz.code, **sz.model_dump(exclude_defaults=True, exclude={"code"})}
                           for sz in z.sous_zones]
    ordre = ["id", "zone", "libelle", "indicateurs", "sous_zones", "priorite", "à_valider", "actif", "remarque"]
    return {k: d[k] for k in ordre if k in d}


def texte_modele(m: ModeleNotice) -> str:
    """Modèle de notice → texte YAML du fichier (zones dans l'ordre de la notice)."""
    d: dict[str, Any] = {"notice": m.notice, "libelle": m.libelle or m.notice}
    if m.description:
        d["description"] = m.description
    d["rendus"] = dict(m.rendus)
    d["zones"] = [_propre(z) for z in sorted(m.zones, key=lambda z: z.zone)]
    return ENTETE_NOTICE + "\n" + yaml.safe_dump(d, allow_unicode=True, sort_keys=False, width=110)


def _feuilles(noeuds: list[Noeud]) -> list[Noeud]:
    sortie: list[Noeud] = []
    for n in noeuds:
        sortie += _feuilles(n.branches) if n.branches else [n]
        if n.sinon is not None:
            sortie += _feuilles([n.sinon])
    return sortie


class Studio:
    # -------------------------------------------------------------- notice : lecture
    def _modele(self: "Application", nom: str) -> ModeleNotice:
        m = self.regles.notices.get(nom)
        if m is None:
            raise Introuvable(f"modèle de notice {nom}")
        return m

    def utilisations_modele(self: "Application", nom: str) -> list[str]:
        """Où le pipeline et les scripts de conversion mènent à ce modèle."""
        r = self.regles
        sortie = [e.libelle for e in r.etapes.values()
                  if any(n.notice == nom for n in _feuilles([*e.branches, e.sinon]))]
        sortie += [f"script de conversion {s.id}" for s in r.conversions.values() if s.notice == nom]
        return list(dict.fromkeys(sortie))

    def vue_notice_modele(self: "Application", modele: str | None = None) -> VueNotice:
        r = self.regles
        if not r.notices:
            raise Introuvable("aucun modèle de notice")
        modele = modele if modele in r.notices else next(iter(r.notices))
        m = r.notices[modele]
        zones = sorted((ZoneVue(zone=z, productible=productible(r, z)) for z in m.zones), key=lambda zv: zv.zone.zone)
        return VueNotice(modele=modele, libelle=m.libelle or modele, description=m.description,
                         modeles=[{"nom": n, "libelle": x.libelle or n} for n, x in r.notices.items()],
                         zones=zones, rendus=m.rendus, modes_rendu={k: d for k, (d, _, _) in RENDUS.items()},
                         fichier=m.fichier, utilise_par=self.utilisations_modele(modele))

    def zone_regle(self: "Application", modele: str, zone_id: str) -> ZoneRegle:
        z = next((z for z in self._modele(modele).zones if z.id == zone_id), None)
        if z is None:
            raise Introuvable(f"zone {zone_id}")
        return z

    def apercu_zone(self: "Application", zone: ZoneRegle, modele: str | None = None) -> tuple[list[str], list[str]]:
        """Zone(s) produite(s) sur le contexte d'exemple : lignes WinIBW et vérifications demandées."""
        from humatheque.regles.notice import elements, rendre_zone

        rendus = self.regles.notices[modele].rendus if modele in self.regles.notices else {}
        variables = self.exemple_variables()
        lignes, alertes = [], []
        try:
            for el in elements(zone, variables):
                produite, r = rendre_zone(zone, variables, el, self.regles, rendus)
                alertes += r.verifications
                if produite:
                    lignes.append(produite.texte())
        except Exception as e:  # noqa: BLE001 (brouillon incomplet, affiché sans aperçu)
            alertes.append(f"aperçu impossible : {e}")
        return lignes, alertes

    def variables_studio(self: "Application") -> dict[str, dict[str, Any]]:
        """Variables proposées dans l'éditeur : type, liste, source, description, exemple."""
        from humatheque.application.regles_admin import _apercu_valeur

        exemple = self.exemple_variables()
        return {n: {**v.model_dump(), "exemple": _apercu_valeur(exemple.get(n))} for n, v in self.regles.variables.items()}

    # -------------------------------------------------------------- notice : écriture
    def _ecrire_modele(self: "Application", m: ModeleNotice, auteur: str) -> "EnregistrementRegles":
        return self.enregistrer_regles(m.fichier, texte_modele(m), auteur)

    def enregistrer_zone(self: "Application", modele: str, ancien_id: str | None, zone: ZoneRegle,
                         auteur: str) -> "EnregistrementRegles":
        """Ajoute ou modifie une zone du modèle (les autres modèles ne changent pas)."""
        if not zone.id.strip() or not zone.zone.strip():
            raise ActionImpossible("l'identifiant et l'étiquette de la zone sont requis")
        m = self._modele(modele).model_copy(deep=True)
        i = next((k for k, z in enumerate(m.zones) if z.id == ancien_id), None) if ancien_id else None
        if ancien_id and i is None:
            raise Introuvable(f"zone {ancien_id}")
        if any(z.id == zone.id for k, z in enumerate(m.zones) if k != i):
            raise ActionImpossible(f"une zone d'identifiant « {zone.id} » existe déjà dans ce modèle")
        if i is None:
            m.zones.append(zone)
        else:
            m.zones[i] = zone
        return self._ecrire_modele(m, auteur)

    def supprimer_zone(self: "Application", modele: str, zone_id: str, auteur: str) -> "EnregistrementRegles":
        m = self._modele(modele).model_copy(deep=True)
        zones = [z for z in m.zones if z.id != zone_id]
        if len(zones) == len(m.zones):
            raise Introuvable(f"zone {zone_id}")
        m.zones = zones
        return self._ecrire_modele(m, auteur)

    def enregistrer_proprietes_modele(self: "Application", modele: str, libelle: str, description: str,
                                      rendus: dict[str, str], auteur: str) -> "EnregistrementRegles":
        """Libellé, description et rendu des autorités du modèle."""
        for t, mode in rendus.items():
            if mode not in RENDUS:
                raise ActionImpossible(f"mode de rendu « {mode} » inconnu pour {t}")
        if not libelle.strip():
            raise ActionImpossible("le libellé du modèle est requis")
        m = self._modele(modele).model_copy(deep=True)
        m.libelle, m.description, m.rendus = libelle.strip(), description.strip(), {**m.rendus, **rendus}
        return self._ecrire_modele(m, auteur)

    def dupliquer_modele(self: "Application", source: str, nom: str, libelle: str,
                         auteur: str) -> "EnregistrementRegles":
        """Nouveau modèle : copie complète d'un modèle existant (zones, rendus), sous un
        nouvel identifiant. Le pipeline y mène ensuite par une branche « création » ou
        « conversion » (onglet Pipeline)."""
        nom = nom.strip().lower()
        if not IDENT_MODELE.match(nom):
            raise ActionImpossible("identifiant du modèle : minuscules, chiffres et tirets (ex. memoire-numerique)")
        if nom in self.regles.notices:
            raise ActionImpossible(f"le modèle {nom} existe déjà")
        if not libelle.strip():
            raise ActionImpossible("le libellé du modèle est requis")
        src = self._modele(source)
        m = src.model_copy(deep=True, update={"notice": nom, "libelle": libelle.strip(),
                                              "description": f"dupliqué de « {src.libelle or source} »",
                                              "fichier": f"{DOSSIER_NOTICES}/{nom}.yaml"})
        return self.creer_fichier_regles(m.fichier, texte_modele(m), auteur)

    def supprimer_modele(self: "Application", nom: str, auteur: str) -> "EnregistrementRegles":
        """Retire un modèle que plus rien n'utilise (pipeline, scripts de conversion)."""
        m = self._modele(nom)
        if usages := self.utilisations_modele(nom):
            raise ActionImpossible(f"modèle utilisé par : {', '.join(usages)} ; changer d'abord la notice cible")
        if len(self.regles.notices) == 1:
            raise ActionImpossible("le dernier modèle de notice ne se supprime pas")
        return self.supprimer_fichier_regles(m.fichier, auteur)
