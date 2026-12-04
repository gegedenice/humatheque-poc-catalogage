"""Fixtures communes : copie des règles du projet dans une racine temporaire,
modifiable fichier par fichier (règles fabriquées pour le vérificateur)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

RACINE = Path(__file__).resolve().parents[1]


class ReglesFabriquees:
    """Copie de regles/ que l'on altère pour fabriquer des défauts."""

    def __init__(self, racine: Path) -> None:
        self.racine = racine
        self.dossier = racine / "projets" / "theses-memoires" / "regles"

    @property
    def reglages(self):
        from humatheque.config import Reglages

        return Reglages(_env_file=None, racine=self.racine)

    def texte(self, rel: str) -> str:
        return (self.dossier / rel).read_text(encoding="utf-8")

    def ecrire(self, rel: str, contenu: str | dict) -> None:
        if not isinstance(contenu, str):
            contenu = yaml.safe_dump(contenu, allow_unicode=True, sort_keys=False)
        (self.dossier / rel).write_text(contenu, encoding="utf-8")

    def lire(self, rel: str) -> Any:
        return yaml.safe_load(self.texte(rel))

    def modeles(self, modele: str | None = None) -> list[str]:
        """Fichiers des modèles de notice (tous, ou celui demandé)."""
        if modele:
            return [f"notice/{modele}.yaml"]
        return sorted(f"notice/{p.name}" for p in (self.dossier / "notice").glob("*.yaml"))

    def ajouter_zone(self, ou: str, zone: dict) -> None:
        """Ajoute une zone à tous les modèles de notice (`ou` = « tous ») ou à l'un d'eux."""
        for rel in self.modeles(None if ou == "tous" else ou):
            p = self.lire(rel)
            p["zones"].append(dict(zone))
            self.ecrire(rel, p)

    def modifier_zone(self, id_: str, modele: str | None = None, **champs: Any) -> None:
        """Modifie une zone dans tous les modèles qui l'ont (ou dans `modele`)."""
        trouvees = 0
        for rel in self.modeles(modele):
            p = self.lire(rel)
            for z in p["zones"]:
                if str(z["id"]) == id_:
                    z.update(champs)
                    trouvees += 1
            self.ecrire(rel, p)
        assert trouvees, f"aucune zone « {id_} »"

    def modifier_sous_zone(self, id_: str, code: str, modele: str | None = None, **champs: Any) -> None:
        trouvees = 0
        for rel in self.modeles(modele):
            p = self.lire(rel)
            for z in p["zones"]:
                if str(z["id"]) == id_:
                    for sz in z["sous_zones"]:
                        if str(sz["code"]) == code:
                            sz.update(champs)
                            trouvees += 1
            self.ecrire(rel, p)
        assert trouvees, f"zone {id_} : aucune sous-zone ${code}"

    def ajouter_branche(self, etape: str, noeud: dict, position: int | None = None) -> None:
        """Ajoute une branche à la racine de l'arbre d'une étape de pipeline.yaml."""
        d = self.lire("pipeline.yaml")
        branches = d["etapes"][etape].setdefault("branches", [])
        branches.insert(len(branches) if position is None else position, noeud)
        self.ecrire("pipeline.yaml", d)

    def modifier_etape(self, etape: str, **champs: Any) -> None:
        d = self.lire("pipeline.yaml")
        d["etapes"][etape].update(champs)
        self.ecrire("pipeline.yaml", d)

    def charger(self):
        from humatheque.regles import charger_regles

        return charger_regles(self.reglages)


@pytest.fixture
def regles_fabriquees(tmp_path: Path) -> ReglesFabriquees:
    shutil.copytree(RACINE / "projets" / "theses-memoires", tmp_path / "projets" / "theses-memoires", ignore=shutil.ignore_patterns("archives"))
    return ReglesFabriquees(tmp_path)


@pytest.fixture(scope="session")
def regles():
    from humatheque.regles import charger_regles

    return charger_regles()
