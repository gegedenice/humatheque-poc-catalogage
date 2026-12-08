"""Administration (SPEC §3.1, étape 8) : réglages des lots automatiques et des
déclencheurs (enregistrés en base, valeurs initiales lues dans .env et
config/), santé des services, lots automatiques récents."""

from __future__ import annotations

import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, Field

from humatheque.application import cron

if TYPE_CHECKING:
    from humatheque.application import Application

CLE_REGLAGES = "lots_automatiques"


class Balayage(BaseModel):
    actif: bool = False
    intervalle_minutes: int = Field(60, ge=5, le=24 * 60)


class Planification(BaseModel):
    actif: bool = False
    cron: str = ""


class Evenements(BaseModel):
    actif: bool = False
    jeton: str = ""
    delai_secondes: int = Field(60, ge=0, le=3600)


class Declencheurs(BaseModel):
    balayage: Balayage = Field(default_factory=Balayage)
    planification: Planification = Field(default_factory=Planification)
    evenements: Evenements = Field(default_factory=Evenements)


class ReglagesAdmin(BaseModel):
    """Réglages appliqués aux lots créés automatiquement (et valeurs proposées par défaut
    dans le formulaire)."""

    fournisseur: str
    modeles: dict[str, str] = Field(default_factory=dict,
                                    description="fournisseur → modèle choisi (absent : modèle de .env)")
    reglages_services: dict[str, dict[str, Any]] = Field(default_factory=dict)
    declencheurs: Declencheurs = Field(default_factory=Declencheurs)
    maj_le: datetime | None = None
    auteur: str | None = None


class FournisseurVue(BaseModel):
    """Un fournisseur VLM : configuration de .env (sans la clé) et modèle retenu."""

    nom: str
    url: str
    modele_env: str
    modele: str = Field(description="modèle utilisé : choix de l'administration, sinon .env")
    cle: bool = Field(description="clé configurée (jamais affichée)")
    libelle: str = ""
    veille: bool = Field(False, description="endpoint en scale-to-zero : état et réveil affichés")
    sans_cle: bool = Field(False, description="fournisseur sans clé (point d'accès local)")


class Sante(BaseModel):
    composant: str
    url: str | None = None
    ok: bool | None = Field(None, description="None : non configuré ou non utilisé")
    duree: float | None = None
    detail: str = ""


# Services d'un projet (décisions du 04/12 et du 08/12) : pour chaque type (étape), le
# service déclaré choisi, activé ou non, adresse propre (vide : celle du service). Les clés
# restent dans .env. Un service désactivé fait ignorer ses étapes.
from humatheque.services.catalogue import TYPES as TYPES_SERVICES  # noqa: E402


class Administration:
    """Cas d'usage d'administration (mélangés à `Application`)."""

    # -------------------------------------------------------------- réglages
    def reglages_admin(self: "Application") -> ReglagesAdmin:
        enregistre = self.store.reglage_admin(CLE_REGLAGES)
        if enregistre:
            from humatheque.application import FOURNISSEURS

            from humatheque.extraction.fournisseurs import nom_fournisseur

            valeur, maj_le, auteur = enregistre
            # anciens noms (« vlm » → « vlm-local ») ; fournisseur retiré (« openai ») : défaut
            valeur = {**valeur, "fournisseur": nom_fournisseur(valeur.get("fournisseur")),
                      "modeles": {nom_fournisseur(k): v for k, v in (valeur.get("modeles") or {}).items()}}
            if valeur["fournisseur"] not in FOURNISSEURS:
                valeur["fournisseur"] = nom_fournisseur(self.reglages.vlm_fournisseur)
            return ReglagesAdmin(**valeur, maj_le=maj_le, auteur=auteur)
        from humatheque.extraction.fournisseurs import nom_fournisseur

        r = self.reglages
        return ReglagesAdmin(
            fournisseur=nom_fournisseur(r.vlm_fournisseur),
            declencheurs=Declencheurs(
                balayage=Balayage(actif=r.ingestion_auto, intervalle_minutes=r.balayage_intervalle),
                planification=Planification(actif=bool(r.planification_cron.strip()), cron=r.planification_cron.strip()),
                evenements=Evenements(delai_secondes=r.evenements_delai),
            ))

    def modifier_reglages_admin(self: "Application", nouveaux: ReglagesAdmin, auteur: str) -> ReglagesAdmin:
        from humatheque.application import FOURNISSEURS, ActionImpossible

        from humatheque.extraction.fournisseurs import nom_fournisseur

        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        nouveaux.fournisseur = nom_fournisseur(nouveaux.fournisseur)
        if nouveaux.fournisseur not in FOURNISSEURS:
            raise ActionImpossible(f"fournisseur inconnu : {nouveaux.fournisseur}")
        services = self.valider_reglages(nouveaux.reglages_services)
        d = nouveaux.declencheurs
        if d.planification.actif or d.planification.cron:
            try:
                cron.analyser(d.planification.cron)
            except ValueError as e:
                raise ActionImpossible(f"expression cron « {d.planification.cron} » : {e}") from e
        if (d.balayage.actif or d.evenements.actif) and self.depot is None:
            raise ActionImpossible("Balayage et évènements demandent un stockage S3 configuré (MINIO_*).")
        if d.evenements.actif and not d.evenements.jeton:
            d.evenements.jeton = secrets.token_urlsafe(24)
        valeur = nouveaux.model_copy(update={"reglages_services": services}).model_dump(
            mode="json", exclude={"maj_le", "auteur"})
        self.store.ecrire_reglage_admin(CLE_REGLAGES, valeur, auteur.strip())
        return self.reglages_admin()

    # -------------------------------------------------------------- modèles VLM
    def fournisseurs_vlm(self: "Application") -> list[FournisseurVue]:
        from humatheque.config import charger_yaml
        from humatheque.extraction.fournisseurs import table_fournisseurs

        choix = self.reglages_admin().modeles
        cfg = charger_yaml("fournisseurs").get("fournisseurs") or {}
        return [FournisseurVue(nom=n, url=u, modele_env=m, modele=choix.get(n) or m, cle=bool(c),
                               libelle=(cfg.get(n) or {}).get("libelle") or n,
                               veille=bool((cfg.get(n) or {}).get("veille")), sans_cle=n == "vlm-local")
                for n, (u, m, c) in table_fournisseurs(self.reglages).items()]

    def inference_services(self: "Application") -> list[dict[str, Any]]:
        """Inférence des services IdRef et Dewey (décision du 30/11) : ce qui est demandé
        (config/services.yaml, puis réglages de l'administration) et ce que le service dit
        avoir utilisé lors du dernier appel (champs `similarity` d'idref-linker,
        `method` / `model` du service Dewey), avec le dossier et la date."""
        from humatheque.config import charger_yaml
        from humatheque.services.dewey import seuil_hybride

        cfg, admin = charger_yaml("services"), self.reglages_admin().reglages_services

        def demande(service: str, cle: str) -> Any:
            conf = cfg.get(self.config_dewey() if service == "dewey" else service) or {}
            permis = (conf.get("choix") or {}).get(cle)
            choisi = admin.get(service, {}).get(cle)
            return choisi if choisi is not None and (not permis or choisi in permis) else conf.get("parametres", {}).get(cle)

        vu: dict[str, tuple[dict, Any, str]] = {}
        for lot in self.store.lots(10, archives=None):
            for ligne, d in reversed(self.store.dossiers_du_lot(lot.id)):
                for etape in ("idref_personnes", "dewey"):
                    e = d.etapes.get(etape)
                    rep = e.appels[-1].reponse if e and e.appels else None
                    if etape not in vu and isinstance(rep, dict):
                        vu[etape] = (rep, e.fin, d.document.id)
            if len(vu) == 2:
                break
        idref, dewey = vu.get("idref_personnes"), vu.get("dewey")
        sim = (idref[0].get("similarity") or {}) if idref else {}
        return [
            {"service": "IdRef (idref-linker, personnes)",
             "demande": {"modèle d'embeddings": demande("idref_personne", "embedding_model") or "aucun (lexical)"},
             "utilise": ({"similarité": sim.get("type") or "-", "modèle": sim.get("model") or "aucun"} if idref else None),
             "le": idref[1] if idref else None, "document": idref[2] if idref else None},
            {"service": f"Dewey ({self.services_projet()['dewey']['service']})",
             "demande": {"méthode": demande("dewey", "method"), "top_k": demande("dewey", "top_k"),
                         "seuil": demande("dewey", "threshold")},
             "utilise": ({"méthode": dewey[0].get("method") or "-", "modèle": dewey[0].get("model") or "-",
                          **({"HYBRID_MIN_SCORE": s} if (s := seuil_hybride(dewey[0].get("model"))) is not None else {})}
                         if dewey else None),
             "le": dewey[1] if dewey else None, "document": dewey[2] if dewey else None},
        ]

    def etat_endpoint_hf(self: "Application", reveiller: bool = False):
        """État de l'endpoint HF dédié (API de gestion) ; `reveiller` : le relance s'il dort."""
        from humatheque.extraction import endpoint_hf

        return (endpoint_hf.reveiller if reveiller else endpoint_hf.etat)(self.reglages)

    def modeles_accessibles(self: "Application", fournisseur: str) -> list[str]:
        """Modèles proposés : liste de config/fournisseurs.yaml, sinon l'API du fournisseur
        (liste vide si injoignable)."""
        from humatheque.extraction.fournisseurs import lister_modeles

        try:
            return lister_modeles(fournisseur, self.reglages)
        except Exception:  # noqa: BLE001 (affichage : le modèle de .env reste proposé)
            return []

    def fournisseur_effectif(self: "Application", fournisseur: str | None) -> tuple[str, str]:
        """(fournisseur, modèle) utilisés pour un lot : modèle choisi en administration, sinon .env."""
        from humatheque.extraction.fournisseurs import table_fournisseurs

        from humatheque.extraction.fournisseurs import nom_fournisseur

        nom = nom_fournisseur(fournisseur or self.reglages_admin().fournisseur or self.reglages.vlm_fournisseur)
        table = table_fournisseurs(self.reglages)
        modele = self.reglages_admin().modeles.get(nom) or (table[nom][1] if nom in table else "")
        return nom, modele

    def renouveler_jeton(self: "Application", auteur: str) -> ReglagesAdmin:
        r = self.reglages_admin()
        r.declencheurs.evenements.jeton = secrets.token_urlsafe(24)
        return self.modifier_reglages_admin(r, auteur)

    # -------------------------------------------------------------- services du projet
    def services_projet(self: "Application") -> dict[str, dict[str, Any]]:
        """Par type : service choisi (défaut : le service livré), activation, adresses."""
        from humatheque.services import catalogue

        enregistre = self.store.reglage_admin("services")
        choix = enregistre[0] if enregistre else {}
        declares = {x.nom: x for x in catalogue.catalogue(self.reglages)}
        sortie = {}
        for code, libelle in TYPES_SERVICES.items():
            c = choix.get(code) or {}
            nom = c.get("service") if c.get("service") in declares else catalogue.service_par_defaut(self.reglages, code)
            defaut = declares[nom].url
            sortie[code] = {"type": libelle, "service": nom, "nom": nom, "actif": c.get("actif", True),
                            "url": c.get("url") or "", "url_defaut": defaut, "url_effective": c.get("url") or defaut,
                            "possibles": [x.nom for x in declares.values()
                                          if catalogue.type_du_profil(x.profil) == code]}
        return sortie

    def config_services_projet(self: "Application") -> dict[str, dict[str, Any]]:
        """Ce que la fabrique des services lit : service choisi, adresse propre, activation."""
        return {c: {"actif": v["actif"], "url": v["url"], "service": v["service"]}
                for c, v in self.services_projet().items()}

    def enregistrer_services_projet(self: "Application", valeurs: dict[str, dict[str, Any]], auteur: str):
        from humatheque.application import ActionImpossible

        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        actuels = self.services_projet()
        propres = {}
        for code in TYPES_SERVICES:
            v = valeurs.get(code) or {}
            service = (v.get("service") or actuels[code]["service"]).strip()
            if service not in actuels[code]["possibles"]:
                raise ActionImpossible(f"{TYPES_SERVICES[code]} : service « {service} » inconnu ou d'un autre type")
            url = (v.get("url") or "").strip().rstrip("/")
            if url and not url.startswith(("http://", "https://")):
                raise ActionImpossible(f"{service} : adresse http(s):// attendue")
            # adresse propre au projet : seulement pour le service auquel elle a été saisie
            if service != actuels[code]["service"] and url == actuels[code]["url"]:
                url = ""
            propres[code] = {"actif": bool(v.get("actif")), "url": url, "service": service}
        self.store.ecrire_reglage_admin("services", propres, auteur.strip())
        return self.services_projet()

    # -------------------------------------------------------------- services déclarés (08/12)
    def services_declares(self: "Application") -> list[dict[str, Any]]:
        """Services livrés et ajoutés (communs aux projets), avec les projets qui les utilisent."""
        from humatheque.services import catalogue

        utilises = {v["service"] for v in self.services_projet().values()}
        profils = catalogue.profils()
        return [{**x.model_dump(), "type": catalogue.type_du_profil(x.profil),
                 "libelle_profil": (profils.get(x.profil) or {}).get("libelle", x.profil),
                 "cle_configuree": catalogue.cle_presente(self.reglages, x),
                 "utilise": x.nom in utilises}
                for x in catalogue.catalogue(self.reglages)]

    def profils_services(self: "Application") -> dict[str, str]:
        from humatheque.services import catalogue

        return {n: p.get("libelle", n) for n, p in catalogue.profils().items()}

    def profils_par_type(self: "Application") -> dict[str, dict[str, str]]:
        """Profils d'appel regroupés par étape (modification : même étape seulement)."""
        from humatheque.services import catalogue

        sortie: dict[str, dict[str, str]] = {}
        for n, p in catalogue.profils().items():
            sortie.setdefault(p.get("type", ""), {})[n] = p.get("libelle", n)
        return sortie

    def ajouter_service(self: "Application", nom: str, profil: str, url: str, cle_env: str,
                        seuil: float | None, auteur: str):
        """Nouvelle instance d'une API dont le profil d'appel est connu (décision du 08/12)."""
        from humatheque.application import ActionImpossible
        from humatheque.services import catalogue

        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        try:
            return catalogue.ajouter(self.reglages, nom, profil, url, cle_env, seuil, auteur.strip())
        except ValueError as e:
            raise ActionImpossible(str(e)) from e

    def modifier_service(self: "Application", nom: str, profil: str, url: str, cle_env: str,
                         seuil: float | None, auteur: str):
        """Modifie un service livré ou ajouté (ex. variable de clé oubliée) ; le nom reste."""
        from humatheque.application import ActionImpossible
        from humatheque.services import catalogue

        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        try:
            return catalogue.modifier(self.reglages, nom, profil, url, cle_env, seuil, auteur.strip())
        except ValueError as e:
            raise ActionImpossible(str(e)) from e

    def retablir_service(self: "Application", nom: str) -> None:
        """Service livré : efface ses modifications, .env s'applique de nouveau."""
        from humatheque.application import ActionImpossible
        from humatheque.services import catalogue

        try:
            catalogue.retablir(self.reglages, nom)
        except ValueError as e:
            raise ActionImpossible(str(e)) from e

    def retirer_service(self: "Application", nom: str) -> None:
        """Retire un service ajouté qu'aucun projet n'utilise."""
        from humatheque.application import ActionImpossible
        from humatheque.services import catalogue

        projets = [p for p in self._projets_utilisant(nom)]
        if projets:
            raise ActionImpossible(f"{nom} est utilisé par : {', '.join(projets)} ; choisir d'abord un autre service")
        try:
            catalogue.retirer(self.reglages, nom)
        except ValueError as e:
            raise ActionImpossible(str(e)) from e

    def _projets_utilisant(self: "Application", nom: str) -> list[str]:
        """Projets (tous, la liste des services est commune) dont un type utilise ce service."""
        import json
        import sqlite3

        sortie = []
        racine = self.reglages.racine / "data" / "projets"
        bases = sorted(racine.glob("*/humatheque.db")) if racine.is_dir() else []
        if not bases:  # instance sans projets (tests) : la base de cette application
            return [self.reglages.projet or "ce projet"] if nom in {v["service"] for v in self.services_projet().values()} else []
        for base in bases:
            try:
                with sqlite3.connect(base) as c:
                    r = c.execute("SELECT valeur FROM reglages_admin WHERE cle = 'services'").fetchone()
            except sqlite3.Error:
                continue
            choix = json.loads(r[0]) if r else {}
            if any((v or {}).get("service") == nom for v in choix.values()):
                sortie.append(base.parent.name)
        return sortie

    def tester_service(self: "Application", url: str) -> Sante:
        """Avant l'ajout : /health et /openapi.json de l'adresse saisie."""
        def appel():
            base = url.strip().rstrip("/")
            h = httpx.get(f"{base}/health", timeout=10)
            o = httpx.get(f"{base}/openapi.json", timeout=10)
            titre = o.json().get("info", {}).get("title", "") if o.status_code == 200 else ""
            routes = ", ".join(sorted(o.json().get("paths", {}))) if o.status_code == 200 else ""
            return h.status_code == 200, f"health HTTP {h.status_code} · {titre or 'OpenAPI illisible'} · routes : {routes or '-'}"
        return self._mesurer("test", url, appel)

    # -------------------------------------------------------------- santé
    def sante(self: "Application") -> list[Sante]:
        """Contrôles indépendants, en parallèle, avec un délai court ; services du projet."""
        controles = []
        for s in self.services_projet().values():
            if s["actif"]:
                controles.append(self._sante_service(s["nom"], s["url_effective"]))  # service choisi
            else:
                controles.append(lambda s=s: Sante(composant=s["nom"], detail="désactivé pour ce projet"))
        controles += [self._sante_vlm, self._sante_s3, self._sante_spec]
        with ThreadPoolExecutor(max_workers=len(controles)) as ex:
            return list(ex.map(lambda f: f(), controles))

    @staticmethod
    def _mesurer(composant: str, url: str | None, fonction) -> Sante:
        debut = time.monotonic()
        try:
            ok, detail = fonction()
        except Exception as e:  # tout échec de contrôle est rapporté, jamais levé
            ok, detail = False, str(e)[:300]
        return Sante(composant=composant, url=url, ok=ok, duree=round(time.monotonic() - debut, 2), detail=detail)

    def _sante_service(self, nom: str, url: str):
        def controle() -> Sante:
            if not url:
                return Sante(composant=nom, detail="URL non configurée")

            def appel():
                r = httpx.get(f"{url.rstrip('/')}/health", timeout=10)
                return r.status_code == 200, f"HTTP {r.status_code}"
            return self._mesurer(nom, url, appel)
        return controle

    def _sante_vlm(self: "Application") -> Sante:
        from humatheque.extraction.fournisseurs import fournisseur

        f = self.reglages_admin().fournisseur
        nom = f"VLM ({f})"
        try:
            prov = fournisseur(f, self.reglages)
        except ValueError as e:
            return Sante(composant=nom, ok=False, detail=str(e))
        base = prov.url.rsplit("/chat/completions", 1)[0]
        if f == "custom-hf-endpoint":  # état par l'API de gestion : ne réveille pas l'endpoint
            from humatheque.extraction import endpoint_hf

            def appel():
                e = endpoint_hf.etat(self.reglages)
                return e.pret, f"endpoint {e.etat} · {e.libelle} · modèle {prov.modele}"
            return self._mesurer(nom, prov.url, appel)

        def appel():
            r = httpx.get(f"{base}/models", headers=prov._entetes, timeout=10)
            return r.status_code == 200, f"HTTP {r.status_code} · modèle {prov.modele}"
        return self._mesurer(nom, prov.url, appel)

    def _sante_s3(self: "Application") -> Sante:
        if self.depot is None:
            return Sante(composant="stockage S3", detail="non configuré (MINIO_*)")

        def appel():
            existe = self.depot.verifier()
            return existe, (f"bucket {self.depot.bucket} accessible" if existe
                            else f"bucket {self.depot.bucket} introuvable")
        return self._mesurer("stockage S3", self.reglages.minio_endpoint or None, appel)

    def _sante_spec(self: "Application") -> Sante:
        e = self.etat_spec()
        return Sante(composant="règles", url=e.emplacement, ok=e.nb_erreurs == 0,
                     detail=f"{e.version} · {e.nb_erreurs} erreur(s), {e.nb_avertissements} avertissement(s)")

    # -------------------------------------------------------------- lots automatiques
    def lots_automatiques_depuis(self: "Application", depuis: datetime | None):
        """Lots créés par un déclencheur automatique après `depuis` (bandeau d'accueil)."""
        return [l for l in self.store.lots(200) if l.declencheur != "manuel"
                and (depuis is None or l.cree_le > depuis)]

    def lot_automatique_en_cours(self: "Application") -> bool:
        return any(l.declencheur != "manuel" and l.termine_le is None for l in self.store.lots(50))
