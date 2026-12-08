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

Mode `hybride` (dewey-encoder, décision du 08/12) : le service ne connaît que `head` et
`knn` ; le client appelle `head`, puis `knn` en repli quand la tête est peu sûre
(aucune classe, ou 1re classe sous `seuil_tete`). Les deux appels sont tracés ; la
réponse retenue donne les classes, et `repli` dit laquelle.
"""

from __future__ import annotations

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
    # Mode hybride : score de la 1re classe de la tête et repli sur le vote k-NN
    score_tete: float | None = None
    seuil_tete: float | None = None
    repli: bool | None = Field(None, description="hybride : tête peu sûre, classes du vote k-NN")

    @property
    def valeur_ood(self) -> str:
        """Valeur de la variable `ood` du pipeline : le booléen renvoyé, ou « absent »."""
        return "absent" if self.ood is None else ("true" if self.ood else "false")


NO_DISCIPLINE = "[NO_DISCIPLINE]"


def texte_dewey(m: dict[str, Any]) -> str:
    """Profil `chaine` (dewey-classifier) : texte historique, inchangé."""
    return " ".join(p for p in (texte(m.get("title")), texte(m.get("subtitle")), texte(m.get("discipline"))) if p)


def champs_dewey(m: dict[str, Any]) -> dict[str, Any]:
    """Profil `champs` (dewey-encoder) : {discipline, title, abstract}."""
    titre = " : ".join(p for p in (texte(m.get("title")), texte(m.get("subtitle"))) if p)
    return {"discipline": texte(m.get("discipline")) or NO_DISCIPLINE, "title": titre,
            "abstract": texte(m.get("abstract")) or None}


def _envoyer(client: ClientService, cfg: dict[str, Any], entree: Any,
             parametres: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], Appel]:
    """Un appel `/classify` → (réponse, 1er résultat, appel)."""
    reponse, appel = client.post(cfg["route"], {"text": entree, **parametres})
    return reponse, (reponse.get("results") or [{}])[0] or {}, appel


def classer(client: ClientService, m: dict[str, Any], seuil: float | None,
            parametres: dict[str, Any] | None = None, config: str = "dewey") -> tuple[ResultatDewey, list[Appel]]:
    """`config` : clé du profil dans config/services.yaml (`dewey` = dewey-classifier)."""
    cfg = charger_yaml("services")[config]
    entree = champs_dewey(m) if cfg.get("texte") == "champs" else texte_dewey(m)
    tous = {**cfg["parametres"], **(parametres or {})}
    locaux = {k: tous.pop(k) for k in cfg.get("locaux") or [] if k in tous}
    hybride = tous.get("method") == "hybride"
    if hybride:
        tous["method"] = "head"
    reponse, r0, appel = _envoyer(client, cfg, entree, tous)
    appels, extra = [appel], {}
    if hybride:
        tete = (r0.get("classes") or [{}])[0] or {}
        seuil_tete = locaux.get("seuil_tete")
        repli = not tete.get("dewey") or (seuil_tete is not None and (tete.get("score") or 0) < seuil_tete)
        extra = {"score_tete": tete.get("score"), "seuil_tete": seuil_tete, "repli": repli}
        if repli:
            reponse, r0, appel = _envoyer(client, cfg, entree, {**tous, "method": "knn"})
            appels.append(appel)
    classes = [ClasseDewey(code=c.get("dewey"), libelle=c.get("label"), score=c.get("score"))
               for c in r0.get("classes") or []]
    methode = reponse.get("method")
    commun = {"classes": classes, "service": client.nom,
              "methode": f"hybride ({methode})" if hybride else methode,
              "modele": reponse.get("model"), "ood": r0.get("ood"), "similarite_max": r0.get("max_centroid_sim"),
              "voisins": [VoisinDewey(code=v.get("dewey"), score=v.get("score"), rang=v.get("row_index"))
                          for v in r0.get("neighbors") or []], **extra}
    if not classes or not classes[0].code:
        return ResultatDewey(statut="aucune_classe", **commun), appels
    premiere = classes[0]
    if seuil is not None and (premiere.score or 0) < seuil:
        return ResultatDewey(statut="sous_seuil", **commun), appels
    return ResultatDewey(statut="au_dessus_seuil", code=premiere.code, libelle=premiere.libelle,
                         score=premiere.score, **commun), appels
