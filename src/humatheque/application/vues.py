"""Modèles renvoyés par la couche de services (SPEC §9.1) : pages HTML et API
JSON `/api/v1` consomment les mêmes."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from humatheque.ingestion import DocumentDetecte
from humatheque.notice.validation import Marqueur
from humatheque.notice.versions import VersionNotice
from humatheque.regles.verificateur import Constat
from humatheque.store import Ingestion, Lot
from humatheque.workflow.modeles import Dossier

TypeDocument = Literal["these", "memoire"]


class EntreeLot(BaseModel):
    """Paramètres d'un envoi (SPEC §3) : ils s'appliquent à tous les documents du lot."""

    type_document: TypeDocument | None = Field(
        None, description="type fourni pour tous les documents (l'étape type ne le recalcule pas) ; "
                          "vide : déterminé par doctype-classifier (décision du 16/12)")
    fournisseur: str | None = None
    documents: list[list[str]] = Field(description="un document = liste ordonnée d'images (URL ou chemins)")
    identifiants: list[str] | None = Field(None, description="identifiants des documents (chemin MinIO…)")
    source: str = "url"  # televersement | url | liste | minio | dossiers
    declencheur: str = "manuel"
    reglages_services: dict[str, dict[str, Any]] = Field(
        default_factory=dict, description="« Paramètres avancés » : {service: {paramètre: valeur}}")


class EtatSpec(BaseModel):
    """État des règles chargées (regles/) et rapport du vérificateur."""

    emplacement: str
    version: str
    avertissements: list[str] = Field(default_factory=list)
    constats: list[Constat] = Field(default_factory=list)
    nb_erreurs: int = 0
    nb_avertissements: int = 0


class Indicateurs(BaseModel):
    documents: int = 0
    passes_seuls: int = Field(0, description="terminés sans intervention d'un catalogueur")
    en_attente: int = Field(0, description="à reprendre ou en incident, non traités hors outil")
    repris: int = 0
    en_cours: int = 0
    par_routage: dict[str, int] = Field(default_factory=dict)
    # Détail des issues (12/2026) : voir application.CATEGORIES
    par_categorie: dict[str, int] = Field(default_factory=dict)
    # Validation (décision du 04/12) : notices créées ou converties validées ou non
    validees: int = 0
    a_valider: int = 0
    # Type par document (décision du 16/12 : un lot peut mêler thèses et mémoires) ;
    # « » : pas encore déterminé
    par_type: dict[str, int] = Field(default_factory=dict)

    @property
    def libelle_types(self) -> str:
        """« 3 thèse(s) · 1 mémoire(s) » (types non encore déterminés en dernier)."""
        noms = {"these": "thèse(s)", "memoire": "mémoire(s)", "": "type à déterminer"}
        return " · ".join(f"{self.par_type[t]} {noms[t]}" for t in noms if self.par_type.get(t))

    @property
    def termines(self) -> int:
        return sum(self.par_categorie.get(c, 0) for c in ("creee", "convertie", "existante", "hors_outil"))

    @property
    def regles(self) -> int:
        """Documents réglés : notice validée, notice déjà existante ou traité hors outil."""
        return self.validees + self.par_categorie.get("existante", 0) + self.par_categorie.get("hors_outil", 0)

    @property
    def taux_regles(self) -> int:
        """Pourcentage de documents réglés (100 si le lot est vide)."""
        return 100 if not self.documents else (100 * self.regles) // self.documents


class ResumeLot(BaseModel):
    lot: Lot
    indicateurs: Indicateurs
    en_cours: bool
    libelle: str = Field("", description="nom saisi, sinon chemin S3 commun ou fichiers chargés")

    @property
    def archivable(self) -> bool:
        """Lot terminé dont tous les documents sont réglés (décision du 04/12)."""
        return not self.en_cours and not self.indicateurs.en_cours and self.indicateurs.regles == self.indicateurs.documents


class ValidationGroupee(BaseModel):
    """Bilan de la validation groupée des notices d'un lot."""
    validees: int = 0
    laissees: dict[str, int] = Field(default_factory=dict, description="motif → nombre de notices non validées")


class VerificationBucket(BaseModel):
    """Présence des images du lot dans le bucket (retour du 04/12 : images déplacées ou supprimées)."""
    verifies: int = Field(0, description="documents dont les images sont dans un bucket")
    absents: list[str] = Field(default_factory=list, description="documents dont une image est introuvable")
    hors_bucket: int = Field(0, description="documents téléversés ou par URL, non vérifiés")


class RetraitLot(BaseModel):
    """Bilan du retrait de documents en incident d'un lot."""
    retires: list[str] = Field(default_factory=list, description="identifiants des documents retirés")
    laisses: int = Field(0, description="documents cochés laissés car ils ne sont pas en incident")


class Reglable(BaseModel):
    """Paramètre de service modifiable par lot (config/services.yaml, `reglables`)."""

    service: str
    parametre: str
    libelle: str
    defaut: Any
    min: float | None = None
    max: float | None = None
    choix: list[str] | None = None

    @property
    def nom(self) -> str:
        return f"reglage.{self.service}.{self.parametre}"


class Accueil(BaseModel):
    spec: EtatSpec
    fournisseurs: list[str]
    fournisseur_defaut: str
    lots: list[ResumeLot]
    reglables: list[Reglable] = Field(default_factory=list)


class LigneException(BaseModel):
    """Une ligne de la file d'exceptions du lot (document, étape, motif)."""

    dossier_id: str
    document_id: str
    titre: str | None
    etape: str | None
    etape_libelle: str | None
    motif: str | None
    routage: str
    traite: bool = False
    repris: bool = False
    nb_exceptions: int = 0
    categorie: str = ""
    auteur: str | None = None
    assigne: str | None = Field(None, description="catalogueur à qui le document est assigné")
    validee: bool = Field(False, description="notice créée ou convertie dont la version courante est validée")
    a_faire: str | None = Field(None, description="a_reprendre | incident | a_valider ; None : réglé (assignable sinon)")
    image_absente: bool = Field(False, description="image introuvable dans le bucket à la dernière vérification")


class LigneJournal(BaseModel):
    horodatage: datetime | None = None
    texte: str


class VueLot(BaseModel):
    lot: Lot
    indicateurs: Indicateurs
    en_cours: bool
    filtre: str
    file: list[LigneException]
    journal: list[LigneJournal]
    etapes: list[dict[str, Any]] = Field(default_factory=list, description="avancement par étape")
    passes: list[LigneException] = Field(default_factory=list, description="(obsolète) documents terminés")
    q: str = Field("", description="recherche dans la liste (titre, chemin, auteur, PPN)")
    libelle: str = ""
    total_filtre: int = Field(0, description="documents de la catégorie avant recherche")
    assigne: str = Field("", description="filtre : documents assignés à ce catalogueur (« - » : non assignés)")
    etape: str = Field("", description="filtre : étape d'arrêt ou de la reprise")
    etapes_possibles: dict[str, str] = Field(default_factory=dict, description="étapes présentes (code → libellé)")


class EtapeVue(BaseModel):
    nom: str
    libelle: str
    statut: str
    routage: str | None
    motif: str | None
    duree: float | None
    tentatives: int


class ChampVue(BaseModel):
    champ: str
    brut: Any
    normalise: Any


class ImageVue(BaseModel):
    url: str
    nom: str


class Bilan(BaseModel):
    """Carte « Bilan » du dossier (décision du 11/11) : où en est le document, pourquoi,
    sur quelles pièces, quoi faire. `cas` choisit le contenu affiché."""
    cas: str = Field(description="en_cours | incident | cloture | arret | arret_a_reprendre | conversion | "
                                 "notice | notice_a_valider | sans_notice")
    issue: str
    etape: str | None = Field(None, description="étape du workflow concernée (alma, sudoc, provenance…)")
    etape_libelle: str | None = None
    motif: str | None = Field(None, description="motif écrit dans le pipeline (ou motif d'arrêt)")
    chemin: str | None = Field(None, description="branche suivie dans le pipeline")
    points: int = Field(0, description="points à valider (exceptions ouvertes)")
    nb_alertes: int = 0


class VueDossier(BaseModel):
    dossier: Dossier
    lot_id: str
    lot_libelle: str = ""
    etat: str
    titre: str | None
    etapes: list[EtapeVue]
    images: list[ImageVue]
    champs: list[ChampVue]
    exceptions_ouvertes: int
    telechargements: dict[str, str] = Field(default_factory=dict, description="libellé → nom de fichier")
    parcours: list[dict] = Field(default_factory=list, description="étapes du pipeline : valeurs, chemin, résultat")
    alertes: list[Any] = Field(default_factory=list, description="groupes d'alertes à afficher (GroupeAlertes)")
    bilan: Bilan | None = None
    a_faire: str | None = Field(None, description="a_reprendre | incident | a_valider ; None : réglé (assignable sinon)")


class VueLots(BaseModel):
    """Liste des lots (page « Lots ») : filtres appliqués, lots à reprendre en tête."""
    lots: list[ResumeLot]
    a_reprendre: list[ResumeLot] = Field(default_factory=list, description="lots terminés avec des documents en attente, les plus chargés d'abord")
    etat: str = Field("", description="'' | en_cours | termines")
    declencheur: str = ""
    type_document: str = ""
    declencheurs: list[str] = Field(default_factory=list, description="déclencheurs présents (choix du filtre)")
    total: int = Field(0, description="nombre de lots avant filtrage")
    archivables: int = Field(0, description="lots terminés dont tous les documents sont réglés (archivage groupé)")


class VueApercu(BaseModel):
    """Consultation en lecture seule d'un dossier : images et notice finale."""
    dossier_id: str
    lot_id: str
    document_id: str
    type_document: str | None
    titre: str | None
    routage: str
    situation: str | None = None
    motif_arret: str | None = None
    images: list[ImageVue]
    notice: str | None = Field(None, description="texte WinIBW de la notice finale")
    origine: str | None = Field(None, description="version validée / éditée / générée, ou notice convertie")
    profil: str | None = None
    alertes: list[Any] = Field(default_factory=list, description="groupes d'alertes à afficher (GroupeAlertes)")
    telechargements: dict[str, str] = Field(default_factory=dict)


class Historique(BaseModel):
    ingestions: list[Ingestion]
    lots: list[ResumeLot]
    balayages_vides: int = Field(0, description="balayages sans nouveau dossier, purgeables")


class ResumeVersion(BaseModel):
    numero: int
    le: datetime
    auteur: str
    source: str
    statut: str
    diff: str


class VueNotice(BaseModel):
    """Notice éditable d'un dossier (SPEC §9.2)."""

    dossier_id: str
    profil: str | None
    version: int | None = Field(None, description="numéro de la version courante")
    statut: str | None = None
    source: str | None = None
    texte: str = ""
    marqueurs: list[Marqueur] = Field(default_factory=list)
    proposition: ResumeVersion | None = Field(None, description="régénération en attente (non reportée)")
    versions: list[ResumeVersion] = Field(default_factory=list)


def resume_version(v: VersionNotice) -> ResumeVersion:
    return ResumeVersion(numero=v.numero, le=v.le, auteur=v.auteur, source=v.source, statut=v.statut, diff=v.diff)


class DossierBucket(BaseModel):
    """Un dossier du bucket et son dernier traitement."""

    document: DocumentDetecte
    nouveau: bool
    modifie: bool = Field(False, description="images changées depuis le dernier traitement")
    dossier_id: str | None = None
    lot_id: str | None = None
    etat: str | None = None
    routage: str | None = None


class VueBucket(BaseModel):
    configure: bool
    bucket: str | None = None
    prefixe: str | None = None
    erreur: str | None = None
    dossiers: list[DossierBucket] = Field(default_factory=list)
    buckets: list[str] = Field(default_factory=list, description="buckets du projet (choix du balayage)")


class ResultatRecherche(BaseModel):
    """Un document trouvé par la recherche dans tous les lots (décision du 04/12)."""
    dossier_id: str
    document_id: str
    titre: str | None
    auteur: str | None
    lot_id: str
    lot_libelle: str
    categorie: str
    assigne: str | None = None
    archive: bool = False
    a_faire: str | None = Field(None, description="a_reprendre | incident | a_valider ; None : réglé")
