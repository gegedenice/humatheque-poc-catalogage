"""Catalogueurs et assignation des documents à reprendre (décision du 01/12).

La liste des catalogueurs (nom, adresse électronique) se gère dans
l'administration ; elle est enregistrée dans la base (`data/`), jamais dans
git. Elle alimente le sélecteur « Catalogueur » de toutes les pages.
Un document à reprendre s'assigne à un catalogueur de la liste ; on le
prévient par un lien `mailto:` (sa messagerie, aucun serveur de mail)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from pydantic import BaseModel

if TYPE_CHECKING:
    from humatheque.application import Application

CLE = "catalogueurs"
COURRIEL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Catalogueur(BaseModel):
    nom: str
    email: str


class DocumentAssigne(BaseModel):
    dossier_id: str
    lot_id: str
    lot_libelle: str
    document_id: str
    titre: str | None
    categorie: str
    motif: str | None
    assigne_par: str
    assigne_le: Any


class Catalogueurs:
    """Cas d'usage (mélangés à `Application`)."""

    def catalogueurs(self: "Application") -> list[Catalogueur]:
        enregistre = self.store.reglage_admin(CLE)
        return [Catalogueur(**c) for c in (enregistre[0] if enregistre else [])]

    def enregistrer_catalogueurs(self: "Application", liste: list[dict[str, str]], auteur: str) -> list[Catalogueur]:
        from humatheque.application import ActionImpossible

        if not auteur.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser la modification.")
        propres, noms = [], set()
        for c in liste:
            nom, email = (c.get("nom") or "").strip(), (c.get("email") or "").strip()
            if not nom and not email:
                continue  # ligne vide (formulaire)
            if not nom or not COURRIEL.match(email):
                raise ActionImpossible(f"catalogueur « {nom or email} » : nom et adresse électronique valides requis")
            if nom.lower() in noms:
                raise ActionImpossible(f"catalogueur « {nom} » en double")
            noms.add(nom.lower())
            propres.append({"nom": nom, "email": email})
        self.store.ecrire_reglage_admin(CLE, sorted(propres, key=lambda c: c["nom"].lower()), auteur.strip())
        return self.catalogueurs()

    def assigner(self: "Application", dossier_ids: list[str], nom: str, par: str) -> int:
        """Assigne (nom vide : désassigne) des documents à reprendre ; journalisé dans chaque dossier."""
        from humatheque.application import ActionImpossible, categorie
        from humatheque.workflow.modeles import Assignation

        if not par.strip():
            raise ActionImpossible("Indiquez votre nom pour journaliser l'assignation.")
        nom = nom.strip()
        if nom and nom not in {c.nom for c in self.catalogueurs()}:
            raise ActionImpossible(f"catalogueur inconnu : {nom} (liste dans l'administration)")
        if not dossier_ids:
            raise ActionImpossible("aucun document sélectionné")
        n = 0
        for dossier_id in dossier_ids:
            d = self._dossier(dossier_id)
            ligne = self.store.ligne_dossier(dossier_id)
            if categorie(ligne.etat, d) not in ("a_reprendre", "incident"):
                continue  # seuls les documents à reprendre ou en incident s'assignent
            d.assignation = Assignation(a=nom, par=par.strip()) if nom else None
            d.noter(d.etape_arret or "dossier", "assignation", {"a": nom or None}, par.strip())
            self.store.enregistrer_dossier(d, ligne.lot_id, ligne.rang, ligne.etat)
            n += 1
        return n

    def documents_assignes(self: "Application", nom: str) -> list[DocumentAssigne]:
        """Documents encore à reprendre (ou en incident) assignés à `nom`, tous lots non archivés."""
        from humatheque.application import categorie, libelle_lot

        docs = []
        for lot in self.store.lots(1000):
            dossiers = self.store.dossiers_du_lot(lot.id)
            libelle = None
            for ligne, d in dossiers:
                c = categorie(ligne.etat, d)
                if d.assignation and d.assignation.a == nom and c in ("a_reprendre", "incident"):
                    libelle = libelle or libelle_lot(lot, [x.document.id for _, x in dossiers])
                    docs.append(DocumentAssigne(
                        dossier_id=d.id, lot_id=lot.id, lot_libelle=libelle, document_id=d.document.id,
                        titre=(d.metadonnees or {}).get("title"), categorie=c, motif=d.motif_arret,
                        assigne_par=d.assignation.par, assigne_le=d.assignation.le))
        return docs

    def lien_prevenir(self: "Application", nom: str, dossier_ids: list[str], base_url: str) -> str | None:
        """Lien `mailto:` vers le catalogueur, objet et corps remplis (documents et liens)."""
        c = next((c for c in self.catalogueurs() if c.nom == nom), None)
        if c is None or not dossier_ids:
            return None
        lignes = []
        for dossier_id in dossier_ids:
            d = self._dossier(dossier_id)
            titre = (d.metadonnees or {}).get("title") or d.document.id
            lignes.append(f"- {titre}\n  {base_url.rstrip('/')}/dossiers/{d.id}")
        objet = f"Humathèque : {len(dossier_ids)} document(s) à reprendre"
        corps = (f"Bonjour {c.nom},\n\nJe t'ai assigné {len(dossier_ids)} document(s) à reprendre "
                 f"dans Humathèque POC catalogage :\n\n" + "\n".join(lignes) +
                 f"\n\nTous tes documents : {base_url.rstrip('/')}/mes-documents?catalogueur={quote(c.nom)}\n")
        return f"mailto:{quote(c.email, safe='@')}?subject={quote(objet)}&body={quote(corps)}"
