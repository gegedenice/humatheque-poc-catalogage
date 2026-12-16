"""API JSON `/api/v1` (SPEC §9.1) : mêmes fonctions de `application/` que les pages."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from humatheque.application import Application
from humatheque.application.vues import (
    EntreeLot, EtatSpec, Historique, Reglable, ResumeVersion, VueApercu, VueBucket, VueDossier, VueLot, VueLots, VueNotice,
)
from humatheque.notice.validation import Marqueur
from humatheque.store import Lot

routeur = APIRouter(tags=["api"])


def _app(request: Request) -> Application:
    from humatheque.web import application_courante

    return application_courante(request)


@routeur.get("/spec", response_model=EtatSpec)
def spec(request: Request) -> EtatSpec:
    return _app(request).etat_spec()


@routeur.post("/spec/recharger", response_model=EtatSpec)
def recharger_spec(request: Request) -> EtatSpec:
    return _app(request).recharger_spec()


@routeur.post("/lots", response_model=Lot, status_code=201)
def creer_lot(request: Request, entree: EntreeLot) -> Lot:
    return _app(request).creer_lot(entree)


class Archivage(BaseModel):
    archive: bool = True


@routeur.post("/lots/{lot_id}/archive", response_model=Lot)
def archiver_lot(request: Request, lot_id: str, r: Archivage) -> Lot:
    """Archiver (ou désarchiver) un lot terminé ; il disparaît des listes, rien n'est effacé."""
    return _app(request).archiver_lot(lot_id, r.archive)


class ValidationLot(BaseModel):
    auteur: str


@routeur.post("/lots/{lot_id}/validation")
def valider_notices_lot(request: Request, lot_id: str, r: ValidationLot) -> dict:
    """Validation groupée : valide les notices du lot sans point à valider (décision du 04/12)."""
    return _app(request).valider_notices_lot(lot_id, r.auteur).model_dump()


@routeur.post("/lots/{lot_id}/verification-bucket")
def verifier_bucket_lot(request: Request, lot_id: str) -> dict:
    """Présence des images du lot dans le bucket (retour du 04/12) ; noté sur chaque dossier."""
    return _app(request).verifier_bucket_lot(lot_id).model_dump()


class RetraitDocuments(BaseModel):
    dossiers: list[str]
    auteur: str


@routeur.post("/lots/{lot_id}/retrait")
def retirer_du_lot(request: Request, lot_id: str, r: RetraitDocuments) -> dict:
    """Retire du lot les dossiers indiqués qui sont en incident (les autres sont laissés)."""
    return _app(request).retirer_du_lot(lot_id, r.dossiers, r.auteur).model_dump()


@routeur.delete("/lots/{lot_id}")
def supprimer_lot(request: Request, lot_id: str) -> dict:
    """Suppression définitive d'un lot archivé (dossiers, notices, images téléversées)."""
    return {"dossiers_supprimes": _app(request).supprimer_lot(lot_id)}


class Purge(BaseModel):
    vides: bool = True
    jours: int | None = None


@routeur.post("/historique/purge")
def purger_historique(request: Request, r: Purge) -> dict:
    return {"supprimees": _app(request).purger_historique(r.vides, r.jours)}


@routeur.get("/lots", response_model=VueLots)
def lister_lots(request: Request, etat: str = "", declencheur: str = "", type_document: str = "") -> VueLots:
    return _app(request).vue_lots(etat, declencheur, type_document)


@routeur.get("/lots/{lot_id}", response_model=VueLot)
def lot(request: Request, lot_id: str, filtre: str = "tous", q: str = "") -> VueLot:
    return _app(request).vue_lot(lot_id, filtre, q)


@routeur.get("/lots/{lot_id}/rapport.csv", response_class=PlainTextResponse)
def rapport(request: Request, lot_id: str) -> str:
    return _app(request).export_csv(lot_id)


@routeur.get("/lots/{lot_id}/notices.{format_}")
def notices(request: Request, lot_id: str, format_: Literal["mrc", "xml"]) -> Response:
    """Notices produites du lot : ISO 2709 (`mrc`) ou UNIMARC/XML (`xml`)."""
    return Response(_app(request).export_notices(lot_id, format_),
                    media_type="application/marc" if format_ == "mrc" else "application/xml")


@routeur.get("/dossiers/{dossier_id}", response_model=VueDossier)
def dossier(request: Request, dossier_id: str) -> VueDossier:
    return _app(request).vue_dossier(dossier_id)


class Relance(BaseModel):
    depuis: str | None = None


@routeur.get("/dossiers/{dossier_id}/apercu", response_model=VueApercu)
def apercu(request: Request, dossier_id: str) -> VueApercu:
    return _app(request).vue_apercu(dossier_id)


@routeur.post("/dossiers/{dossier_id}/relancer", response_model=VueDossier)
def relancer(request: Request, dossier_id: str, corps: Relance | None = None) -> VueDossier:
    return _app(request).relancer(dossier_id, corps.depuis if corps else None)


class Resolution(BaseModel):
    auteur: str
    commentaire: str = ""
    provenance: str | None = None
    type_document: Literal["these", "memoire"] | None = None
    service: Literal["alma", "sudoc"] | None = None
    exception: int | None = None
    ppn: str | None = None
    code: str | None = None


class ChoixPpn(BaseModel):
    auteur: str
    choix: dict[int, str | None] = Field(description="index de l'exception → PPN (null : sans lien)")


@routeur.post("/dossiers/{dossier_id}/resolutions/ppns", response_model=VueDossier)
def resoudre_ppns(request: Request, dossier_id: str, r: ChoixPpn) -> VueDossier:
    """Plusieurs exceptions IdRef d'un coup (tout ou rien, une seule relance)."""
    return _app(request).choisir_ppns(dossier_id, r.choix, r.auteur)


@routeur.post("/dossiers/{dossier_id}/resolutions/{type_}", response_model=VueDossier)
def resoudre(request: Request, dossier_id: str, type_: Literal["type", "provenance", "faux-positif", "ppn", "dewey",
                                                              "hors-outil", "notice-existante"], r: Resolution) -> VueDossier:
    a = _app(request)
    if type_ == "type":
        return a.choisir_type(dossier_id, r.type_document or "", r.auteur, r.commentaire)
    if type_ == "provenance":
        return a.choisir_provenance(dossier_id, r.provenance or "", r.auteur, r.commentaire)
    if type_ == "faux-positif":
        return a.declarer_faux_positif(dossier_id, r.service or "", r.commentaire, r.auteur)
    if type_ == "ppn":
        return a.choisir_ppn(dossier_id, r.exception if r.exception is not None else -1, r.ppn, r.auteur)
    if type_ == "dewey":
        return a.choisir_dewey(dossier_id, r.exception if r.exception is not None else -1, r.code or "", r.auteur)
    if type_ == "notice-existante":
        return a.confirmer_notice_existante(dossier_id, r.commentaire, r.auteur)
    return a.traiter_hors_outil(dossier_id, r.commentaire, r.auteur)


# ---------------------------------------------------------------- règles (SPEC §8.1)
class ValeursPipeline(BaseModel):
    valeurs: dict[str, str | None] = Field(default_factory=dict,
                                           description="type, ephe, étape.variable (ex. sudoc.status) : codes de l'API")
    dossier: str | None = Field(None, description="reprendre les codes d'un dossier")


class DemandeApercu(BaseModel):
    profil: str
    dossier: str | None = None


@routeur.get("/regles")
def regles(request: Request) -> dict:
    """Fichiers de règles tels que chargés, version et rapport du vérificateur."""
    a = _app(request)
    return {"version": a.regles.version, "fichiers": a.fichiers_regles(), "rapport": a.etat_spec().model_dump()}


@routeur.post("/regles/pipeline")
def essayer_pipeline(request: Request, d: ValeursPipeline) -> dict:
    """Parcours du pipeline (résultat de chaque étape jusqu'au premier arrêt)."""
    a = _app(request)
    return a.essayer_pipeline(a.valeurs_dossier(d.dossier) if d.dossier else d.valeurs).model_dump()


@routeur.post("/regles/apercu")
def apercu_profil(request: Request, d: DemandeApercu) -> dict:
    return _app(request).apercu_profil(d.profil, d.dossier).model_dump()


@routeur.get("/historique", response_model=Historique)
def historique(request: Request) -> Historique:
    return _app(request).historique()


# ---------------------------------------------------------------- notice éditable (SPEC §9.2)
class TexteNotice(BaseModel):
    texte: str


class EnregistrementNotice(BaseModel):
    texte: str
    auteur: str
    version: int = Field(description="version courante sur laquelle porte l'édition")


class Auteur(BaseModel):
    auteur: str


@routeur.get("/notices/{dossier_id}", response_model=VueNotice)
def notice(request: Request, dossier_id: str) -> VueNotice:
    return _app(request).vue_notice(dossier_id)


@routeur.put("/notices/{dossier_id}", response_model=VueNotice)
def enregistrer_notice(request: Request, dossier_id: str, corps: EnregistrementNotice) -> VueNotice:
    return _app(request).enregistrer_notice(dossier_id, corps.texte, corps.auteur, corps.version)


@routeur.get("/notices/{dossier_id}/versions", response_model=list[ResumeVersion])
def versions(request: Request, dossier_id: str) -> list[ResumeVersion]:
    return _app(request).vue_notice(dossier_id).versions


@routeur.post("/notices/{dossier_id}/validation", response_model=list[Marqueur])
def validation(request: Request, dossier_id: str, corps: TexteNotice) -> list[Marqueur]:
    return _app(request).valider_texte(dossier_id, corps.texte)


@routeur.post("/notices/{dossier_id}/valider", response_model=VueNotice)
def valider(request: Request, dossier_id: str, corps: Auteur) -> VueNotice:
    return _app(request).valider_notice(dossier_id, corps.auteur)


@routeur.post("/notices/{dossier_id}/propositions/{numero}/{choix}", response_model=VueNotice)
def proposition(request: Request, dossier_id: str, numero: int, choix: Literal["reporter", "ignorer"],
                corps: Auteur) -> VueNotice:
    a = _app(request)
    if choix == "reporter":
        return a.reporter_proposition(dossier_id, numero, corps.auteur)
    return a.ignorer_proposition(dossier_id, numero, corps.auteur)



# ---------------------------------------------------------------- stockage S3 (SPEC §3.1)
class Selection(BaseModel):
    identifiants: list[str]
    fournisseur: str | None = None
    reglages_services: dict[str, dict] = {}


@routeur.get("/reglables", response_model=list[Reglable])
def reglables(request: Request) -> list[Reglable]:
    return _app(request).reglables()


@routeur.post("/minio/balayage", response_model=VueBucket)
def balayage(request: Request) -> VueBucket:
    return _app(request).balayer("manuel")


@routeur.post("/minio/lots", response_model=Lot, status_code=201)
def lancer_selection(request: Request, selection: Selection) -> Lot:
    return _app(request).lancer_selection(selection.identifiants, selection.fournisseur,
                                          reglages=selection.reglages_services)



# ---------------------------------------------------------------- administration (étape 8)
from humatheque.application.administration import ReglagesAdmin, Sante  # noqa: E402
from humatheque.application.planificateur import EtatPlanificateur  # noqa: E402


class ModificationReglages(BaseModel):
    reglages: ReglagesAdmin
    auteur: str


@routeur.get("/admin/reglages", response_model=ReglagesAdmin)
def lire_reglages(request: Request) -> ReglagesAdmin:
    return _app(request).reglages_admin()


@routeur.put("/admin/reglages", response_model=ReglagesAdmin)
def ecrire_reglages(request: Request, corps: ModificationReglages) -> ReglagesAdmin:
    return _app(request).modifier_reglages_admin(corps.reglages, corps.auteur)


@routeur.get("/admin/sante", response_model=list[Sante])
def sante(request: Request) -> list[Sante]:
    return _app(request).sante()


@routeur.get("/admin/planificateur", response_model=EtatPlanificateur)
def planificateur(request: Request) -> EtatPlanificateur:
    from humatheque.web import planificateur_courant

    return planificateur_courant(request).etat()


# ---------------------------------------------------------------- services déclarés (08/12)
class NouveauService(BaseModel):
    nom: str
    profil: str
    url: str
    auteur: str
    cle_env: str = ""
    seuil: float | None = None


class ServiceModifie(BaseModel):
    profil: str
    url: str
    auteur: str
    cle_env: str = ""
    seuil: float | None = None


class ServicesProjet(BaseModel):
    """Par type (alma, sudoc, idref, dewey) : {service, actif, url}."""
    services: dict[str, dict[str, Any]]
    auteur: str


@routeur.get("/admin/nnt")
def registre_nnt(request: Request, limite: int = 200) -> list[dict]:
    """NNT attribués (registre de l'instance, décision du 16/12), les plus récents d'abord."""
    from humatheque.nnt import RegistreNNT

    r = _app(request).reglages
    return [a.model_dump(mode="json") for a in RegistreNNT(r.racine / "data" / "nnt.db").liste(limite)]


@routeur.get("/admin/services")
def services_declares(request: Request) -> dict:
    """Services déclarés (communs aux projets) et choix du projet courant."""
    a = _app(request)
    return {"declares": a.services_declares(), "profils": a.profils_services(), "projet": a.services_projet()}


@routeur.post("/admin/services")
def ajouter_service(request: Request, s: NouveauService) -> dict:
    return _app(request).ajouter_service(s.nom, s.profil, s.url, s.cle_env, s.seuil, s.auteur).model_dump(mode="json")


@routeur.put("/admin/services/{nom}")
def modifier_service(request: Request, nom: str, s: ServiceModifie) -> dict:
    """Modifie un service livré ou ajouté (le nom reste : c'est lui que les projets ont choisi)."""
    return _app(request).modifier_service(nom, s.profil, s.url, s.cle_env, s.seuil, s.auteur).model_dump(mode="json")


@routeur.delete("/admin/services/{nom}/modifications")
def retablir_service(request: Request, nom: str) -> dict:
    """Service livré : efface ses modifications, .env s'applique de nouveau."""
    _app(request).retablir_service(nom)
    return {"retabli": nom}


@routeur.delete("/admin/services/{nom}")
def retirer_service(request: Request, nom: str) -> dict:
    _app(request).retirer_service(nom)
    return {"retire": nom}


@routeur.put("/admin/services-projet")
def choisir_services(request: Request, c: ServicesProjet) -> dict:
    """Choix du projet : passer de dewey-classifier à dewey-encoder sans modifier le code."""
    return _app(request).enregistrer_services_projet(c.services, c.auteur)
