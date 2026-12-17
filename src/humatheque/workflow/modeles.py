"""Dossier d'un document : résultats de chaque étape, décisions, notice, journal (SPEC §6).

Le dossier est un JSON versionné (`schema_version`) ; il porte tout ce qui
permet de relancer le traitement sans rappeler les étapes réussies (ING-F-007)
et de tracer chaque transformation, appel, décision et zone produite.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from humatheque.contexte import Contexte
from humatheque.conversion import NoticeConvertie
from humatheque.decision.moteur import Decision
from humatheque.decision.provenance import Provenance
from humatheque.extraction import ResultatExtraction
from humatheque.generateur.modeles import Notice
from humatheque.nnt import AttributionNNT
from humatheque.qualification import Qualification
from humatheque.services.alma import ResultatAlma
from humatheque.services.base import Appel
from humatheque.services.dewey import ResultatDewey
from humatheque.services.idref import AlignementIdref, AlignementOrganisations
from humatheque.services.type_document import ResultatType

SCHEMA_VERSION = 1

# Étapes du workflow (cf. mindmap, SPEC §6), ordre par défaut ; l'ordre réel suit
# regles/pipeline.yaml (ordre_etapes). Alma avant Sudoc (ALM-SUD-F-001). Le type de
# document (thèse / mémoire) d'abord (décision du 16/12) : l'extraction en dépend.
ETAPES = [
    "type", "extraction", "provenance", "alma", "sudoc", "situation", "conversion",
    "idref_personnes", "idref_organisations", "dewey", "generation",
]
# Étape du pipeline → étapes du workflow
_ETAPES_WORKFLOW = {"idref": ["idref_personnes", "idref_organisations"]}


def ordre_etapes(pipeline: list[str] | None = None) -> list[str]:
    """Ordre d'exécution : celui de regles/pipeline.yaml à l'intérieur de chaque groupe
    (GROUPES_ETAPES : vérifications, puis enrichissements), ETAPES par défaut."""
    from humatheque.regles.modeles import GROUPES_ETAPES

    p = list(pipeline or [])

    def groupe(g: list[str]) -> list[str]:
        noms = [e for e in p if e in g] + [e for e in g if e not in p]
        return [w for e in noms for w in _ETAPES_WORKFLOW.get(e, [e])]

    _, verifs, enrichissements, _ = GROUPES_ETAPES
    return ["type", "extraction", *groupe(verifs), "situation", "conversion", *groupe(enrichissements), "generation"]

# Statuts d'étape : a_faire, ok, ignoree, arret (décision du moteur ou exception
# à trancher), et les statuts d'incident du §6.
STATUTS_INCIDENT = {
    "json_invalide", "image_inaccessible", "inference_indisponible", "inference_timeout",
    "service_indisponible", "generation_echec", "conversion_echec",
}


def maintenant() -> datetime:
    return datetime.now(UTC)


def _issue(v):
    from humatheque.issues import normaliser

    return normaliser(v)


class Etape(BaseModel):
    nom: str
    statut: str = "a_faire"
    routage: str | None = Field(None, description="issue de l'étape (humatheque.issues)")
    motif: str | None = None
    requete: Any = None
    reponse: Any = None
    appels: list[Appel] = Field(default_factory=list)
    duree: float | None = None

    _norm_routage = field_validator("routage", mode="before")(classmethod(lambda cls, v: _issue(v)))
    erreur: str | None = None
    tentatives: int = 0
    debut: datetime | None = None
    fin: datetime | None = None

    @property
    def terminee(self) -> bool:
        return self.statut in ("ok", "ignoree")


class Evenement(BaseModel):
    horodatage: datetime = Field(default_factory=maintenant)
    etape: str
    type: str  # appel | transformation | decision | zone | resolution | alerte | relance
    detail: Any
    auteur: str = "système"


class ExceptionDossier(BaseModel):
    """Point à trancher par un catalogueur (file d'exceptions)."""

    etape: str
    objet: str
    motif: str
    candidats: list[Any] = Field(default_factory=list)
    resolue: bool = False


class Cloture(BaseModel):
    """Dossier traité hors outil (situation tranchée par le catalogueur, SPEC §9.3)."""

    par: str
    le: datetime = Field(default_factory=maintenant)
    commentaire: str


class Assignation(BaseModel):
    """Document à reprendre confié à un catalogueur (décision du 01/12)."""

    a: str = Field(description="nom du catalogueur (liste de l'administration)")
    par: str
    le: datetime = Field(default_factory=maintenant)


class Document(BaseModel):
    id: str
    type_document: str | None = Field(None, description="these | memoire ; None : à déterminer (étape type)")
    type_fourni: bool = Field(False, description="type donné à la création (API, CLI, dossier antérieur au "
                                                 "16/12) : l'étape type ne le recalcule pas")
    images: list[str] = Field(default_factory=list, description="URL ou chemins, dans l'ordre")

    @model_validator(mode="before")
    @classmethod
    def _dossier_anterieur(cls, v):
        # Dossier enregistré avant le 16/12 : son type venait du dossier TH / MM, il est gardé
        if isinstance(v, dict) and "type_fourni" not in v:
            v = {**v, "type_fourni": v.get("type_document") is not None}
        return v


class Dossier(BaseModel):
    schema_version: int = SCHEMA_VERSION
    id: str
    document: Document
    ordre: list[str] | None = None  # ordre d'exécution des étapes (pipeline.yaml), noté à l'exécution
    fournisseur_vlm: str | None = None
    version_spec: str | None = None
    cree_le: datetime = Field(default_factory=maintenant)

    etapes: dict[str, Etape] = Field(default_factory=lambda: {n: Etape(nom=n) for n in ETAPES})

    type_doc: ResultatType | None = Field(None, description="réponse de doctype-classifier (décision du 16/12)")
    type_manuel: str | None = Field(None, description="type choisi par un catalogueur")
    extraction: ResultatExtraction | None = None
    metadonnees: dict[str, Any] | None = None
    provenance: Provenance | None = None
    provenance_manuelle: str | None = None
    alma: ResultatAlma | None = None
    etat_alma: str | None = None
    sudoc: Qualification | None = None
    etat_sudoc: str | None = None
    corrections: dict[str, str] = Field(default_factory=dict, description="faux positifs déclarés (ALM-SUD-006)")
    decision: Decision | None = None
    notice_source_iso: str | None = Field(None, description="notice Sudoc source, ISO 2709 (ALM-SUD-F-002)")
    notice_source: str | None = Field(None, description="rendu WinIBW de la notice source")
    ppn_source: str | None = None
    notice_convertie: NoticeConvertie | None = None
    idref_personnes: dict[str, list[AlignementIdref | None]] = Field(default_factory=dict)
    idref_organisations: AlignementOrganisations | None = None
    dewey: ResultatDewey | None = None
    nnt: AttributionNNT | None = Field(None, description="NNT attribué (registre de l'instance, décision du 16/12)")
    contexte: Contexte | None = None
    notice: Notice | None = None
    notice_texte: str | None = None

    alertes: list[str] = Field(default_factory=list)
    exceptions: list[ExceptionDossier] = Field(default_factory=list)
    journal: list[Evenement] = Field(default_factory=list)

    routage: str | None = Field(None, description="issue du dossier : terminé, à reprendre, incident")
    motif_arret: str | None = None
    etape_arret: str | None = None
    cloture: Cloture | None = None
    images_absentes: list[str] = Field(default_factory=list,
                                       description="images introuvables dans le bucket à la dernière vérification (04/12)")
    assignation: Assignation | None = None

    _norm_routage = field_validator("routage", mode="before")(classmethod(lambda cls, v: _issue(v)))

    @model_validator(mode="after")
    def _etapes_completes(self):
        """Dossier enregistré avant l'ajout d'une étape (type, 16/12) : l'étape manquante est
        ajoutée aux étapes et à l'ordre d'exécution noté (sinon le tri des étapes échoue).
        Un type déjà connu (dossier TH / MM) vaut type fourni : étape ignorée, pas à refaire."""
        for n in ETAPES:
            if n in self.etapes:
                continue
            if n == "type" and self.document.type_fourni and self.document.type_document:
                self.etapes[n] = Etape(nom=n, statut="ignoree", routage="terminé",
                                       motif=f"type fourni : {self.document.type_document} (dossier antérieur au 16/12)")
            else:
                self.etapes[n] = Etape(nom=n)
        if self.ordre is not None:
            for i, n in enumerate(ETAPES):
                if n not in self.ordre:
                    # avant la première étape qui la suit dans l'ordre par défaut
                    suivantes = [self.ordre.index(x) for x in ETAPES[i + 1:] if x in self.ordre]
                    self.ordre.insert(min(suivantes) if suivantes else len(self.ordre), n)
        return self

    def noter(self, etape: str, type_: str, detail: Any, auteur: str = "système") -> None:
        self.journal.append(Evenement(etape=etape, type=type_, detail=detail, auteur=auteur))

    def alerter(self, *alertes: str) -> None:
        for a in alertes:
            if a not in self.alertes:
                self.alertes.append(a)

    def reinitialiser_depuis(self, etape: str) -> None:
        """Remet à faire l'étape et les suivantes."""
        ordre = self.ordre or ETAPES
        for n in ordre[ordre.index(etape):]:
            self.etapes[n] = Etape(nom=n)
        self.exceptions = [e for e in self.exceptions if ordre.index(e.etape) < ordre.index(etape)]
        self.routage = self.motif_arret = self.etape_arret = None
        if ordre.index(etape) < ordre.index("situation"):  # la décision sera reprise par le pipeline
            self.decision = None
