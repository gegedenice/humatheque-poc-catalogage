"""Registre des numéros nationaux de thèse (NNT) attribués par l'application.

Décision du 16/12 : la zone 029 des thèses originales imprimées de l'EPHE se
compose `‹annee›‹code_etab›‹numero_nnt›` (modèle de notice) ; `numero_nnt` est un
numéro incrémental, à partir de `debut` (variable `numero_nnt` de
`regles/variables.yaml`, 6000), attribué une seule fois par dossier.

Le registre est **commun à l'instance** (`data/nnt.db`, hors git) : tous les projets
puisent dans la même suite, un numéro n'est jamais attribué deux fois. Une
attribution est idempotente : relancer la génération d'un dossier rend son numéro ;
seule l'année du NNT suit une correction de l'extraction.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

from pydantic import BaseModel, Field

SCHEMA = """
CREATE TABLE IF NOT EXISTS attributions (
    numero INTEGER PRIMARY KEY,
    dossier TEXT NOT NULL UNIQUE,
    nnt TEXT NOT NULL,
    projet TEXT NOT NULL,
    document TEXT NOT NULL,
    attribue_le TEXT NOT NULL,
    modifie_le TEXT
);
"""


class AttributionNNT(BaseModel):
    numero: int = Field(description="numéro incrémental (numero_nnt)")
    nnt: str = Field(description="NNT complet tel qu'à la dernière génération, ex. 2004EPHE6000")
    dossier: str
    projet: str = ""
    document: str = ""
    attribue_le: datetime
    modifie_le: datetime | None = None


class RegistreNNT:
    def __init__(self, chemin: Path) -> None:
        self.chemin = Path(chemin)
        self._verrou = threading.Lock()
        self.chemin.parent.mkdir(parents=True, exist_ok=True)
        with self._connexion() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _connexion(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.chemin, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @staticmethod
    def _ligne(r: sqlite3.Row) -> AttributionNNT:
        return AttributionNNT(**dict(r))

    def du_dossier(self, dossier: str) -> AttributionNNT | None:
        with self._connexion() as c:
            r = c.execute("SELECT * FROM attributions WHERE dossier = ?", (dossier,)).fetchone()
        return self._ligne(r) if r else None

    def attribuer(self, dossier: str, annee: str, code_etab: str, debut: int,
                  projet: str = "", document: str = "") -> AttributionNNT:
        """Numéro du dossier (déjà attribué ou suivant), NNT recomposé avec l'année donnée.
        Transaction IMMÉDIATE : deux traitements simultanés n'obtiennent jamais le même numéro
        (verrou SQLite, partagé par les projets et les processus)."""
        maintenant = datetime.now(UTC).isoformat()
        with self._verrou, self._connexion() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                r = c.execute("SELECT * FROM attributions WHERE dossier = ?", (dossier,)).fetchone()
                if r:
                    nnt = f"{annee}{code_etab}{r['numero']}"
                    if nnt != r["nnt"]:  # année corrigée : même numéro, NNT mis à jour
                        c.execute("UPDATE attributions SET nnt = ?, modifie_le = ? WHERE dossier = ?",
                                  (nnt, maintenant, dossier))
                else:
                    dernier = c.execute("SELECT MAX(numero) FROM attributions").fetchone()[0]
                    numero = max(debut, (dernier or 0) + 1)
                    nnt = f"{annee}{code_etab}{numero}"
                    c.execute("INSERT INTO attributions (numero, dossier, nnt, projet, document, attribue_le) "
                              "VALUES (?, ?, ?, ?, ?, ?)", (numero, dossier, nnt, projet, document, maintenant))
                r = c.execute("SELECT * FROM attributions WHERE dossier = ?", (dossier,)).fetchone()
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return self._ligne(r)

    def liste(self, limite: int = 200) -> list[AttributionNNT]:
        with self._connexion() as c:
            rs = c.execute("SELECT * FROM attributions ORDER BY numero DESC LIMIT ?", (limite,)).fetchall()
        return [self._ligne(r) for r in rs]
