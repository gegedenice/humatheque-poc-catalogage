"""Projets de catalogage (décision du 04/12).

Un projet a ses règles (`projets/<id>/regles/`) et ses prompts (`projets/<id>/prompts/`),
versionnés, et ses données (`data/projets/<id>/` : base SQLite avec lots, dossiers,
historique, réglages d'administration, catalogueurs, buckets). Les secrets et adresses
par défaut des services (`.env`), le code et les images téléversées (`data/uploads/`)
sont communs. Chaque projet a sa propre `Application` (et son planificateur) : la couche
de services ne change pas ; le registre choisit l'application du projet courant.

Migration : une installation d'avant les projets (`regles/`, `config/prompts/`,
`data/humatheque.db`) devient le projet « Thèses et mémoires » (`theses-memoires`).
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

import yaml
from pydantic import BaseModel, Field

from humatheque.config import Reglages, reglages as reglages_par_defaut

DEFAUT = "theses-memoires"
NOM_DEFAUT = "Thèses et mémoires"
IDENT = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
FICHIER = "projet.yaml"


class Projet(BaseModel):
    id: str
    nom: str
    description: str = ""
    archive: bool = False
    cree_le: str = Field(default_factory=lambda: datetime.now(UTC).date().isoformat())


def migrer(racine: Path) -> list[str]:
    """Installation d'avant les projets → projet theses-memoires. Idempotent ; rend les
    opérations faites (pour le journal de démarrage)."""
    faites = []
    projet = racine / "projets" / DEFAUT
    for ancien, nouveau in ((racine / "regles", projet / "regles"), (racine / "config" / "prompts", projet / "prompts")):
        if ancien.is_dir() and any(ancien.iterdir()) and not nouveau.exists():
            nouveau.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(ancien), str(nouveau))
            faites.append(f"{ancien.relative_to(racine)} → {nouveau.relative_to(racine)}")
    if (projet / "regles").is_dir() and not (projet / FICHIER).exists():
        (projet / FICHIER).write_text(yaml.safe_dump({"nom": NOM_DEFAUT}, allow_unicode=True), encoding="utf-8")
    # socle commun + variantes → un modèle de notice complet par variante (décision du 04/12)
    from humatheque.regles.migration import fusionner_socle

    for regles in sorted((racine / "projets").glob("*/regles")):
        faites += [f"{regles.parent.name} : {x}" for x in fusionner_socle(regles)]
    data, cible = racine / "data", racine / "data" / "projets" / DEFAUT
    if (data / "humatheque.db").exists() and not (cible / "humatheque.db").exists():
        cible.mkdir(parents=True, exist_ok=True)
        for f in data.iterdir():  # base (+ -wal, -shm) et journaux ; uploads/ et projets/ restent
            if f.is_file():
                shutil.move(str(f), str(cible / f.name))
                faites.append(f"data/{f.name} → data/projets/{DEFAUT}/{f.name}")
    return faites


class Registre:
    """Projets de l'instance et leur application (créée à la demande)."""

    def __init__(self, reglages: Reglages | None = None,
                 fabrique: Callable[[Reglages], "object"] | None = None, migration: bool = True) -> None:
        self.reglages = reglages or reglages_par_defaut()
        self.migrations = migrer(self.reglages.racine) if migration else []
        self._fabrique = fabrique
        self._applications: dict[str, object] = {}
        self._verrou = threading.Lock()

    @classmethod
    def unique(cls, application, ident: str = DEFAUT, nom: str = NOM_DEFAUT) -> "Registre":
        """Registre d'un seul projet, autour d'une application déjà construite (tests, CLI)."""
        r = cls(application.reglages, migration=False)
        r._applications[ident] = application
        r._seul = Projet(id=ident, nom=nom)
        return r

    # ------------------------------------------------------------ projets
    def projets(self, archives: bool = False) -> list[Projet]:
        if getattr(self, "_seul", None):
            return [self._seul]
        sortie = []
        for d in sorted(self.reglages.dossier_projets.glob(f"*/{FICHIER}")):
            meta = yaml.safe_load(d.read_text(encoding="utf-8")) or {}
            p = Projet(id=d.parent.name, nom=str(meta.get("nom") or d.parent.name),
                       description=str(meta.get("description") or ""), archive=bool(meta.get("archive")),
                       cree_le=str(meta.get("cree_le") or ""))
            if archives or not p.archive:
                sortie.append(p)
        # le premier projet en tête
        return sorted(sortie, key=lambda p: (p.id != DEFAUT, p.nom.lower()))

    def projet(self, ident: str) -> Projet | None:
        return next((p for p in self.projets(archives=True) if p.id == ident), None)

    def defaut(self) -> str:
        ids = [p.id for p in self.projets()]
        return DEFAUT if DEFAUT in ids else (ids[0] if ids else DEFAUT)

    def application(self, ident: str | None = None):
        from humatheque.application import Application, Introuvable

        ident = ident or self.defaut()
        with self._verrou:
            if ident not in self._applications:
                if self.projet(ident) is None:
                    raise Introuvable(f"projet {ident}")
                r = self.reglages.pour_projet(ident)
                self._applications[ident] = (self._fabrique or (lambda rr: Application(reglages=rr)))(r)
            return self._applications[ident]

    def applications(self) -> dict[str, object]:
        return {p.id: self.application(p.id) for p in self.projets()}

    # ------------------------------------------------------------ gestion
    def creer(self, ident: str, nom: str, source: str | None = None, copier_reglages: bool = True) -> Projet:
        """Nouveau projet : règles et prompts copiés d'un projet existant (sans archives) ;
        réglages d'administration (services, modèles, seuils, catalogueurs, buckets) copiés
        aussi si demandé. Les lots ne sont jamais copiés."""
        from humatheque.application import ActionImpossible

        ident = ident.strip().lower()
        if not IDENT.match(ident):
            raise ActionImpossible("identifiant : minuscules, chiffres et tirets (2 à 41 caractères)")
        if not nom.strip():
            raise ActionImpossible("nom du projet requis")
        dossier = self.reglages.dossier_projets / ident
        if dossier.exists():
            raise ActionImpossible(f"le projet {ident} existe déjà")
        source = source or self.defaut()
        src = self.reglages.dossier_projets / source
        if not (src / "regles").is_dir():
            raise ActionImpossible(f"projet source {source} introuvable")
        ignorer = shutil.ignore_patterns("archives")
        shutil.copytree(src / "regles", dossier / "regles", ignore=ignorer)
        if (src / "prompts").is_dir():
            shutil.copytree(src / "prompts", dossier / "prompts", ignore=ignorer)
        (dossier / FICHIER).write_text(yaml.safe_dump(
            {"nom": nom.strip(), "description": f"créé à partir de « {source} »",
             "cree_le": datetime.now(UTC).date().isoformat()}, allow_unicode=True), encoding="utf-8")
        if copier_reglages:
            base_src = self.reglages.pour_projet(source).dossier_data / "humatheque.db"
            if base_src.exists():
                cible = self.reglages.pour_projet(ident).dossier_data
                cible.mkdir(parents=True, exist_ok=True)
                self.application(ident)  # crée la base vide du projet
                with sqlite3.connect(cible / "humatheque.db") as c:
                    c.execute("ATTACH DATABASE ? AS src", (str(base_src),))
                    c.execute("INSERT OR REPLACE INTO reglages_admin SELECT * FROM src.reglages_admin")
                    c.commit()
                    c.execute("DETACH DATABASE src")
        return self.projet(ident)

    def modifier(self, ident: str, nom: str | None = None, description: str | None = None,
                 archive: bool | None = None) -> Projet:
        from humatheque.application import ActionImpossible, Introuvable

        chemin = self.reglages.dossier_projets / ident / FICHIER
        if not chemin.exists():
            raise Introuvable(f"projet {ident}")
        meta = yaml.safe_load(chemin.read_text(encoding="utf-8")) or {}
        if nom is not None:
            if not nom.strip():
                raise ActionImpossible("nom du projet requis")
            meta["nom"] = nom.strip()
        if description is not None:
            meta["description"] = description.strip()
        if archive is not None:
            if archive and ident == self.defaut() and len(self.projets()) == 1:
                raise ActionImpossible("le dernier projet actif ne s'archive pas")
            meta["archive"] = archive
        en_tete = "".join(l + "\n" for l in chemin.read_text(encoding="utf-8").splitlines() if l.startswith("#"))
        chemin.write_text(en_tete + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return self.projet(ident)

    # ------------------------------------------------------------ liens entre projets
    def projet_de(self, lot_id: str | None = None, dossier_id: str | None = None) -> str | None:
        """Projet qui contient ce lot ou ce dossier (les identifiants sont uniques)."""
        for ident, a in self.applications().items():
            if lot_id and a.store.lot(lot_id) is not None:
                return ident
            if dossier_id and a.store.ligne_dossier(dossier_id) is not None:
                return ident
        return None
