"""Persistance SQLite (SPEC §10) : lots, dossiers (JSON versionné par
`schema_version`) et ingestions (historique des balayages et traitements,
ING-T-003). Une connexion par opération, verrou d'écriture : le store est
partagé par les fils du ThreadPoolExecutor."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from humatheque.issues import normaliser
from pydantic import BaseModel, Field

from humatheque.notice.versions import VersionNotice
from humatheque.workflow.modeles import Dossier

SCHEMA = """
CREATE TABLE IF NOT EXISTS lots (
    id TEXT PRIMARY KEY,
    cree_le TEXT NOT NULL,
    mode INTEGER NOT NULL,
    declencheur TEXT NOT NULL,
    parametres TEXT NOT NULL,
    nb_documents INTEGER NOT NULL,
    termine_le TEXT
);
CREATE TABLE IF NOT EXISTS dossiers (
    id TEXT PRIMARY KEY,
    lot_id TEXT NOT NULL REFERENCES lots(id),
    rang INTEGER NOT NULL,
    document_id TEXT NOT NULL,
    etat TEXT NOT NULL,            -- en_attente | en_cours | termine
    routage TEXT,
    maj_le TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    donnees TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dossiers_lot ON dossiers(lot_id, rang);
CREATE INDEX IF NOT EXISTS dossiers_document ON dossiers(document_id, maj_le);
CREATE TABLE IF NOT EXISTS notice_versions (
    dossier_id TEXT NOT NULL REFERENCES dossiers(id),
    numero INTEGER NOT NULL,
    le TEXT NOT NULL,
    auteur TEXT NOT NULL,
    source TEXT NOT NULL,          -- générée | convertie | édition | report
    statut TEXT NOT NULL,          -- générée | éditée | validée | proposée | reportée | ignorée
    texte TEXT NOT NULL,
    diff TEXT NOT NULL,
    PRIMARY KEY (dossier_id, numero)
);
CREATE TABLE IF NOT EXISTS reglages_admin (
    cle TEXT PRIMARY KEY,
    valeur TEXT NOT NULL,
    maj_le TEXT NOT NULL,
    auteur TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idref_notices (
    ppn TEXT PRIMARY KEY,          -- cache des notices IdRef affichées (aide au choix)
    le TEXT NOT NULL,
    donnees TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ingestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    le TEXT NOT NULL,
    type TEXT NOT NULL,            -- balayage | traitement
    declencheur TEXT NOT NULL,     -- manuel | planifie | evenement
    lot_id TEXT,
    documents TEXT NOT NULL,
    resultat TEXT NOT NULL
);
"""


def _maintenant() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Lot(BaseModel):
    id: str
    cree_le: datetime
    mode: int
    declencheur: str
    parametres: dict[str, Any]
    nb_documents: int
    termine_le: datetime | None = None
    nom: str | None = Field(None, description="libellé saisi par un catalogueur (sinon calculé)")
    archive_le: datetime | None = Field(None, description="lot archivé : masqué des listes, réversible")


class LigneDossier(BaseModel):
    """Résumé d'un dossier, sans le JSON complet."""

    id: str
    lot_id: str
    rang: int
    document_id: str
    etat: str
    routage: str | None
    maj_le: datetime


class Ingestion(BaseModel):
    id: int
    le: datetime
    type: str
    declencheur: str
    lot_id: str | None
    documents: list[str] = Field(default_factory=list)
    resultat: dict[str, Any] = Field(default_factory=dict)


class Store:
    def __init__(self, chemin: Path) -> None:
        self.chemin = chemin
        chemin.parent.mkdir(parents=True, exist_ok=True)
        self._verrou = threading.Lock()
        with self._connexion() as c:
            c.executescript(SCHEMA)
            # Colonnes ajoutées après coup (12/2026) : bases existantes mises à niveau sans perte
            colonnes = {r[1] for r in c.execute("PRAGMA table_info(lots)")}
            for col in ("nom", "archive_le"):
                if col not in colonnes:
                    c.execute(f"ALTER TABLE lots ADD COLUMN {col} TEXT")

    @contextmanager
    def _connexion(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.chemin, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ------------------------------------------------------------ lots
    def creer_lot(self, lot: Lot) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("INSERT INTO lots (id, cree_le, mode, declencheur, parametres, nb_documents, termine_le, nom) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (lot.id, lot.cree_le.isoformat(), lot.mode, lot.declencheur,
                       json.dumps(lot.parametres, ensure_ascii=False), lot.nb_documents, None, lot.nom))

    def renommer_lot(self, lot_id: str, nom: str | None) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE lots SET nom = ? WHERE id = ?", (nom, lot_id))

    def archiver_lot(self, lot_id: str, archive: bool) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE lots SET archive_le = ? WHERE id = ?", (_maintenant() if archive else None, lot_id))

    def supprimer_lot(self, lot_id: str) -> None:
        """Suppression définitive : versions de notice, dossiers et lot ; l'historique garde
        la trace du traitement (lot_id conservé, lot introuvable)."""
        with self._verrou, self._connexion() as c:
            c.execute("DELETE FROM notice_versions WHERE dossier_id IN (SELECT id FROM dossiers WHERE lot_id = ?)",
                      (lot_id,))
            c.execute("DELETE FROM dossiers WHERE lot_id = ?", (lot_id,))
            c.execute("DELETE FROM lots WHERE id = ?", (lot_id,))

    def retirer_dossiers(self, lot_id: str, dossier_ids: list[str], retrait: dict[str, Any]) -> None:
        """Retire des dossiers d'un lot (retour du 04/12) : dossiers et versions de notice
        supprimés, retrait ajouté aux paramètres du lot, nombre de documents mis à jour."""
        marques = ",".join("?" * len(dossier_ids))
        with self._verrou, self._connexion() as c:
            c.execute(f"DELETE FROM notice_versions WHERE dossier_id IN ({marques})", dossier_ids)
            n = c.execute(f"DELETE FROM dossiers WHERE lot_id = ? AND id IN ({marques})",
                          [lot_id, *dossier_ids]).rowcount
            parametres = json.loads(c.execute("SELECT parametres FROM lots WHERE id = ?", (lot_id,)).fetchone()[0])
            parametres.setdefault("retraits", []).append(retrait)
            c.execute("UPDATE lots SET parametres = ?, nb_documents = nb_documents - ? WHERE id = ?",
                      (json.dumps(parametres, ensure_ascii=False), n, lot_id))

    def terminer_lot(self, lot_id: str) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE lots SET termine_le = ? WHERE id = ? AND termine_le IS NULL", (_maintenant(), lot_id))

    def rouvrir_lot(self, lot_id: str) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE lots SET termine_le = NULL WHERE id = ?", (lot_id,))

    def lot(self, lot_id: str) -> Lot | None:
        with self._connexion() as c:
            r = c.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        return self._lot(r) if r else None

    def lots(self, limite: int = 50, archives: bool | None = False) -> list[Lot]:
        """Lots les plus récents ; archives : False (défaut) les exclut, True seulement eux, None tous."""
        condition = {False: "WHERE archive_le IS NULL", True: "WHERE archive_le IS NOT NULL", None: ""}[archives]
        with self._connexion() as c:
            rows = c.execute(f"SELECT * FROM lots {condition} ORDER BY cree_le DESC, id DESC LIMIT ?",
                             (limite,)).fetchall()
        return [self._lot(r) for r in rows]

    @staticmethod
    def _lot(r: sqlite3.Row) -> Lot:
        return Lot(id=r["id"], cree_le=r["cree_le"], mode=r["mode"], declencheur=r["declencheur"],
                   parametres=json.loads(r["parametres"]), nb_documents=r["nb_documents"],
                   termine_le=r["termine_le"], nom=r["nom"], archive_le=r["archive_le"])

    # ------------------------------------------------------------ dossiers
    def enregistrer_dossier(self, d: Dossier, lot_id: str, rang: int, etat: str) -> None:
        donnees = d.model_dump_json()
        with self._verrou, self._connexion() as c:
            c.execute(
                """INSERT INTO dossiers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET etat = excluded.etat, routage = excluded.routage,
                   maj_le = excluded.maj_le, schema_version = excluded.schema_version, donnees = excluded.donnees""",
                (d.id, lot_id, rang, d.document.id, etat, d.routage, _maintenant(), d.schema_version, donnees))

    def changer_etat(self, dossier_id: str, etat: str) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE dossiers SET etat = ?, maj_le = ? WHERE id = ?", (etat, _maintenant(), dossier_id))

    def dossier(self, dossier_id: str) -> Dossier | None:
        with self._connexion() as c:
            r = c.execute("SELECT donnees FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
        return Dossier.model_validate_json(r["donnees"]) if r else None

    def ligne_dossier(self, dossier_id: str) -> LigneDossier | None:
        with self._connexion() as c:
            r = c.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
        return self._ligne(r) if r else None

    def dossiers_du_lot(self, lot_id: str) -> list[tuple[LigneDossier, Dossier]]:
        with self._connexion() as c:
            rows = c.execute("SELECT * FROM dossiers WHERE lot_id = ? ORDER BY rang", (lot_id,)).fetchall()
        return [(self._ligne(r), Dossier.model_validate_json(r["donnees"])) for r in rows]

    def lignes_du_lot(self, lot_id: str) -> list[LigneDossier]:
        with self._connexion() as c:
            rows = c.execute("SELECT * FROM dossiers WHERE lot_id = ? ORDER BY rang", (lot_id,)).fetchall()
        return [self._ligne(r) for r in rows]

    def derniers_par_document(self) -> dict[str, LigneDossier]:
        """Dernier dossier de chaque document (statut affiché pour les dossiers MinIO)."""
        with self._connexion() as c:
            rows = c.execute("SELECT * FROM dossiers ORDER BY maj_le").fetchall()
        return {r["document_id"]: self._ligne(r) for r in rows}

    @staticmethod
    def _ligne(r: sqlite3.Row) -> LigneDossier:
        return LigneDossier(id=r["id"], lot_id=r["lot_id"], rang=r["rang"], document_id=r["document_id"],
                            etat=r["etat"], routage=normaliser(r["routage"]), maj_le=r["maj_le"])

    # ------------------------------------------------------------ ingestions
    def noter_ingestion(self, type_: str, declencheur: str, documents: list[str], resultat: dict[str, Any],
                        lot_id: str | None = None) -> int:
        with self._verrou, self._connexion() as c:
            cur = c.execute("INSERT INTO ingestions (le, type, declencheur, lot_id, documents, resultat) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (_maintenant(), type_, declencheur, lot_id, json.dumps(documents, ensure_ascii=False),
                             json.dumps(resultat, ensure_ascii=False)))
            return int(cur.lastrowid or 0)

    def maj_ingestion(self, ingestion_id: int, resultat: dict[str, Any]) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE ingestions SET resultat = ? WHERE id = ?",
                      (json.dumps(resultat, ensure_ascii=False), ingestion_id))

    @staticmethod
    def _condition_purge(vides: bool, avant: datetime | None) -> tuple[str, list[Any]]:
        """Balayages vides (aucun nouveau dossier, pas d'erreur) OU entrées antérieures à `avant`."""
        conditions, params = [], []
        if vides:
            conditions.append("(type = 'balayage' AND COALESCE(json_extract(resultat, '$.nouveaux'), 0) = 0"
                              " AND json_extract(resultat, '$.erreur') IS NULL)")
        if avant is not None:
            conditions.append("le < ?")
            params.append(avant.isoformat(timespec="seconds"))
        return (" OR ".join(conditions) or "0"), params

    def compter_purge(self, vides: bool, avant: datetime | None) -> int:
        condition, params = self._condition_purge(vides, avant)
        with self._connexion() as c:
            return int(c.execute(f"SELECT COUNT(*) FROM ingestions WHERE {condition}", params).fetchone()[0])

    def purger_ingestions(self, vides: bool, avant: datetime | None) -> int:
        condition, params = self._condition_purge(vides, avant)
        with self._verrou, self._connexion() as c:
            return c.execute(f"DELETE FROM ingestions WHERE {condition}", params).rowcount

    def ingestions(self, limite: int = 100) -> list[Ingestion]:
        with self._connexion() as c:
            rows = c.execute("SELECT * FROM ingestions ORDER BY le DESC, id DESC LIMIT ?", (limite,)).fetchall()
        return [Ingestion(id=r["id"], le=r["le"], type=r["type"], declencheur=r["declencheur"], lot_id=r["lot_id"],
                          documents=json.loads(r["documents"]), resultat=json.loads(r["resultat"])) for r in rows]

    # ------------------------------------------------------------ cache IdRef
    def notice_idref(self, ppn: str) -> tuple[dict[str, Any], datetime] | None:
        with self._connexion() as c:
            r = c.execute("SELECT * FROM idref_notices WHERE ppn = ?", (ppn,)).fetchone()
        return (json.loads(r["donnees"]), datetime.fromisoformat(r["le"])) if r else None

    def ecrire_notice_idref(self, ppn: str, donnees: dict[str, Any]) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("INSERT OR REPLACE INTO idref_notices VALUES (?, ?, ?)",
                      (ppn, _maintenant(), json.dumps(donnees, ensure_ascii=False)))

    # ------------------------------------------------------------ versions de notice
    def versions(self, dossier_id: str) -> list[VersionNotice]:
        with self._connexion() as c:
            rows = c.execute("SELECT * FROM notice_versions WHERE dossier_id = ? ORDER BY numero",
                             (dossier_id,)).fetchall()
        return [VersionNotice(**dict(r)) for r in rows]

    def statuts_notices(self, lot_id: str) -> dict[str, str]:
        """Statut de la version courante de la notice de chaque dossier du lot (une requête)."""
        with self._connexion() as c:
            rows = c.execute(
                "SELECT v.dossier_id, v.statut FROM notice_versions v JOIN dossiers d ON d.id = v.dossier_id "
                "WHERE d.lot_id = ? AND v.statut NOT IN ('proposée', 'reportée', 'ignorée') "
                "ORDER BY v.dossier_id, v.numero", (lot_id,)).fetchall()
        return {r["dossier_id"]: r["statut"] for r in rows}  # la dernière l'emporte

    def ajouter_version(self, v: VersionNotice) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("INSERT INTO notice_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (v.dossier_id, v.numero, v.le.isoformat(), v.auteur, v.source, v.statut, v.texte, v.diff))

    def statut_version(self, dossier_id: str, numero: int, statut: str) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("UPDATE notice_versions SET statut = ? WHERE dossier_id = ? AND numero = ?",
                      (statut, dossier_id, numero))

    # ------------------------------------------------------------ réglages d'administration
    def reglage_admin(self, cle: str) -> tuple[Any, str, str] | None:
        """(valeur, maj_le, auteur) ou None."""
        with self._connexion() as c:
            r = c.execute("SELECT * FROM reglages_admin WHERE cle = ?", (cle,)).fetchone()
        return (json.loads(r["valeur"]), r["maj_le"], r["auteur"]) if r else None

    def ecrire_reglage_admin(self, cle: str, valeur: Any, auteur: str) -> None:
        with self._verrou, self._connexion() as c:
            c.execute("INSERT INTO reglages_admin VALUES (?, ?, ?, ?) ON CONFLICT(cle) DO UPDATE SET "
                      "valeur = excluded.valeur, maj_le = excluded.maj_le, auteur = excluded.auteur",
                      (cle, json.dumps(valeur, ensure_ascii=False), _maintenant(), auteur))
