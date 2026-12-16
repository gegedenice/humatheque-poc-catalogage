"""Réponses des services pour les mocks respx, dérivées des fixtures réelles."""

from __future__ import annotations

import copy
import json
from pathlib import Path

DOSSIER = Path(__file__).parent / "fixtures" / "services"

ALMA_URL = "https://alma.test"
SUDOC_URL = "https://sudoc.test"
IDREF_URL = "https://idref.test"
DEWEY_URL = "https://dewey.test"
DOCTYPE_URL = "https://doctype.test"


def fixture(nom: str) -> dict:
    return json.loads((DOSSIER / f"{nom}.json").read_text(encoding="utf-8"))


def notice_xml() -> str:
    return (DOSSIER / "sudoc-229969437.xml").read_text(encoding="utf-8")


def alma(statut: str = "no_academic_record_found", ppn: str | None = None) -> dict:
    r = fixture("alma")
    r["status"] = statut
    if statut == "no_academic_record_found":
        r["candidates"], r["best_academic_candidate"] = [], None
        r["decision_support"] = {"best_candidate_ppn": None, "best_candidate_has_ppn": False, "ppns": []}
    elif ppn:
        r["decision_support"]["best_candidate_ppn"] = ppn
    return r


def sudoc(candidats: list[tuple[str, float, str | None]], statut: str = "no_print_duplicate_found") -> dict:
    """candidats : (ppn, score final, thesis_state ; None = clé absente)."""
    r = fixture("sudoc")
    modele = r["candidates"][0]
    r["status"] = statut
    r["candidates"] = []
    for ppn, score, etat in candidats:
        c = copy.deepcopy(modele)
        c["ppn"], c["url"] = ppn, f"https://www.sudoc.fr/{ppn}"
        c["score"]["final"] = score
        if etat is None:
            c.pop("thesis_state", None)
        else:
            c["thesis_state"] = etat
            c["carrier"] = "electronic" if etat == "electronic" else "printed_or_physical"
        r["candidates"].append(c)
    return r


def idref_personne(statut: str = "accepted", ppn: str | None = "026940345") -> dict:
    r = fixture("idref")
    r["status"] = statut
    r["best_ppn"] = ppn if statut == "accepted" else None
    return r


def idref_organisations() -> dict:
    return fixture("idreforg")


def dewey() -> dict:
    return fixture("dewey")


def type_doc(document_type: str = "thèse", probabilite: float = 0.91, low_confidence: bool | None = None) -> dict:
    """Réponse de doctype-classifier /document-type (README du service, 16/12)."""
    autre = "mémoire" if document_type == "thèse" else "thèse"
    r = {"document_type": document_type,
         "probabilities": {document_type: probabilite, autre: round(1 - probabilite, 4)},
         "clues": [{"ngram": "tora", "word": "doctorat", "label": "thèse", "contribution": 0.41},
                   {"ngram": "maste", "word": "master", "label": "mémoire", "contribution": 0.12}],
         "text": "UNIVERSITE ... THÈSE DE DOCTORAT ...",
         "model": {"classifier": "Geraldine/these-memoire-classifier", "classifier_revision": "0707bf0",
                   "ocr": "PleIAs/Pleias-OCR", "ocr_revision": "1b64b76", "sklearn": "1.10.0"}}
    r["low_confidence"] = probabilite < 0.6 if low_confidence is None else low_confidence
    return r


# ---------------------------------------------------------------- scénario complet
VLM = "https://vlm.test/v1/chat/completions"

# Réponse du VLM avec le prompt de l'atelier (décision du 11/11) : capitales passées
# en casse de phrase avec accents, noms de personnes en casse de phrase, sans civilité.
EXTRACTION = {
    "title": "Contribution à l'étude de la démocratie en Afrique",
    "subtitle": None,
    "author": "Jean-Daniel Dubois",
    "degree_type": "Thèse de doctorat",
    "discipline": "Science politique",
    "volume": None,
    "granting_institution": "École pratique des hautes études",
    "co_tutelle_institutions": [],
    "doctoral_school": None,
    "defense_year": "1998",
    "advisor": ["Marie-France de La Roche"],
    "jury_president": None,
    "reviewers": ["Luc Petit"],
    "committee_members": [],
    "language": "fre",
    "confidence": 0.9,
}


def png() -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (100, 140), "white").save(buf, format="PNG")
    return buf.getvalue()


def services(regles, fournisseur=None, registre_nnt=None):
    """Services du workflow pointant vers les URL simulées ; registre NNT temporaire."""
    import tempfile
    from pathlib import Path

    from humatheque.extraction.fournisseurs import FournisseurOpenAICompatible
    from humatheque.nnt import RegistreNNT
    from humatheque.services import ClientService
    from humatheque.workflow import Services

    return Services(
        regles=regles,
        vlm=FournisseurOpenAICompatible(fournisseur or "vlm", VLM, "google/gemma-4-26B-A4B-it", timeout=5),
        alma=ClientService("alma-checker", ALMA_URL),
        sudoc=ClientService("sudoc-checker", SUDOC_URL),
        idref=ClientService("idref-linker", IDREF_URL),
        dewey=ClientService("dewey-classifier", DEWEY_URL),
        type_document=ClientService("doctype-classifier", DOCTYPE_URL),
        registre_nnt=registre_nnt or RegistreNNT(Path(tempfile.mkdtemp()) / "nnt.db"),
        projet="theses-memoires",
    )


def _orgs_acceptees() -> dict:
    o = copy.deepcopy(idref_organisations())
    o["co_tutelle_institutions"] = []
    o["doctoral_school"] = None
    return o


def type_par_fichier(types: dict[str, str], defaut: str = "thèse"):
    """Réponse de /document-type selon le nom du fichier envoyé (respx side_effect)."""
    import httpx

    def repondre(request):
        for nom, t in types.items():
            if f'filename="{nom}"'.encode() in request.content:
                return httpx.Response(200, json=type_doc(t))
        return httpx.Response(200, json=type_doc(defaut))
    return repondre


def simuler(extraction=None, alma=None, sudoc=None, orgs=None, idref_statut="accepted", type_document=None):
    """Monte les routes respx de tous les services (dans un contexte respx actif)."""
    import respx

    contenu = json.dumps(EXTRACTION if extraction is None else extraction, ensure_ascii=False)
    return {
        "type": (respx.post(f"{DOCTYPE_URL}/document-type").mock(side_effect=type_document)
                 if callable(type_document) else
                 respx.post(f"{DOCTYPE_URL}/document-type").respond(json=type_document or type_doc())),
        "vlm": respx.post(VLM).respond(json={"choices": [{"message": {"content": contenu}}]}),
        "alma": respx.post(url__regex=rf"{ALMA_URL}/check/.*").respond(json=alma or globals()["alma"]()),
        "sudoc": respx.post(url__regex=rf"{SUDOC_URL}/check/.*").respond(json=sudoc or globals()["sudoc"]([])),
        "idref": respx.post(f"{IDREF_URL}/align/person").respond(json=idref_personne(idref_statut)),
        "orgs": respx.post(f"{IDREF_URL}/align/thesis-organizations").respond(
            json=orgs if orgs is not None else _orgs_acceptees()),
        "dewey": respx.post(f"{DEWEY_URL}/classify").respond(json=dewey()),
        "notice": respx.get(url__regex=r"https://www\.sudoc\.fr/\d+X?\.xml").respond(text=notice_xml()),
    }
