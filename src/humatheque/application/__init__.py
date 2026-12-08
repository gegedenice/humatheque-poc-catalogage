"""Couche de services (SPEC §9.1) : chaque écran et chaque action passe par une
fonction de `Application`, qui renvoie des modèles pydantic. Aucune logique
métier dans les routes ni dans les gabarits.

Les dossiers sont traités en tâche de fond par un exécuteur borné
(`MAX_WORKERS`) ; les tests injectent un exécuteur synchrone.
"""

from __future__ import annotations

import csv
import io
import re
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from humatheque.application.vues import (
    Accueil, Bilan, ChampVue, DossierBucket, EntreeLot, EtapeVue, EtatSpec, Historique, ImageVue, Indicateurs,
    LigneException, LigneJournal, Reglable, ResultatRecherche, ResumeLot, RetraitLot, ValidationGroupee, VerificationBucket, VueApercu, VueBucket, VueDossier, VueLot, VueLots, VueNotice, resume_version,
)
from humatheque import issues
from humatheque.application.catalogueurs import Catalogueurs
from humatheque.application.alertes import regrouper
from humatheque.conversion import depuis_iso, vers_iso
from humatheque.config import charger_yaml
from humatheque import ingestion
from humatheque.config import Reglages, reglages as reglages_par_defaut
from humatheque.notice import analyse as notice_analyse
from humatheque.notice import validation as notice_validation
from humatheque.notice import versions as nv
from humatheque.regles import Regles, ReglesInvalides, charger_regles, verifier
from humatheque.store import Lot, Store
from humatheque.workflow.modeles import ordre_etapes
from humatheque.workflow import ETAPES, Document, Dossier, Services, Workflow, services_depuis_reglages
from humatheque.workflow import resolution as res

LIBELLES_ETAPES = {
    "extraction": "Extraction VLM", "provenance": "Provenance", "alma": "Vérification Alma",
    "sudoc": "Vérification Sudoc", "situation": "Notice à produire", "conversion": "Conversion",
    "idref_personnes": "IdRef personnes", "idref_organisations": "IdRef organismes",
    "dewey": "Classification Dewey", "generation": "Générateur UNIMARC",
}
# Catégorie d'un document traité (décision du 30/11) : les « terminés » se détaillent en
# notice créée, notice convertie, notice déjà existante (arrêt Alma / Sudoc, confirmée)
# et traité hors outil.
CATEGORIES = {"a_reprendre": "À reprendre", "incident": "Incident", "creee": "Notice créée",
              "convertie": "Notice convertie", "existante": "Notice déjà existante",
              "hors_outil": "Traité hors outil", "en_cours": "En cours"}
TERMINES = ("creee", "convertie", "existante", "hors_outil")
FILTRES = {"tous": None, "a_reprendre": ("a_reprendre",), "incidents": ("incident",), "termines": TERMINES,
           "creees": ("creee",), "converties": ("convertie",), "existantes": ("existante",),
           "hors_outil": ("hors_outil",), "a_valider": ("creee", "convertie"), "validees": ("creee", "convertie")}
# Filtres sur la validation de la notice (décision du 04/12) : False = à valider, True = validée
FILTRES_VALIDATION = {"a_valider": False, "validees": True}


def categorie(etat: str, d: Dossier) -> str:
    if etat != "termine":
        return "en_cours"
    if d.cloture:
        return "hors_outil"
    routage = d.routage or issues.TERMINE
    if routage == issues.INCIDENT:
        return "incident"
    if routage != issues.TERMINE:
        return "a_reprendre"
    if d.notice_convertie:
        return "convertie"
    return "creee" if d.notice else "existante"


def a_faire(c: str, statut_notice: str | None) -> str | None:
    """Ce qu'il reste à faire sur un document (assignable à un catalogueur, décisions du
    01/12 et du 04/12) : « a_reprendre », « incident », « a_valider » (notice créée ou
    convertie non validée) ; None si le document est réglé."""
    if c in ("a_reprendre", "incident"):
        return c
    if c in ("creee", "convertie") and statut_notice != "validée":
        return "a_valider"
    return None


def _motif_absence(images: list[str]) -> str:
    noms = ", ".join(u.rsplit("/", 1)[-1] for u in images[:3]) + (" …" if len(images) > 3 else "")
    return f"image absente du bucket : {noms}"


def _sans_accents(texte: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFD", texte.lower()) if not unicodedata.combining(c))


def _auteur(d: Dossier) -> str | None:
    a = (d.metadonnees or {}).get("author")
    return ", ".join(map(str, a)) if isinstance(a, list) else (str(a) if a else None)


def correspond(q: str, d: Dossier) -> bool:
    """Recherche dans la liste d'un lot : titre, chemin du document, auteur, PPN (Sudoc, Alma)."""
    termes = _sans_accents(q).split()
    if not termes:
        return True
    champs = [(d.metadonnees or {}).get("title"), d.document.id, _auteur(d), d.ppn_source,
              d.alma.ppn if d.alma else None]
    texte = _sans_accents(" ".join(str(c) for c in champs if c))
    return all(t in texte for t in termes)


def libelle_lot(lot: Lot, documents: list[str]) -> str:
    """Nom saisi, sinon : chemin S3 commun aux dossiers (« MM/CRALMI_MRM/CRALMI »), sinon les
    premiers documents ; chargement manuel : « Chargement manuel · premier fichier (+ n) »."""
    if lot.nom:
        return lot.nom
    if not documents:
        return f"Lot du {lot.cree_le:%d/%m/%Y}"
    if lot.declencheur == "manuel" and not any("/" in d for d in documents):
        reste = f" (+ {len(documents) - 1})" if len(documents) > 1 else ""
        return f"Chargement manuel · {documents[0]}{reste}"
    parties = [d.strip("/").split("/") for d in documents]
    commun: list[str] = []
    for segments in zip(*parties):
        if len(set(segments)) != 1:
            break
        commun.append(segments[0])
    if len(documents) == 1:
        return documents[0]
    if commun:
        return "/".join(commun)
    return ", ".join(documents[:2]) + (f" (+ {len(documents) - 2})" if len(documents) > 2 else "")
# Modèles ouverts ; Albert par défaut ; « vlm » devenu « vlm-local » (12/11, alias conservé)
FOURNISSEURS = ["albert", "vlm-local", "hf", "custom-hf-endpoint"]


class Introuvable(Exception):
    pass


class ActionImpossible(Exception):
    def __init__(self, message: str, details: list | None = None) -> None:
        super().__init__(message)
        self.details = details or []


class Conflit(Exception):
    """Modification concurrente (version de base dépassée)."""


class ExecuteurSynchrone(Executor):
    """Exécute immédiatement (tests, ligne de commande)."""

    def submit(self, fn: Callable, /, *args: Any, **kwargs: Any) -> Future:
        f: Future = Future()
        try:
            f.set_result(fn(*args, **kwargs))
        except BaseException as e:  # noqa: BLE001 (remonté par le Future)
            f.set_exception(e)
        return f


FabriqueServices = Callable[[Regles, str | None], Services]


def _identifiant(prefixe: str = "") -> str:
    return f"{prefixe}{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def documents_depuis_liste(texte: str) -> list[list[str]]:
    """Liste d'URL, une par ligne (format de minio_urls.txt, suffixe « FAIT » ignoré) :
    un document d'une image par ligne."""
    docs = []
    for ligne in (texte or "").splitlines():
        ligne = re.sub(r"\s+FAIT\s*$", "", ligne.strip())
        if ligne and not ligne.startswith("#"):
            docs.append([ligne])
    return docs


from humatheque.application.administration import Administration  # noqa: E402
from humatheque.application.regles_admin import AdministrationRegles, ReglesRefusees  # noqa: E402,F401
from humatheque.application.prompts import Prompts  # noqa: E402
from humatheque.application.studio import Studio  # noqa: E402


def nom_de_fichier(identifiant: str) -> str:
    """Identifiant du document → nom de fichier ASCII, sans l'extension de l'image
    (« TH/Thèse-01/page.png » → « TH_These-01_page »)."""
    import unicodedata

    racine = re.sub(r"\.(png|jpe?g|tiff?|webp|gif|bmp|pdf)$", "", identifiant, flags=re.I)
    ascii_ = unicodedata.normalize("NFKD", racine).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9-]+", "_", ascii_).strip("_") or "notice"


def parcours(d) -> list[dict]:
    """Étapes du pipeline traversées par le dossier : valeurs lues, chemin, résultat (journal)."""
    return [e.detail for e in d.journal
            if e.type == "decision" and isinstance(e.detail, dict) and "chemin" in e.detail and "etape" in e.detail]


class Application(Administration, AdministrationRegles, Studio, Prompts, Catalogueurs):
    def __init__(self, store: Store | None = None, reglages: Reglages | None = None,
                 fabrique: FabriqueServices | None = None, executeur: Executor | None = None,
                 regles: Regles | None = None, depot: "ingestion.Depot | None | bool" = True) -> None:
        self.reglages = reglages or reglages_par_defaut()
        self.store = store or Store(self.reglages.dossier_data / "humatheque.db")
        self.fabrique = fabrique or (lambda regles, fournisseur: services_depuis_reglages(
            regles, fournisseur, self.config_services_projet(), self.reglages))
        self.executeur = executeur or ThreadPoolExecutor(max_workers=self.reglages.max_workers)
        self._verrou = threading.Lock()
        # depot=True : stockage S3 d'après MINIO_* (None s'il n'est pas configuré)
        self.depot = ingestion.depot_depuis_reglages(self.reglages) if depot is True else (depot or None)
        self.regles = regles or charger_regles(self.reglages)
        self._rapport = verifier(self.regles)

    # ============================================================ règles (SPEC §8)
    def etat_spec(self) -> EtatSpec:
        s, r = self.regles, self._rapport
        return EtatSpec(emplacement=s.emplacement, version=s.version,
                        avertissements=s.avertissements, constats=r.constats,
                        nb_erreurs=len(r.erreurs), nb_avertissements=len(r.avertissements))

    def recharger_spec(self) -> EtatSpec:
        """Relit les règles ; des fichiers illisibles laissent en place les règles chargées."""
        try:
            regles = charger_regles(self.reglages)
        except ReglesInvalides as e:
            raise ActionImpossible(f"règles illisibles, rechargement refusé : {e}") from e
        with self._verrou:
            self.regles = regles
            self._rapport = verifier(regles)
        return self.etat_spec()

    def accueil(self) -> Accueil:
        return Accueil(spec=self.etat_spec(), fournisseurs=FOURNISSEURS,
                       fournisseur_defaut=self.reglages_admin().fournisseur,
                       lots=[self._resume(l) for l in self.store.lots(10)], reglables=self.reglables())

    # ============================================================ paramètres avancés (SPEC §3)
    def config_dewey(self) -> str:
        """Clé de config/services.yaml du service Dewey choisi par le projet (08/12)."""
        from humatheque.services import catalogue

        return catalogue.config_du_profil(catalogue.resoudre(self.reglages, self.services_projet()["dewey"]["service"]).profil)

    def reglables_config(self) -> list[Reglable]:
        """Paramètres réglables et défauts de config/services.yaml ; pour Dewey, ceux du
        profil du service choisi par le projet (valeurs permises : `choix` du profil)."""
        cfg = charger_yaml("services")
        sortie = []
        for r in cfg.get("reglables") or []:
            conf = cfg[self.config_dewey() if r["service"] == "dewey" else r["service"]]
            if r["parametre"] not in conf["parametres"]:  # ex. seuil_tete avec dewey-classifier
                continue
            choix = r.get("choix") or (conf.get("choix") or {}).get(r["parametre"])
            sortie.append(Reglable(defaut=conf["parametres"][r["parametre"]], **{**r, "choix": choix}))
        return sortie

    def reglables(self) -> list[Reglable]:
        """Défauts proposés : config/services.yaml, puis réglages de l'administration."""
        admin = self.reglages_admin().reglages_services
        sortie = []
        for r in self.reglables_config():
            choisi = admin.get(r.service, {}).get(r.parametre, r.defaut)
            if r.choix and str(choisi) not in r.choix:  # ex. « albert » après le passage à dewey-encoder
                choisi = r.defaut
            sortie.append(r.model_copy(update={"defaut": choisi}))
        return sortie

    def valider_reglages(self, valeurs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Réglages du lot : seuls les paramètres déclarés réglables, dans leurs bornes ;
        les valeurs égales au défaut sont omises."""
        permis = {(r.service, r.parametre): r for r in self.reglables_config()}
        retenus: dict[str, dict[str, Any]] = {}
        for service, params in (valeurs or {}).items():
            for parametre, brut in (params or {}).items():
                r = permis.get((service, parametre))
                if r is None:
                    raise ActionImpossible(f"paramètre non réglable : {service}.{parametre}")
                if brut in (None, ""):
                    continue
                if r.choix:
                    if str(brut) not in r.choix:
                        raise ActionImpossible(f"{r.libelle} : « {brut} » hors de {', '.join(r.choix)}")
                    valeur: Any = str(brut)
                else:
                    try:
                        valeur = float(str(brut).replace(",", "."))
                    except ValueError as e:
                        raise ActionImpossible(f"{r.libelle} : nombre attendu, « {brut} » reçu") from e
                    if (r.min is not None and valeur < r.min) or (r.max is not None and valeur > r.max):
                        raise ActionImpossible(f"{r.libelle} : {valeur} hors de [{r.min}, {r.max}]")
                if valeur != r.defaut:
                    retenus.setdefault(service, {})[parametre] = valeur
        return retenus

    # ============================================================ envois
    def enregistrer_televersement(self, fichiers: list[tuple[str, bytes]], un_seul_document: bool) -> list[list[str]]:
        """Images téléversées → data/uploads ; un document multi-images ou un par fichier."""
        if not fichiers:
            raise ActionImpossible("aucun fichier téléversé")
        dossier = self.reglages.dossier_uploads / secrets.token_hex(6)
        dossier.mkdir(parents=True, exist_ok=True)
        chemins = []
        for i, (nom, contenu) in enumerate(fichiers, start=1):
            sur = re.sub(r"[^\w.-]", "_", Path(nom or "image").name)[:80] or "image"
            chemin = dossier / f"{i:03d}_{sur}"
            chemin.write_bytes(contenu)
            chemins.append(str(chemin))
        return [chemins] if un_seul_document else [[c] for c in chemins]

    def creer_lot(self, entree: EntreeLot) -> Lot:
        # Un dossier vide du bucket reste un document (invalide, ING-F-008) ; ailleurs, on l'écarte.
        docs = entree.documents if entree.source in ("minio", "dossiers") else [d for d in entree.documents if d]
        if not docs:
            raise ActionImpossible("aucun document à traiter")
        if entree.types and len(entree.types) != len(docs):
            raise ActionImpossible("un type par document attendu")
        from humatheque.extraction.fournisseurs import nom_fournisseur

        entree.fournisseur = nom_fournisseur(entree.fournisseur) or None
        if entree.fournisseur and entree.fournisseur not in FOURNISSEURS:
            raise ActionImpossible(f"fournisseur inconnu : {entree.fournisseur}")
        ids = entree.identifiants or [self._identifiant_document(d) for d in docs]
        reglages_lot = self.valider_reglages(entree.reglages_services)
        lot = Lot(id=_identifiant("L"), cree_le=datetime.now(UTC), mode=1 if len(docs) == 1 else 2,
                  declencheur=entree.declencheur, nb_documents=len(docs),
                  parametres={"type_document": entree.type_document,
                              "fournisseur": (f_m := self.fournisseur_effectif(entree.fournisseur))[0],
                              "modele": f_m[1],
                              "source": entree.source, "services": reglages_lot})
        self.store.creer_lot(lot)
        dossiers = []
        types = entree.types or [entree.type_document] * len(docs)
        for rang, (images, doc_id, type_doc) in enumerate(zip(docs, ids, types), start=1):
            d = Dossier(id=_identifiant("D"), document=Document(id=doc_id, type_document=type_doc, images=images))
            self.store.enregistrer_dossier(d, lot.id, rang, "en_attente")
            dossiers.append(d.id)
        self.store.noter_ingestion("traitement", entree.declencheur, ids, {"documents": len(ids)}, lot.id)
        for dossier_id in dossiers:
            self.executeur.submit(self._traiter, dossier_id)
        return lot

    @staticmethod
    def _identifiant_document(images: list[str]) -> str:
        """URL : chemin sans l'hôte (le nom de fichier seul est ambigu : page_de_titre.jpg
        se répète dans chaque dossier du bucket, constaté à l'essai réel du 04/11)."""
        from urllib.parse import unquote, urlsplit

        premiere = images[0]
        if premiere.startswith(("http://", "https://")):
            return unquote(urlsplit(premiere).path).strip("/") or premiere
        return Path(premiere).name

    # ============================================================ traitement
    def _traiter(self, dossier_id: str, depuis: str | None = None) -> None:
        ligne = self.store.ligne_dossier(dossier_id)
        d = self.store.dossier(dossier_id)
        if ligne is None or d is None:
            return
        lot = self.store.lot(ligne.lot_id)
        self.store.changer_etat(dossier_id, "en_cours")
        try:
            parametres = lot.parametres if lot else {}
            vlm = parametres.get("fournisseur")
            if vlm and parametres.get("modele"):
                vlm = f"{vlm}#{parametres['modele']}"  # modèle choisi en administration (extraction/fournisseurs.py)
            services = self.fabrique(self.regles, vlm)
            # Le dépôt qui a constitué les documents est celui qui lit leurs images.
            if self.depot is not None:
                services.depot = ingestion.LecteurBuckets(self.depot)  # tous les buckets du projet
            services.reglages_lot = (lot.parametres if lot else {}).get("services") or {}
            services.dossier_prompts = self.reglages.dossier_prompts  # prompts du projet
            # services désactivés pour le projet (04/12) : étapes ignorées
            services.inactifs = {c for c, v in self.services_projet().items() if not v["actif"]}
            Workflow(services).executer(d, depuis)
        except Exception as e:  # garde-fou : un dossier ne reste jamais « en cours »
            d.routage, d.motif_arret = issues.INCIDENT, f"erreur inattendue : {e}"
            d.noter("dossier", "alerte", d.motif_arret)
        self._enregistrer_production(d)
        self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, "termine")
        self._clore_si_termine(ligne.lot_id)

    def _enregistrer_production(self, d: Dossier) -> None:
        """Notice produite par le pipeline → version (sans écraser une édition)."""
        if d.notice_texte:
            texte, source = d.notice_texte, "générée"
        elif d.notice_convertie:
            texte, source = d.notice_convertie.texte, "convertie"
        else:
            return
        v = nv.enregistrer_production(self.store.versions(d.id), d.id, texte, source)
        if v is not None:
            self.store.ajouter_version(v)
            if v.statut == "proposée":
                d.noter("generation", "alerte", f"régénération proposée (version {v.numero}) : "
                                                "une version éditée existe, elle n'est pas écrasée")

    def _clore_si_termine(self, lot_id: str) -> None:
        lignes = self.store.lignes_du_lot(lot_id)
        if lignes and all(l.etat == "termine" for l in lignes):
            self.store.terminer_lot(lot_id)

    def _relancer(self, d: Dossier, depuis: str | None = None) -> None:
        ligne = self.store.ligne_dossier(d.id)
        assert ligne is not None
        self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, "en_attente")
        self.store.rouvrir_lot(ligne.lot_id)
        self.executeur.submit(self._traiter, d.id, depuis)

    # ============================================================ lots
    def _indicateurs(self, dossiers: list[tuple[Any, Dossier]], statuts: dict[str, str]) -> Indicateurs:
        """`statuts` : statut de la notice courante par dossier (store.statuts_notices)."""
        ind = Indicateurs(documents=len(dossiers))
        for ligne, d in dossiers:
            repris = any(e.type == "resolution" for e in d.journal)
            if ligne.etat != "termine":
                ind.en_cours += 1
                continue
            routage = d.routage or issues.TERMINE
            ind.par_routage[routage] = ind.par_routage.get(routage, 0) + 1
            c = categorie(ligne.etat, d)
            ind.par_categorie[c] = ind.par_categorie.get(c, 0) + 1
            if c in ("creee", "convertie"):
                if statuts.get(d.id) == "validée":
                    ind.validees += 1
                else:
                    ind.a_valider += 1
            if repris:
                ind.repris += 1
            if routage == issues.TERMINE and not repris:
                ind.passes_seuls += 1
            elif routage != issues.TERMINE and d.cloture is None:
                ind.en_attente += 1
        return ind

    def _resume(self, lot: Lot) -> ResumeLot:
        dossiers = self.store.dossiers_du_lot(lot.id)
        return ResumeLot(lot=lot, indicateurs=self._indicateurs(dossiers, self.store.statuts_notices(lot.id)), en_cours=lot.termine_le is None,
                         libelle=libelle_lot(lot, [d.document.id for _, d in dossiers]))

    def synthese_accueil(self) -> dict[str, int]:
        """Chiffres des widgets de l'accueil : lots, documents traités, à reprendre, historique."""
        v = self.vue_lots()
        return {"lots": v.total,
                "documents": sum(r.indicateurs.documents - r.indicateurs.en_cours for r in v.lots),
                "a_reprendre": sum(r.indicateurs.en_attente for r in v.lots),
                "ingestions": len(self.historique().ingestions)}

    def vue_lots(self, etat: str = "", declencheur: str = "", type_document: str = "",
                 limite: int = 200) -> VueLots:
        """Lots les plus récents, filtrés par état (en_cours / termines), déclencheur et type."""
        if etat not in ("", "en_cours", "termines", "archives"):
            raise ActionImpossible(f"état de lot inconnu : {etat}")
        tous = self.store.lots(limite, archives=etat == "archives")
        retenus = [l for l in tous
                   if (etat in ("", "archives") or (l.termine_le is None) == (etat == "en_cours"))
                   and (not declencheur or l.declencheur == declencheur)
                   and (not type_document or l.parametres.get("type_document") == type_document)]
        resumes = [self._resume(l) for l in retenus]
        return VueLots(lots=resumes, a_reprendre=sorted((r for r in resumes if not r.en_cours and r.indicateurs.en_attente),
                                           key=lambda r: -r.indicateurs.en_attente),
                       etat=etat, declencheur=declencheur, type_document=type_document,
                       declencheurs=sorted({l.declencheur for l in tous}), total=len(tous),
                       archivables=0 if etat == "archives" else sum(1 for r in resumes if r.archivable))

    def vue_lot(self, lot_id: str, filtre: str = "tous", q: str = "", assigne: str = "", etape: str = "") -> VueLot:
        """Un lot : indicateurs, et la liste de ses documents filtrée par catégorie
        (FILTRES) et par recherche ; à reprendre d'abord, puis incidents, puis terminés."""
        lot = self.store.lot(lot_id)
        if lot is None:
            raise Introuvable(f"lot {lot_id}")
        if filtre not in FILTRES:
            filtre = "tous"
        dossiers = self.store.dossiers_du_lot(lot_id)
        statuts = self.store.statuts_notices(lot_id)
        ordre = {c: i for i, c in enumerate(CATEGORIES)}
        file, total, etapes_possibles = [], 0, {}
        for ligne, d in dossiers:
            c = categorie(ligne.etat, d)
            if c == "en_cours":
                continue
            ouvertes_ = [e for e in d.exceptions if not e.resolue]
            etape_d = d.etape_arret or (ouvertes_[0].etape if ouvertes_ else None)
            if etape_d:
                etapes_possibles[etape_d] = LIBELLES_ETAPES.get(etape_d, etape_d)
            if FILTRES[filtre] and c not in FILTRES[filtre]:
                continue
            validee = c in ("creee", "convertie") and statuts.get(d.id) == "validée"
            if filtre in FILTRES_VALIDATION and validee != FILTRES_VALIDATION[filtre]:
                continue
            a_qui = d.assignation.a if d.assignation else None
            if assigne and (a_qui is not None if assigne == "-" else a_qui != assigne):
                continue
            if etape and etape_d != etape:
                continue
            total += 1
            if not correspond(q, d):
                continue
            ouvertes = ouvertes_
            motif = d.motif_arret or ("; ".join(e.objet + " : " + e.motif for e in ouvertes[:2]) if ouvertes else None)
            if c in ("creee", "convertie") and not motif:
                motif = d.decision.motif if d.decision else None
            if d.images_absentes:
                motif = _motif_absence(d.images_absentes)
            file.append(LigneException(
                dossier_id=d.id, document_id=d.document.id, titre=(d.metadonnees or {}).get("title"),
                etape=etape_d, etape_libelle=LIBELLES_ETAPES.get(etape_d or "", etape_d), motif=motif,
                routage=d.routage or issues.TERMINE, traite=d.cloture is not None,
                repris=any(e.type == "resolution" for e in d.journal), nb_exceptions=len(ouvertes),
                categorie=c, auteur=_auteur(d), assigne=d.assignation.a if d.assignation else None,
                validee=validee, a_faire=a_faire(c, statuts.get(d.id)), image_absente=bool(d.images_absentes)))
        file.sort(key=lambda l: ordre[l.categorie])
        return VueLot(lot=lot, indicateurs=self._indicateurs(dossiers, statuts), en_cours=lot.termine_le is None,
                      filtre=filtre, file=file, journal=self._journal_lot(lot, dossiers),
                      etapes=self._avancement(dossiers), q=q.strip(), total_filtre=total, assigne=assigne,
                      etape=etape, etapes_possibles=dict(sorted(etapes_possibles.items(),
                                                                key=lambda x: ordre_etapes(list(self.regles.etapes)).index(x[0])
                                                                if x[0] in ordre_etapes(list(self.regles.etapes)) else 99)),
                      libelle=libelle_lot(lot, [d.document.id for _, d in dossiers]))

    def rechercher(self, q: str, archives: bool = False, limite: int = 200) -> list[ResultatRecherche]:
        """Recherche dans tous les lots (titre, chemin, auteur, PPN), les plus récents d'abord ;
        `archives` : inclure les lots archivés."""
        if not q.strip():
            return []
        resultats = []
        for lot in self.store.lots(10000, archives=None if archives else False):
            dossiers = self.store.dossiers_du_lot(lot.id)
            libelle, statuts = None, None
            for ligne, d in dossiers:
                if not correspond(q, d):
                    continue
                statuts = statuts if statuts is not None else self.store.statuts_notices(lot.id)
                c = categorie(ligne.etat, d)
                libelle = libelle or libelle_lot(lot, [x.document.id for _, x in dossiers])
                resultats.append(ResultatRecherche(
                    dossier_id=d.id, document_id=d.document.id, titre=(d.metadonnees or {}).get("title"),
                    auteur=_auteur(d), lot_id=lot.id, lot_libelle=libelle, categorie=c,
                    assigne=d.assignation.a if d.assignation else None, archive=lot.archive_le is not None,
                    a_faire=a_faire(c, statuts.get(d.id))))
                if len(resultats) >= limite:
                    return resultats
        return resultats

    def notice_idref(self, ppn: str):
        """Notice IdRef d'un PPN proposé (forme, dates, 340), pour aider au choix ; en cache
        30 jours, une erreur n'est pas mise en cache (décision du 30/11)."""
        from humatheque.services.idref_notice import NoticeIdref, lire

        ppn = ppn.strip().upper()
        cache = self.store.notice_idref(ppn)
        # cache antérieur à la 810 (04/12) : notice relue
        if cache and "sources" in cache[0] and datetime.now(UTC) - cache[1] < timedelta(days=30):
            return NoticeIdref(**cache[0])
        n = lire(ppn, self.reglages.idref_notice_url)
        if not n.erreur:
            self.store.ecrire_notice_idref(ppn, n.model_dump())
        return n

    def archiver_lot(self, lot_id: str, archive: bool = True) -> Lot:
        """Archiver (masquer des listes, réversible) ou désarchiver un lot (décision du 30/11).
        Seul un lot terminé dont tous les documents sont réglés s'archive (décision du 04/12) :
        notice validée, notice déjà existante ou traité hors outil."""
        lot = self.store.lot(lot_id)
        if lot is None:
            raise Introuvable(f"lot {lot_id}")
        if archive and lot.termine_le is None:
            raise ActionImpossible("un lot en cours ne s'archive pas")
        if archive:
            ind = self._resume(lot).indicateurs
            if ind.regles != ind.documents:
                reste = [f"{ind.a_valider} notice(s) à valider" if ind.a_valider else "",
                         f"{ind.en_attente} document(s) à reprendre ou en incident" if ind.en_attente else ""]
                raise ActionImpossible("lot non archivable : " + ", ".join(x for x in reste if x))
        self.store.archiver_lot(lot_id, archive)
        return self.store.lot(lot_id)

    def archiver_lots_termines(self) -> int:
        """Archive les lots terminés dont tous les documents sont réglés."""
        n = 0
        for lot in self.store.lots(10000):
            r = self._resume(lot)
            if r.archivable:
                self.store.archiver_lot(lot.id, True)
                n += 1
        return n

    def supprimer_lot(self, lot_id: str) -> int:
        """Suppression définitive d'un lot archivé : dossiers, versions de notice et images
        téléversées. Les dossiers S3 du lot redeviennent « nouveaux » au balayage suivant."""
        lot = self.store.lot(lot_id)
        if lot is None:
            raise Introuvable(f"lot {lot_id}")
        if lot.archive_le is None:
            raise ActionImpossible("archiver le lot avant de le supprimer")
        dossiers = self.store.dossiers_du_lot(lot_id)
        for _, d in dossiers:
            self._effacer_televersements(d)
        self.store.supprimer_lot(lot_id)
        return len(dossiers)

    def _effacer_televersements(self, d: Dossier) -> None:
        """Images téléversées du dossier (les images du bucket ne sont jamais touchées)."""
        uploads = (self.reglages.dossier_uploads).resolve()
        for image in d.document.images:
            chemin = Path(image).resolve() if not str(image).startswith(("http", "s3:")) else None
            if chemin and uploads in chemin.parents and chemin.is_file():
                chemin.unlink()
                if chemin.parent != uploads and not any(chemin.parent.iterdir()):
                    chemin.parent.rmdir()

    def verifier_bucket_lot(self, lot_id: str) -> VerificationBucket:
        """Retour du 04/12 : les images de chaque document sont-elles encore dans le bucket
        (déplacées ou supprimées depuis le traitement) ? Le résultat est noté sur chaque
        dossier (`images_absentes`, journal) ; une image revenue efface le signalement.
        Lancée par le catalogueur seulement (bouton du lot), jamais d'office."""
        if self.store.lot(lot_id) is None:
            raise Introuvable(f"lot {lot_id}")
        if self.depot is None:
            raise ActionImpossible("aucun bucket configuré : rien à vérifier")
        bilan = VerificationBucket()
        for ligne, d in self.store.dossiers_du_lot(lot_id):
            images = [u for u in d.document.images if str(u).startswith("s3://")]
            if not images:
                bilan.hors_bucket += 1
                continue
            try:
                absentes = [u for u in images if not ingestion.existe_uri(self.depot, u)]
            except ingestion.DepotIndisponible as e:
                raise ActionImpossible(f"bucket injoignable, vérification interrompue : {e}") from e
            bilan.verifies += 1
            if absentes:
                bilan.absents.append(d.document.id)
            if absentes != d.images_absentes:
                d.images_absentes = absentes
                d.noter("dossier", "verification_bucket",
                        _motif_absence(absentes) if absentes else "images de nouveau présentes dans le bucket")
                self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, ligne.etat)
        return bilan

    def retirer_du_lot(self, lot_id: str, dossier_ids: list[str], auteur: str) -> RetraitLot:
        """Retour du 04/12 : retire du lot les documents cochés qui sont en incident (les
        autres sont laissés). Dossiers et versions de notice supprimés, images téléversées
        effacées, trace dans le journal du lot. Leur chemin dans le bucket redevient
        « nouveau » : un balayage les reprend s'ils y sont encore (ou ailleurs, déplacés)."""
        lot = self.store.lot(lot_id)
        if lot is None:
            raise Introuvable(f"lot {lot_id}")
        if not auteur:
            raise ActionImpossible("indiquez votre nom pour retirer des documents")
        coches = set(dossier_ids)
        bilan, retires = RetraitLot(), []
        for ligne, d in self.store.dossiers_du_lot(lot_id):
            if ligne.id not in coches:
                continue
            if categorie(ligne.etat, d) != "incident":
                bilan.laisses += 1
                continue
            retires.append(d)
        if not retires:
            raise ActionImpossible("aucun des documents cochés n'est en incident : seuls les incidents se retirent")
        for d in retires:
            self._effacer_televersements(d)
        self.store.retirer_dossiers(lot_id, [d.id for d in retires], {
            "le": datetime.now(UTC).isoformat(), "auteur": auteur,
            "documents": [d.document.id for d in retires],
            "absents": sum(1 for d in retires if d.images_absentes)})
        bilan.retires = [d.document.id for d in retires]
        self._clore_si_termine(lot_id)
        return bilan

    def renommer_lot(self, lot_id: str, nom: str) -> Lot:
        """Nom du lot saisi par un catalogueur ; vide : retour au libellé calculé."""
        if self.store.lot(lot_id) is None:
            raise Introuvable(f"lot {lot_id}")
        self.store.renommer_lot(lot_id, nom.strip()[:200] or None)
        return self.store.lot(lot_id)

    def _avancement(self, dossiers: list[tuple[Any, Dossier]]) -> list[dict[str, Any]]:
        lignes = []
        for nom in ordre_etapes(list(self.regles.etapes)):
            faits = sum(1 for _, d in dossiers if d.etapes[nom].statut not in ("a_faire",))
            en_echec = sum(1 for _, d in dossiers if d.etapes[nom].statut not in ("a_faire", "ok", "ignoree"))
            lignes.append({"etape": nom, "libelle": LIBELLES_ETAPES[nom], "faits": faits, "en_echec": en_echec,
                           "total": len(dossiers)})
        return lignes

    @staticmethod
    def _journal_lot(lot: Lot, dossiers: list[tuple[Any, Dossier]]) -> list[LigneJournal]:
        j = [LigneJournal(horodatage=lot.cree_le, texte=f"lot ouvert : {lot.nb_documents} document(s), "
                                                        f"{lot.parametres.get('type_document')}, "
                                                        f"fournisseur {lot.parametres.get('fournisseur')}")]
        fins = []
        for ligne, d in dossiers:
            if ligne.etat == "termine":
                texte = f"{d.document.id} → {d.routage or issues.TERMINE}"
                if d.motif_arret:
                    texte += f" ({d.motif_arret[:90]})"
                fins.append(LigneJournal(horodatage=ligne.maj_le, texte=texte))
        for r in lot.parametres.get("retraits", []):
            docs = r["documents"]
            fins.append(LigneJournal(horodatage=r["le"], texte=f"{len(docs)} document(s) en incident retiré(s) du lot "
                                     f"par {r['auteur']} : {', '.join(docs[:5])}{' …' if len(docs) > 5 else ''}"))
        j += sorted(fins, key=lambda l: l.horodatage or lot.cree_le)
        if lot.termine_le:
            auto = sum(1 for _, d in dossiers if (d.routage or issues.TERMINE) == issues.TERMINE)
            j.append(LigneJournal(horodatage=lot.termine_le,
                                  texte=f"lot clos : {auto} terminé(s), {len(dossiers) - auto} à reprendre ou en incident"))
        return j

    def historique(self) -> Historique:
        return Historique(ingestions=self.store.ingestions(),
                          lots=[self._resume(l) for l in self.store.lots(100, archives=None)],
                          balayages_vides=self.store.compter_purge(True, None))

    def purger_historique(self, vides: bool, jours: int | None) -> int:
        """Purge de l'historique (décision du 30/11) : balayages sans nouveau dossier, et/ou
        entrées de plus de `jours` jours. Les lots et leurs dossiers ne sont pas touchés."""
        if not vides and not jours:
            raise ActionImpossible("choisir les balayages vides ou une ancienneté")
        if jours is not None and jours < 1:
            raise ActionImpossible("ancienneté : au moins 1 jour")
        avant = datetime.now(UTC) - timedelta(days=jours) if jours else None
        return self.store.purger_ingestions(vides, avant)

    # ============================================================ dossiers
    def _dossier(self, dossier_id: str) -> Dossier:
        d = self.store.dossier(dossier_id)
        if d is None:
            raise Introuvable(f"dossier {dossier_id}")
        return d

    def vue_dossier(self, dossier_id: str) -> VueDossier:
        d = self._dossier(dossier_id)
        ligne = self.store.ligne_dossier(dossier_id)
        assert ligne is not None
        etapes = [EtapeVue(nom=n, libelle=LIBELLES_ETAPES[n], statut=e.statut, routage=e.routage, motif=e.motif,
                           duree=e.duree, tentatives=e.tentatives)
                  for n, e in sorted(d.etapes.items(), key=lambda x: (d.ordre or ETAPES).index(x[0]))]
        images = [ImageVue(url=self.url_image(i), nom=Path(i.split("?")[0]).name) for i in d.document.images]
        brut = d.extraction.extraction if d.extraction else {}
        ctx = d.contexte.valeurs if d.contexte else {}
        champs = [ChampVue(champ=c, brut=brut.get(c), normalise=ctx.get(c, (d.metadonnees or {}).get(c)))
                  for c in (d.metadonnees or {})]
        tel = {}
        if self._texte_a_exporter(d):
            tel.update({"Notice (ISO 2709)": "notice.mrc", "Notice (UNIMARC/XML)": "notice.xml"})
        if d.notice_source_iso:
            tel.update({"Notice source Sudoc (ISO 2709)": "source.mrc",
                        "Notice source Sudoc (UNIMARC/XML)": "source.xml"})
        titre = (d.contexte.valeurs.get("title") if d.contexte else None) or (d.metadonnees or {}).get("title")
        lot = self.store.lot(ligne.lot_id)
        lot_libelle = libelle_lot(lot, [l.document_id for l in self.store.lignes_du_lot(lot.id)]) if lot else ""
        return VueDossier(dossier=d, lot_id=ligne.lot_id, lot_libelle=lot_libelle, etat=ligne.etat, titre=titre,
                          etapes=etapes, images=images, champs=champs,
                          exceptions_ouvertes=sum(1 for e in d.exceptions if not e.resolue), telechargements=tel,
                          parcours=parcours(d), alertes=(alertes := regrouper(d.alertes, self.regles.alertes)),
                          bilan=self._bilan(d, ligne.etat, len(alertes)),
                          a_faire=a_faire(categorie(ligne.etat, d), c.statut if (c := nv.courante(self.store.versions(d.id))) else None))

    def _bilan(self, d: Dossier, etat: str, nb_alertes: int) -> Bilan:
        """Carte « Bilan » : le cas du dossier, l'étape concernée et le motif du pipeline."""
        ouvertes = sum(1 for e in d.exceptions if not e.resolue)
        routage = d.routage or issues.TERMINE
        etape = d.decision.etape if d.decision and d.decision.etape else d.etape_arret
        motif = d.motif_arret
        for p in reversed(parcours(d)):  # motif tel qu'écrit dans le pipeline
            if p.get("etape") == etape and p.get("motif"):
                motif = p["motif"]
                break
        if etat != "termine":
            cas = "en_cours"
        elif d.cloture:
            cas = "cloture"
        elif routage == issues.INCIDENT:
            cas, etape, motif = "incident", d.etape_arret, d.motif_arret
        elif d.notice_convertie:
            cas = "conversion"
        elif d.notice:
            cas = "notice_a_valider" if ouvertes else "notice"
        elif d.motif_arret:
            cas = "arret_a_reprendre" if routage == issues.A_REPRENDRE else "arret"
            if etape in ("alma", "sudoc") and "notice déjà présente" in (d.motif_arret or ""):
                motif = d.motif_arret
        else:
            cas = "sans_notice"
        libelle = self.regles.etapes[etape].libelle if etape in self.regles.etapes else LIBELLES_ETAPES.get(etape or "", etape)
        return Bilan(cas=cas, issue=routage, etape=etape, etape_libelle=libelle, motif=motif,
                     chemin=d.decision.situation if d.decision else None, points=ouvertes, nb_alertes=nb_alertes)

    def vue_apercu(self, dossier_id: str) -> VueApercu:
        """Images et notice finale, sans édition : version courante (validée, éditée ou
        générée), à défaut la notice générée ou convertie."""
        v = self.vue_dossier(dossier_id)
        d = v.dossier
        versions = self.store.versions(d.id)
        notice, origine = None, None
        if versions:
            courante = versions[-1]
            notice, origine = courante.texte, f"version {courante.numero} · {courante.statut}"
        elif d.notice_texte:
            notice, origine = d.notice_texte, "notice générée"
        elif d.notice_convertie:
            notice, origine = d.notice_convertie.texte, f"notice convertie depuis le PPN {d.ppn_source}"
        profil = (d.notice.profil if d.notice else None) or (d.notice_convertie.profil_cible if d.notice_convertie else None)
        return VueApercu(dossier_id=d.id, lot_id=v.lot_id, document_id=d.document.id,
                         type_document=d.document.type_document, titre=v.titre, routage=d.routage or issues.TERMINE,
                         situation=d.decision.situation if d.decision else None, motif_arret=d.motif_arret,
                         images=v.images, notice=notice, origine=origine, profil=profil, alertes=regrouper(d.alertes, self.regles.alertes),
                         telechargements=v.telechargements)

    def url_image(self, image: str) -> str:
        if image.startswith(("http://", "https://")):
            return image
        if image.startswith("s3://"):
            from urllib.parse import quote

            return "/minio/objet?uri=" + quote(image, safe="")
        uploads = (self.reglages.dossier_uploads).resolve()
        try:
            return "/fichiers/" + Path(image).resolve().relative_to(uploads).as_posix()
        except ValueError:
            return ""

    def chemin_fichier(self, relatif: str) -> Path:
        """Fichier téléversé servi par /fichiers (jamais hors de data/uploads)."""
        uploads = (self.reglages.dossier_uploads).resolve()
        chemin = (uploads / relatif).resolve()
        if uploads not in chemin.parents or not chemin.is_file():
            raise Introuvable(relatif)
        return chemin

    def telecharger(self, dossier_id: str, fichier: str) -> tuple[str, bytes, str]:
        """(nom, contenu, type MIME) d'un fichier du dossier : notice produite (dernière version
        validée, à défaut générée ou convertie) ou notice source Sudoc, en ISO 2709 ou UNIMARC/XML."""
        d = self._dossier(dossier_id)
        base = nom_de_fichier(d.document.id)
        texte = self._texte_a_exporter(d)
        if fichier == "notice.mrc" and texte:
            return f"{base}.mrc", vers_iso(notice_analyse.vers_record(texte)).encode("utf-8"), "application/marc"
        if fichier == "notice.xml" and texte:
            return f"{base}.xml", notice_analyse.vers_marcxml(texte).encode("utf-8"), "application/xml"
        if fichier == "source.mrc" and d.notice_source_iso:
            return f"{base}-source-{d.ppn_source}.mrc", d.notice_source_iso.encode("utf-8"), "application/marc"
        if fichier == "source.xml" and d.notice_source_iso:
            xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + notice_analyse.record_vers_xml(depuis_iso(d.notice_source_iso))
            return f"{base}-source-{d.ppn_source}.xml", xml.encode("utf-8"), "application/xml"
        raise Introuvable(f"{fichier} pour le dossier {dossier_id}")

    # ============================================================ actions
    def relancer(self, dossier_id: str, depuis: str | None = None) -> VueDossier:
        d = self._dossier(dossier_id)
        if depuis is not None and depuis not in ETAPES:
            raise ActionImpossible(f"étape inconnue : {depuis}")
        if d.images_absentes:
            raise ActionImpossible(_motif_absence(d.images_absentes) + " ; relance inutile. Si l'image a été remise "
                                   "en place, relancez « Vérifier dans le bucket » depuis le lot, sinon retirez le document du lot")
        d.noter(depuis or "dossier", "relance", "relance manuelle")
        self._relancer(d, depuis)
        return self.vue_dossier(dossier_id)

    def _resolution(self, dossier_id: str, action: Callable[[Dossier], Any], relancer: bool) -> VueDossier:
        d = self._dossier(dossier_id)
        try:
            action(d)
        except res.ResolutionImpossible as e:
            raise ActionImpossible(str(e)) from e
        if relancer:
            self._relancer(d)
        else:
            ligne = self.store.ligne_dossier(dossier_id)
            assert ligne is not None
            self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, ligne.etat)
        return self.vue_dossier(dossier_id)

    def choisir_provenance(self, dossier_id: str, valeur: str, auteur: str, commentaire: str = "") -> VueDossier:
        return self._resolution(dossier_id, lambda d: res.choisir_provenance(d, valeur, auteur, commentaire), True)

    def declarer_faux_positif(self, dossier_id: str, service: str, commentaire: str, auteur: str) -> VueDossier:
        return self._resolution(dossier_id, lambda d: res.declarer_faux_positif(d, service, commentaire, auteur), True)

    def choisir_ppn(self, dossier_id: str, index: int, ppn: str | None, auteur: str) -> VueDossier:
        return self._resolution(dossier_id, lambda d: res.choisir_ppn(d, index, ppn, auteur), True)

    def choisir_ppns(self, dossier_id: str, choix: dict[int, str | None], auteur: str) -> VueDossier:
        """Plusieurs exceptions IdRef résolues d'un coup (index → PPN, None = sans lien) :
        tout ou rien (un PPN invalide n'applique aucun choix), une seule relance."""
        if not choix:
            raise ActionImpossible("aucun choix de PPN")

        def appliquer(d: Dossier) -> None:
            for index, ppn in sorted(choix.items()):
                res.choisir_ppn(d, index, ppn, auteur)
        return self._resolution(dossier_id, appliquer, True)

    def choisir_dewey(self, dossier_id: str, index: int, code: str, auteur: str) -> VueDossier:
        return self._resolution(dossier_id, lambda d: res.choisir_dewey(d, index, code, auteur), True)

    def confirmer_notice_existante(self, dossier_id: str, commentaire: str, auteur: str) -> VueDossier:
        """Arrêt Alma ou Sudoc à reprendre : notice déjà présente, le dossier passe à « terminé »."""
        return self._resolution(dossier_id, lambda d: res.confirmer_notice_existante(d, commentaire, auteur), False)

    def traiter_hors_outil(self, dossier_id: str, commentaire: str, auteur: str) -> VueDossier:
        return self._resolution(dossier_id, lambda d: res.traiter_hors_outil(d, commentaire, auteur), False)

    # ============================================================ exports
    def export_csv(self, lot_id: str) -> str:
        if self.store.lot(lot_id) is None:
            raise Introuvable(f"lot {lot_id}")
        sortie = io.StringIO()
        w = csv.writer(sortie)
        w.writerow(["document", "dossier", "issue", "regle_de_decision", "etape_arret", "motif", "ppn_alma",
                    "ppn_source", "exceptions_ouvertes", "traite_hors_outil", "alertes", "version_spec"])
        for ligne, d in self.store.dossiers_du_lot(lot_id):
            w.writerow([d.document.id, d.id, d.routage or ("en cours" if ligne.etat != "termine" else issues.TERMINE),
                        d.decision.situation if d.decision else "", d.etape_arret or "", d.motif_arret or "",
                        d.alma.ppn if d.alma and d.alma.ppn else "", d.ppn_source or "",
                        sum(1 for e in d.exceptions if not e.resolue), "oui" if d.cloture else "",
                        " | ".join(d.alertes), d.version_spec or ""])
        return sortie.getvalue()

    def _texte_a_exporter(self, d: Dossier) -> str | None:
        """Dernière version validée, à défaut la version générée (SPEC §8)."""
        v = nv.a_exporter(self.store.versions(d.id))
        if v is not None:
            return v.texte
        return d.notice_texte or (d.notice_convertie.texte if d.notice_convertie else None)

    def export_notices(self, lot_id: str, format_: str = "mrc") -> bytes:
        """Toutes les notices produites du lot (validées, sinon générées ou converties) :
        `mrc` (ISO 2709, notices à la suite) ou `xml` (collection UNIMARC/XML)."""
        if self.store.lot(lot_id) is None:
            raise Introuvable(f"lot {lot_id}")
        notices = [notice_analyse.vers_record(t) for _, d in self.store.dossiers_du_lot(lot_id)
                   if (t := self._texte_a_exporter(d))]
        if format_ == "xml":
            corps = "".join(notice_analyse.record_vers_xml(n, namespace=False) for n in notices)
            return ('<?xml version="1.0" encoding="UTF-8"?>\n<collection xmlns="http://www.loc.gov/MARC21/slim">'
                    + corps + "</collection>\n").encode("utf-8")
        return "".join(vers_iso(n) for n in notices).encode("utf-8")

    # ============================================================ notice éditable (SPEC §9.2)
    def _profil(self, d: Dossier) -> str | None:
        if d.notice:
            return d.notice.profil
        if d.notice_convertie:
            return d.notice_convertie.profil_cible
        return d.decision.profil_cible if d.decision else None

    def vue_notice(self, dossier_id: str) -> VueNotice:
        d = self._dossier(dossier_id)
        versions = self.store.versions(dossier_id)
        c = nv.courante(versions)
        p = nv.proposition(versions)
        profil = self._profil(d)
        return VueNotice(dossier_id=dossier_id, profil=profil, version=c.numero if c else None,
                         statut=c.statut if c else None, source=c.source if c else None,
                         texte=c.texte if c else "",
                         marqueurs=notice_validation.valider(c.texte, self.regles, profil) if c else [],
                         proposition=resume_version(p) if p else None,
                         versions=[resume_version(v) for v in reversed(versions)])

    def valider_texte(self, dossier_id: str, texte: str) -> list[notice_validation.Marqueur]:
        d = self._dossier(dossier_id)
        return notice_validation.valider(texte, self.regles, self._profil(d))

    def _version_ajoutee(self, d: Dossier, v: nv.VersionNotice, quoi: str) -> VueNotice:
        self.store.ajouter_version(v)
        d.noter("notice", "resolution", {"action": quoi, "version": v.numero, "statut": v.statut}, v.auteur)
        ligne = self.store.ligne_dossier(d.id)
        assert ligne is not None
        self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, ligne.etat)
        return self.vue_notice(d.id)

    def enregistrer_notice(self, dossier_id: str, texte: str, auteur: str, base: int) -> VueNotice:
        if not auteur.strip():
            raise ActionImpossible("un auteur est requis")
        d = self._dossier(dossier_id)
        try:
            v = nv.editer(self.store.versions(dossier_id), dossier_id, texte, auteur.strip(), base)
        except nv.ConflitVersion as e:
            raise Conflit(str(e)) from e
        return self._version_ajoutee(d, v, "édition")

    def valider_notice(self, dossier_id: str, auteur: str) -> VueNotice:
        if not auteur.strip():
            raise ActionImpossible("un auteur est requis")
        d = self._dossier(dossier_id)
        versions = self.store.versions(dossier_id)
        c = nv.courante(versions)
        erreurs = [m for m in notice_validation.valider(c.texte, self.regles, self._profil(d))
                   if m.gravite == "erreur"] if c else []
        try:
            v = nv.valider(versions, dossier_id, auteur.strip(), erreurs)
        except nv.ValidationRefusee as e:
            raise ActionImpossible(f"validation refusée : {len(e.erreurs)} erreur(s) dans la notice", e.erreurs) from e
        except nv.ConflitVersion as e:
            raise ActionImpossible(str(e)) from e
        return self._version_ajoutee(d, v, "validation")

    def valider_notices_lot(self, lot_id: str, auteur: str) -> ValidationGroupee:
        """Validation groupée (décision du 04/12) : valide, au nom de `auteur`, les notices
        créées ou converties du lot qui n'ont aucun point à valider. Laisse (avec le motif) :
        point de reprise ouvert, alerte, valeur à vérifier, régénération en attente, erreur
        dans la notice. Le statut « à valider » d'une règle (modèle de notice) ne compte pas :
        il porte sur la règle, pas sur le document."""
        if not auteur.strip():
            raise ActionImpossible("choisir le catalogueur qui valide")
        if self.store.lot(lot_id) is None:
            raise Introuvable(f"lot {lot_id}")
        bilan = ValidationGroupee()

        def laisser(motif: str) -> None:
            bilan.laissees[motif] = bilan.laissees.get(motif, 0) + 1

        statuts = self.store.statuts_notices(lot_id)
        for ligne, d in self.store.dossiers_du_lot(lot_id):
            if categorie(ligne.etat, d) not in ("creee", "convertie") or statuts.get(d.id) == "validée":
                continue
            versions = self.store.versions(d.id)
            if any(not e.resolue for e in d.exceptions):
                laisser("point de reprise ouvert")
            elif d.alertes:
                laisser("alerte")
            elif d.notice and d.notice.verifications:
                laisser("valeur à vérifier")
            elif nv.proposition(versions) is not None:
                laisser("régénération en attente")
            elif nv.courante(versions) is None:
                laisser("pas de notice")
            else:
                try:
                    self.valider_notice(d.id, auteur)
                    bilan.validees += 1
                except ActionImpossible:
                    laisser("erreur dans la notice")
        return bilan

    def reporter_proposition(self, dossier_id: str, numero: int, auteur: str) -> VueNotice:
        d = self._dossier(dossier_id)
        try:
            v = nv.reporter(self.store.versions(dossier_id), dossier_id, numero, auteur.strip() or "catalogueur")
        except nv.ConflitVersion as e:
            raise ActionImpossible(str(e)) from e
        self.store.statut_version(dossier_id, numero, "reportée")
        return self._version_ajoutee(d, v, f"report de la régénération {numero}")

    def ignorer_proposition(self, dossier_id: str, numero: int, auteur: str) -> VueNotice:
        d = self._dossier(dossier_id)
        p = nv.proposition(self.store.versions(dossier_id))
        if p is None or p.numero != numero:
            raise ActionImpossible("aucune proposition de régénération en attente")
        self.store.statut_version(dossier_id, numero, "ignorée")
        d.noter("notice", "resolution", {"action": "régénération ignorée", "version": numero},
                auteur.strip() or "catalogueur")
        ligne = self.store.ligne_dossier(d.id)
        assert ligne is not None
        self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, ligne.etat)
        return self.vue_notice(dossier_id)

    # ============================================================ ingestion S3 et dossiers (SPEC §3.1)
    # Buckets du projet (décision du 04/12) : choisis dans l'administration parmi ceux du
    # serveur MinIO de `.env` (mêmes accès). Le bucket de `.env` est le bucket d'origine :
    # ses documents gardent leur identifiant ; ceux des autres sont préfixés « bucket/préfixe ».
    def buckets_projet(self) -> list[dict[str, str]]:
        enregistre = self.store.reglage_admin("buckets")
        if enregistre and enregistre[0].get("buckets"):
            return enregistre[0]["buckets"]
        return [{"bucket": self.depot.bucket, "prefixe": self.depot.prefixe}] if self.depot is not None else []

    def bucket_affiche(self) -> str | None:
        enregistre = self.store.reglage_admin("buckets")
        noms = [b["bucket"] for b in self.buckets_projet()]
        actif = enregistre[0].get("actif") if enregistre else None
        return actif if actif in noms else (noms[0] if noms else None)

    def buckets_accessibles(self) -> list[str]:
        """Buckets du serveur MinIO (liste vide si injoignable ou non configuré)."""
        if self.depot is None:
            return []
        try:
            return self.depot.buckets() if hasattr(self.depot, "buckets") else [self.depot.bucket]
        except ingestion.DepotIndisponible:
            return []

    def enregistrer_buckets(self, buckets: list[dict[str, str]], actif: str, auteur: str) -> list[dict[str, str]]:
        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        propres = [{"bucket": b["bucket"].strip(), "prefixe": (b.get("prefixe") or "").strip()}
                   for b in buckets if (b.get("bucket") or "").strip()]
        if not propres:
            raise ActionImpossible("choisir au moins un bucket")
        accessibles = self.buckets_accessibles()
        inconnus = [b["bucket"] for b in propres if accessibles and b["bucket"] not in accessibles]
        if inconnus:
            raise ActionImpossible(f"bucket(s) inaccessible(s) : {', '.join(inconnus)}")
        for b in propres:  # préfixe : dossier, terminé par « / »
            if b["prefixe"] and not b["prefixe"].endswith("/"):
                b["prefixe"] += "/"
        noms = [b["bucket"] for b in propres]
        self.store.ecrire_reglage_admin("buckets", {"buckets": propres, "actif": actif if actif in noms else noms[0]},
                                        auteur.strip())
        return propres

    def _depot(self, bucket: str | None = None) -> "ingestion.Depot":
        if self.depot is None:
            raise ActionImpossible("Stockage S3 non configuré : renseignez MINIO_ENDPOINT, MINIO_BUCKET, "
                                   "MINIO_ACCESS_KEY et MINIO_SECRET_KEY dans .env.")
        nom = bucket or self.bucket_affiche()
        conf = next((b for b in self.buckets_projet() if b["bucket"] == nom), None)
        if conf is None:
            raise ActionImpossible(f"bucket « {nom} » absent des buckets du projet (administration)")
        if (conf["bucket"], conf["prefixe"]) == (self.depot.bucket, self.depot.prefixe):
            return self.depot
        if not hasattr(self.depot, "autre"):
            raise ActionImpossible(f"bucket « {nom} » non lisible")
        return self.depot.autre(conf["bucket"], conf["prefixe"])

    def _documents_du_depot(self, bucket: str | None = None) -> list[ingestion.DocumentDetecte]:
        depot = self._depot(bucket)
        try:
            documents = ingestion.documents_du_depot(depot)
        except ingestion.DepotIndisponible as e:
            raise ActionImpossible(f"Stockage S3 injoignable : {e}") from e
        if depot is not self.depot:  # hors bucket d'origine : identifiant préfixé, sans collision
            documents = [d.model_copy(update={"id": f"{depot.bucket}/{depot.prefixe}{d.id}"}) for d in documents]
        return documents

    def balayer(self, declencheur: str = "manuel", bucket: str | None = None) -> VueBucket:
        """Liste les dossiers d'un bucket du projet avec leur dernier statut ; le balayage est
        journalisé (ING-T-003)."""
        if self.depot is None:
            return VueBucket(configure=False)
        buckets = [b["bucket"] for b in self.buckets_projet()]
        try:
            depot = self._depot(bucket)
            documents = self._documents_du_depot(depot.bucket)
        except ActionImpossible as e:
            self.store.noter_ingestion("balayage", declencheur, [], {"erreur": str(e), "bucket": bucket})
            return VueBucket(configure=True, bucket=bucket or self.bucket_affiche(), erreur=str(e), buckets=buckets)
        derniers = self.store.derniers_par_document()
        lignes = []
        for doc in documents:
            dernier = derniers.get(doc.id)
            # Dossier modifié depuis son dernier traitement : signalé, jamais retraité d'office
            modifie = False
            if dernier is not None:
                precedent = self.store.dossier(dernier.id)
                modifie = precedent is not None and precedent.document.images != doc.images
            lignes.append(DossierBucket(document=doc, nouveau=dernier is None, modifie=modifie,
                                        dossier_id=dernier.id if dernier else None,
                                        lot_id=dernier.lot_id if dernier else None,
                                        etat=dernier.etat if dernier else None,
                                        routage=dernier.routage if dernier else None))
        nouveaux = [l.document.id for l in lignes if l.nouveau]
        # Un balayage automatique sans nouveau dossier n'est plus enregistré (30/11) : l'heure
        # du dernier balayage reste visible dans l'administration (planificateur).
        if nouveaux or declencheur == "manuel":
            self.store.noter_ingestion("balayage", declencheur, [l.document.id for l in lignes],
                                       {"documents": len(lignes), "nouveaux": len(nouveaux), "bucket": depot.bucket})
        return VueBucket(configure=True, bucket=depot.bucket, prefixe=depot.prefixe, dossiers=lignes, buckets=buckets)

    def lancer_selection(self, identifiants: list[str], fournisseur: str | None = None,
                         declencheur: str = "manuel", reglages: dict[str, dict[str, Any]] | None = None,
                         bucket: str | None = None) -> Lot:
        """Traite une sélection de dossiers du bucket (ING-F-005) ; le type vient du dossier TH / MM."""
        if not identifiants:
            raise ActionImpossible("aucun dossier sélectionné")
        par_id = {d.id: d for d in self._documents_du_depot(bucket)}
        inconnus = [i for i in identifiants if i not in par_id]
        if inconnus:
            raise ActionImpossible(f"dossier(s) absent(s) du bucket : {', '.join(inconnus)}")
        return self._lot_de_documents([par_id[i] for i in identifiants], fournisseur, "minio", declencheur, reglages)

    def traiter_nouveaux(self, declencheur: str) -> Lot | None:
        """Nouveaux dossiers (absents de l'historique) → un lot. Prévu pour le balayage
        périodique, la planification et les évènements S3 (ING-F-003, ING-F-004), qui ne
        sont pas activés tant que l'arbitrage n'est pas rendu (INGESTION_AUTO=false)."""
        # Tous les buckets du projet (décision du 04/12)
        nouveaux = []
        for b in self.buckets_projet():
            vue = self.balayer(declencheur, b["bucket"])
            if vue.erreur:
                raise ActionImpossible(vue.erreur)
            # Un dossier de type inconnu n'est pas traité automatiquement (il reste signalé)
            nouveaux += [l.document for l in vue.dossiers if l.nouveau and l.document.type_document]
        if not nouveaux:
            return None
        admin = self.reglages_admin()
        return self._lot_de_documents(nouveaux, admin.fournisseur, "minio", declencheur, admin.reglages_services)

    def televerser_dossiers(self, fichiers: list[tuple[str, bytes]], type_par_defaut: str,
                            fournisseur: str | None = None, reglages: dict[str, dict[str, Any]] | None = None) -> Lot:
        """Téléversement d'une arborescence de dossiers : chaque dossier est un document,
        le type vient d'un dossier parent TH / MM, à défaut du formulaire."""
        if not fichiers:
            raise ActionImpossible("aucun fichier téléversé")
        racine = self.reglages.dossier_uploads / secrets.token_hex(6)
        chemins = []
        for nom, contenu in fichiers:
            parties = [re.sub(r"[^\w.() -]", "_", p)[:120] for p in (nom or "").replace("\\", "/").split("/")
                       if p not in ("", ".", "..")]
            if len(parties) < 2:
                raise ActionImpossible("Téléversement de dossiers : chaque fichier doit être dans un dossier.")
            relatif = "/".join(parties)
            (racine / relatif).parent.mkdir(parents=True, exist_ok=True)
            (racine / relatif).write_bytes(contenu)
            chemins.append(relatif)
        documents = ingestion.constituer_documents(chemins, type_par_defaut, vers_image=lambda c: str(racine / c))
        if not documents:
            raise ActionImpossible("Aucun dossier contenant des images.")
        return self._lot_de_documents(documents, fournisseur, "dossiers", "manuel", reglages)

    def _lot_de_documents(self, documents: list[ingestion.DocumentDetecte], fournisseur: str | None, source: str,
                          declencheur: str, reglages: dict[str, dict[str, Any]] | None = None) -> Lot:
        sans_type = [d.id for d in documents if d.type_document is None]
        if sans_type:
            raise ActionImpossible(f"type de document inconnu pour : {', '.join(sans_type)} "
                                   "(dossier parent TH ou MM attendu)")
        types = [d.type_document for d in documents]
        return self.creer_lot(EntreeLot(type_document=types[0], types=types, fournisseur=fournisseur,
                                        documents=[d.images for d in documents],
                                        identifiants=[d.id for d in documents], source=source,
                                        declencheur=declencheur, reglages_services=reglages or {}))

    def objet_s3(self, u: str) -> tuple[bytes, str]:
        """Image du bucket relayée à l'interface (contenu, type MIME)."""
        import mimetypes

        if self.depot is None:
            raise Introuvable("stockage S3 non configuré")
        try:
            contenu = ingestion.LecteurBuckets(self.depot).lire_uri(u)
        except ingestion.DepotIndisponible as e:
            raise Introuvable(str(e)) from e
        return contenu, mimetypes.guess_type(u)[0] or "application/octet-stream"
