"""Client Dewey (`/classify`), SPEC §6 étape 7 : dewey-classifier et dewey-encoder.

Les deux services ont la même route et la même réponse (`results[0].classes[]` :
dewey, label, score) ; le profil d'appel (config/services.yaml, décision du 08/12)
dit quoi envoyer :
- `texte: chaine` (dewey-classifier) : « titre sous-titre discipline » (POC
  `build_dewey_text`) ;
- `texte: champs` (dewey-encoder) : objet {discipline, title, abstract}, dont le
  service fait « <discipline>. <titre>. <résumé> » (format d'entraînement) ; titre
  « titre : sous-titre », discipline absente → « [NO_DISCIPLINE] » (README du modèle).
La première classe donne `dewey_code`. Statut : `aucune_classe`, sinon
`au_dessus_seuil` ou `sous_seuil` selon le seuil du service (non fixé : la première
classe est retenue). dewey-encoder renvoie en plus `ood` (texte éloigné des thèses
d'entraînement), `max_centroid_sim` et, en méthode `knn`, les thèses voisines :
conservés tels quels (variable `ood` de l'étape dewey du pipeline).

Méthode `hybrid` (dewey-encoder, faite par le service) : la tête, sauf quand sa
meilleure probabilité est sous `HYBRID_MIN_SCORE` (variable du serveur dewey-encoder,
pas un paramètre de requête) : le vote k-NN décide alors. `decided_by` dit lequel ;
le seuil est lu dans `model` (« … below 0.5 »), tel que le service le déclare.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from humatheque.config import charger_yaml
from humatheque.services.base import Appel, ClientService, texte


class ClasseDewey(BaseModel):
    code: str | None
    libelle: str | None = None
    score: float | None = None


class VoisinDewey(BaseModel):
    """Thèse d'entraînement voisine (dewey-encoder, méthode knn)."""
    code: str | None = None
    score: float | None = None
    rang: int | None = Field(None, description="row_index : ligne de la thèse dans le jeu d'entraînement")


class ResultatDewey(BaseModel):
    statut: str
    code: str | None = None
    libelle: str | None = None
    score: float | None = None
    classes: list[ClasseDewey] = Field(default_factory=list)
    # Décision du 08/12 : service et réponse au-delà des classes (absents : ancien dossier
    # ou dewey-classifier, qui ne les renvoie pas)
    service: str | None = None
    methode: str | None = None
    modele: str | None = None
    ood: bool | None = Field(None, description="texte éloigné des thèses d'entraînement : à revoir")
    similarite_max: float | None = Field(None, description="max_centroid_sim : signal de l'ood")
    voisins: list[VoisinDewey] = Field(default_factory=list)
    decide_par: str | None = Field(None, description="hybrid : `head` ou `knn` (decided_by)")
    seuil_hybride: float | None = Field(None, description="hybrid : HYBRID_MIN_SCORE du serveur, lu dans `model`")

    @property
    def valeur_ood(self) -> str:
        """Valeur de la variable `ood` du pipeline : le booléen renvoyé, ou « absent »."""
        return "absent" if self.ood is None else ("true" if self.ood else "false")


NO_DISCIPLINE = "[NO_DISCIPLINE]"


def seuil_hybride(modele: str | None) -> float | None:
    """HYBRID_MIN_SCORE tel que dewey-encoder l'annonce dans `model` (« … below 0.5 »)."""
    trouve = re.search(r"below ([0-9]*\.?[0-9]+)", modele or "")
    return float(trouve.group(1)) if trouve else None


def texte_dewey(m: dict[str, Any]) -> str:
    """Profil `chaine` (dewey-classifier) : texte historique, inchangé."""
    return " ".join(p for p in (texte(m.get("title")), texte(m.get("subtitle")), texte(m.get("discipline"))) if p)


def champs_dewey(m: dict[str, Any]) -> dict[str, Any]:
    """Profil `champs` (dewey-encoder) : {discipline, title, abstract}."""
    titre = " : ".join(p for p in (texte(m.get("title")), texte(m.get("subtitle"))) if p)
    return {"discipline": texte(m.get("discipline")) or NO_DISCIPLINE, "title": titre,
            "abstract": texte(m.get("abstract")) or None}


def classer(client: ClientService, m: dict[str, Any], seuil: float | None,
            parametres: dict[str, Any] | None = None, config: str = "dewey") -> tuple[ResultatDewey, Appel]:
    """`config` : clé du profil dans config/services.yaml (`dewey` = dewey-classifier)."""
    cfg = charger_yaml("services")[config]
    entree = champs_dewey(m) if cfg.get("texte") == "champs" else texte_dewey(m)
    reponse, appel = client.post(cfg["route"], {"text": entree, **cfg["parametres"], **(parametres or {})})
    r0 = (reponse.get("results") or [{}])[0] or {}
    classes = [ClasseDewey(code=c.get("dewey"), libelle=c.get("label"), score=c.get("score"))
               for c in r0.get("classes") or []]
    commun = {"classes": classes, "service": client.nom, "methode": reponse.get("method"),
              "modele": reponse.get("model"), "ood": r0.get("ood"), "similarite_max": r0.get("max_centroid_sim"),
              "voisins": [VoisinDewey(code=v.get("dewey"), score=v.get("score"), rang=v.get("row_index"))
                          for v in r0.get("neighbors") or []],
              "decide_par": r0.get("decided_by"), "seuil_hybride": seuil_hybride(reponse.get("model"))}
    if not classes or not classes[0].code:
        return ResultatDewey(statut="aucune_classe", **commun), appel
    premiere = classes[0]
    if seuil is not None and (premiere.score or 0) < seuil:
        return ResultatDewey(statut="sous_seuil", **commun), appel
    return ResultatDewey(statut="au_dessus_seuil", code=premiere.code, libelle=premiere.libelle,
                         score=premiere.score, **commun), appel
