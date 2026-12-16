"""Services déclarés (décision du 08/12) : services livrés (config/services.yaml,
`catalogue`, adresses et clés dans .env) et services ajoutés dans l'administration
(`data/services.json`, commun à tous les projets, hors git).

Un service a un **profil d'appel** (`profils` de config/services.yaml) qui donne son
type, c'est-à-dire l'étape qu'il sert et donc le client Python (type_document, alma,
sudoc, idref, dewey), et la configuration de ses appels (route, texte envoyé, paramètres, valeurs
permises). Chaque projet choisit, pour chaque type, le service qu'il utilise. Aucune
clé n'est saisie ni enregistrée ici : un service ajouté désigne seulement le nom de la
variable de `.env` qui la porte.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from humatheque.config import Reglages, charger_yaml

TYPES = {"type_document": "Type de document", "alma": "Vérification Alma", "sudoc": "Vérification Sudoc", "idref": "Alignements IdRef",
         "dewey": "Classification Dewey"}
# Nom de variable de clé permis : une clé d'API, jamais un autre secret de .env (stockage…)
VARIABLE_CLE = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")
NOM_SERVICE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")


class ServiceDeclare(BaseModel):
    nom: str = Field(description="identifiant unique (minuscules, chiffres, tirets)")
    profil: str
    url: str = ""
    cle_env: str = Field("", description="nom de la variable de .env qui porte la clé (jamais la clé)")
    seuil: float | None = Field(None, description="Dewey : score minimal de la 1re classe (vide : non fixé)")
    livre: bool = Field(False, description="service livré (config/services.yaml), non supprimable")
    ajoute_par: str | None = None
    ajoute_le: datetime | None = None
    modifie_par: str | None = None
    modifie_le: datetime | None = None
    surcharge: bool = Field(False, description="service livré modifié dans l'administration (sinon : .env)")


class ServiceResolu(BaseModel):
    """Ce qu'il faut pour construire le client d'un service."""

    nom: str
    profil: str
    type: str
    config: str = Field(description="clé de config/services.yaml (route, paramètres, choix)")
    url: str = ""
    cle: str = ""
    delai: float
    seuil: float | None = None


def profils() -> dict[str, dict[str, Any]]:
    return charger_yaml("services").get("profils") or {}


def config_du_profil(profil: str) -> str:
    """Clé de configuration d'un profil (par défaut, son type)."""
    p = profils().get(profil) or {}
    return p.get("config") or p.get("type") or profil


def _fichier(r: Reglages) -> Path:
    return r.racine / "data" / "services.json"


def _enregistres(r: Reglages) -> list[ServiceDeclare]:
    """data/services.json : services ajoutés et modifications des services livrés."""
    f = _fichier(r)
    if not f.is_file():
        return []
    return [ServiceDeclare.model_validate(s) for s in json.loads(f.read_text(encoding="utf-8"))]


def services_ajoutes(r: Reglages) -> list[ServiceDeclare]:
    return [s for s in _enregistres(r) if not s.livre]


def surcharges(r: Reglages) -> dict[str, ServiceDeclare]:
    """Modifications des services livrés (seuls les champs qui diffèrent de .env)."""
    return {s.nom: s for s in _enregistres(r) if s.livre}


def _ecrire(r: Reglages, services: list[ServiceDeclare]) -> None:
    f = _fichier(r)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps([s.model_dump(mode="json") for s in services], ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(f)


def _livres_env(r: Reglages) -> list[ServiceDeclare]:
    """Services livrés tels que .env les règle."""
    sortie = []
    for s in charger_yaml("services").get("catalogue") or []:
        seuil = getattr(r, s["seuil"]) if s.get("seuil") else None
        sortie.append(ServiceDeclare(nom=s["nom"], profil=s["profil"], url=getattr(r, s["url"]) or "",
                                     cle_env=s.get("cle", "").upper(), seuil=seuil, livre=True))  # variable .env
    return sortie


def services_livres(r: Reglages) -> list[ServiceDeclare]:
    """Services livrés : .env, puis les modifications faites dans l'administration."""
    modifs = surcharges(r)
    sortie = []
    for s in _livres_env(r):
        o = modifs.get(s.nom)
        if o:
            s = s.model_copy(update={"profil": o.profil or s.profil, "url": o.url or s.url,
                                     "cle_env": o.cle_env or s.cle_env,
                                     "seuil": o.seuil if o.seuil is not None else s.seuil,
                                     "modifie_par": o.modifie_par, "modifie_le": o.modifie_le, "surcharge": True})
        sortie.append(s)
    return sortie


def catalogue(r: Reglages) -> list[ServiceDeclare]:
    return services_livres(r) + services_ajoutes(r)


def type_du_profil(profil: str) -> str:
    return (profils().get(profil) or {}).get("type", "")


def service_par_defaut(r: Reglages, type_: str) -> str:
    """Le service livré d'un type (choix d'un projet qui n'a rien choisi)."""
    return next(s.nom for s in services_livres(r) if type_du_profil(s.profil) == type_)


def valeur_env(nom: str, r: Reglages | None = None) -> str:
    """Valeur d'une variable de clé, lue comme l'application lit .env : un réglage connu
    (ex. CLASSIFICATION_API_KEY → Reglages.classification_api_key), sinon l'environnement,
    sinon le fichier .env (répertoire courant, puis racine de l'instance)."""
    if not nom:
        return ""
    if r is not None and nom.lower() in type(r).model_fields:
        v = getattr(r, nom.lower())
        v = v.get_secret_value() if hasattr(v, "get_secret_value") else v
        if v:
            return str(v)
    if os.environ.get(nom):
        return os.environ[nom]
    from dotenv import dotenv_values

    for env in (Path(".env"), *((r.racine / ".env",) if r is not None else ())):
        if env.is_file() and dotenv_values(env).get(nom):
            return dotenv_values(env)[nom] or ""
    return ""


def cle_presente(r: Reglages, s: ServiceDeclare) -> bool | None:
    """La variable de clé du service a-t-elle une valeur ? (None : service sans clé)"""
    return bool(valeur_env(s.cle_env, r)) if s.cle_env else None


def resoudre(r: Reglages, nom: str, url_projet: str = "") -> ServiceResolu:
    """Service déclaré → adresse (celle du projet si elle est saisie), clé, délai, seuil."""
    s = next((x for x in catalogue(r) if x.nom == nom), None)
    if s is None:
        raise KeyError(f"service inconnu : {nom}")
    livre = next((x for x in charger_yaml("services").get("catalogue") or [] if x["nom"] == nom), None)
    if livre:  # délai livré : attribut de Reglages (.env)
        delai = getattr(r, livre["delai"]) if livre.get("delai") else r.http_timeout
    else:
        delai = r.http_timeout
    cle = valeur_env(s.cle_env, r)
    return ServiceResolu(nom=s.nom, profil=s.profil, type=type_du_profil(s.profil), config=config_du_profil(s.profil),
                         url=(url_projet or s.url).rstrip("/"), cle=cle, delai=delai, seuil=s.seuil)


def _valider(profil: str, url: str, cle_env: str, seuil: float | None) -> None:
    if profil not in profils():
        raise ValueError(f"profil d'appel inconnu : {profil}")
    if not url.startswith(("http://", "https://")):
        raise ValueError("adresse http(s):// attendue")
    if cle_env and not VARIABLE_CLE.match(cle_env):
        raise ValueError("variable de clé : nom en majuscules finissant par _API_KEY (ex. DEWEY_ENCODER_API_KEY)")
    if seuil is not None and not 0 <= seuil <= 1:
        raise ValueError("seuil : entre 0 et 1")


def ajouter(r: Reglages, nom: str, profil: str, url: str, cle_env: str, seuil: float | None,
            auteur: str) -> ServiceDeclare:
    """Nouveau service (nouvelle instance d'une API dont le profil est connu)."""
    nom, url, cle_env = nom.strip().lower(), url.strip().rstrip("/"), cle_env.strip()
    if not NOM_SERVICE.match(nom):
        raise ValueError("nom du service : minuscules, chiffres et tirets (ex. dewey-encoder)")
    if any(s.nom == nom for s in catalogue(r)):
        raise ValueError(f"le service {nom} existe déjà")
    _valider(profil, url, cle_env, seuil)
    s = ServiceDeclare(nom=nom, profil=profil, url=url, cle_env=cle_env, seuil=seuil, ajoute_par=auteur,
                       ajoute_le=datetime.now(UTC))
    _ecrire(r, [*_enregistres(r), s])
    return s


def modifier(r: Reglages, nom: str, profil: str, url: str, cle_env: str, seuil: float | None,
             auteur: str) -> ServiceDeclare:
    """Modifie un service (adresse, variable de clé, seuil, profil de la même étape).
    Le nom ne change pas : c'est lui que les projets ont choisi. Pour un service livré,
    seuls les champs qui diffèrent de .env sont enregistrés (`retablir` les efface)."""
    actuel = next((s for s in catalogue(r) if s.nom == nom), None)
    if actuel is None:
        raise ValueError(f"service inconnu : {nom}")
    url, cle_env = url.strip().rstrip("/"), cle_env.strip()
    _valider(profil, url, cle_env, seuil)
    if type_du_profil(profil) != type_du_profil(actuel.profil):
        raise ValueError(f"profil d'appel : même étape attendue ({TYPES.get(type_du_profil(actuel.profil))})")
    trace = {"modifie_par": auteur, "modifie_le": datetime.now(UTC)}
    enregistres = _enregistres(r)
    if actuel.livre:
        env = next(s for s in _livres_env(r) if s.nom == nom)
        nouveau = ServiceDeclare(nom=nom, livre=True, profil=profil if profil != env.profil else "",
                                 url=url if url != env.url.rstrip("/") else "",
                                 cle_env=cle_env if cle_env != env.cle_env else "",
                                 seuil=seuil if seuil != env.seuil else None, **trace)
        _ecrire(r, [s for s in enregistres if not (s.livre and s.nom == nom)] + [nouveau])
        return next(s for s in services_livres(r) if s.nom == nom)
    nouveau = actuel.model_copy(update={"profil": profil, "url": url, "cle_env": cle_env, "seuil": seuil, **trace})
    _ecrire(r, [nouveau if (s.nom == nom and not s.livre) else s for s in enregistres])
    return nouveau


def retablir(r: Reglages, nom: str) -> None:
    """Service livré : efface ses modifications, .env s'applique de nouveau."""
    enregistres = _enregistres(r)
    if not any(s.livre and s.nom == nom for s in enregistres):
        raise ValueError(f"{nom} : aucune modification à effacer")
    _ecrire(r, [s for s in enregistres if not (s.livre and s.nom == nom)])


def retirer(r: Reglages, nom: str) -> None:
    enregistres = _enregistres(r)
    if not any(s.nom == nom and not s.livre for s in enregistres):
        raise ValueError(f"{nom} : service livré ou inconnu, il ne se retire pas")
    _ecrire(r, [s for s in enregistres if s.livre or s.nom != nom])
