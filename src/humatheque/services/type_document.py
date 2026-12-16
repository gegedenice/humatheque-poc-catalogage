"""Client doctype-classifier (`POST /document-type`), première étape du workflow
(décision du 16/12) : la page de titre (première image du document) → thèse ou mémoire.

Le service fait l'OCR (Pleias-OCR) puis classe le texte (Geraldine/these-memoire-classifier,
TF-IDF + régression logistique). Réponse conservée telle quelle : `document_type`
(« thèse » ou « mémoire »), `probabilities`, `low_confidence` (meilleure probabilité
sous le seuil du serveur), `clues` (n-grammes qui ont le plus pesé), `text` (OCR) et
`model` (révisions). Le type de l'application (`these`, `memoire`) vient de la table
`types` de config/services.yaml ; une autre valeur n'est pas traduite (incident).
Clé facultative : en-tête X-API-Key (le service est ouvert tant qu'elle est vide).
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from humatheque.config import charger_yaml
from humatheque.services.base import Appel, ClientService


class IndiceType(BaseModel):
    ngram: str
    mot: str | None = None
    classe: str
    contribution: float


class ResultatType(BaseModel):
    document_type: str = Field(description="code renvoyé par le service (thèse, mémoire)")
    type: str | None = Field(None, description="type de l'application (these, memoire) ; None : code inconnu")
    probabilites: dict[str, float] = Field(default_factory=dict)
    low_confidence: bool | None = None
    indices: list[IndiceType] = Field(default_factory=list)
    texte: str = Field("", description="texte OCR lu par le classifieur")
    modele: dict[str, Any] = Field(default_factory=dict, description="révisions du classifieur et de l'OCR")
    image: str = Field("", description="image envoyée (première du document)")

    @property
    def valeur_low_confidence(self) -> str:
        """Valeur de la variable `low_confidence` du pipeline : le booléen renvoyé, ou « absent »."""
        return "absent" if self.low_confidence is None else ("true" if self.low_confidence else "false")

    @property
    def indices_par_mot(self) -> list[tuple[str, str, float]]:
        """Indices regroupés par mot (plusieurs n-grammes d'un même mot) : (mot, classe,
        contribution cumulée), du plus fort au plus faible. La liste brute reste au dossier."""
        cumul: dict[tuple[str, str], float] = {}
        for i in self.indices:
            cle = (i.mot or i.ngram.strip(), i.classe)
            cumul[cle] = cumul.get(cle, 0.0) + i.contribution
        return sorted(((m, c, round(v, 3)) for (m, c), v in cumul.items()), key=lambda x: -abs(x[2]))

    @property
    def probabilite(self) -> float | None:
        return self.probabilites.get(self.document_type)


def types() -> dict[str, str]:
    """Code du service → type de l'application (config/services.yaml, `type_document.types`)."""
    return dict(charger_yaml("services")["type_document"]["types"])


def classer_type(client: ClientService, image: bytes, nom_image: str) -> tuple[ResultatType, Appel]:
    route = charger_yaml("services")["type_document"]["route"]
    nom = PurePosixPath(nom_image.split("?", 1)[0]).name or "page"
    rep, appel = client.post_fichier(route, "file", nom, image)
    rep = rep if isinstance(rep, dict) else {}
    code = str(rep.get("document_type") or "")
    res = ResultatType(
        document_type=code, type=types().get(code),
        probabilites={str(k): float(v) for k, v in (rep.get("probabilities") or {}).items()},
        low_confidence=rep.get("low_confidence") if isinstance(rep.get("low_confidence"), bool) else None,
        indices=[IndiceType(ngram=str(c.get("ngram", "")), mot=c.get("word"), classe=str(c.get("label", "")),
                            contribution=float(c.get("contribution") or 0))
                 for c in rep.get("clues") or [] if isinstance(c, dict)],
        texte=str(rep.get("text") or ""), modele=rep.get("model") or {}, image=nom_image)
    # Journal : la réponse sans le texte OCR en double (gardé dans le résultat)
    appel.reponse = {k: v for k, v in rep.items() if k != "text"}
    return res, appel
