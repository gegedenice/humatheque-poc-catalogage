"""Type de document (thèse / mémoire) d'après la page de titre, première étape du workflow
(décision du 16/12) : client doctype-classifier, étape « type » de pipeline.yaml, reprise
manuelle, type fourni, dossiers antérieurs, lots mixtes, ingestion sans dossiers TH / MM
(ING-F-009)."""

import html
import json

import httpx
import pytest
import respx

import services_simules as sim
from humatheque.application import EntreeLot
from humatheque.services import ClientService, ServiceIndisponible
from humatheque.services.type_document import classer_type
from humatheque.workflow import Document, Dossier, Workflow, choisir_type
from services_simules import DOCTYPE_URL, VLM, png, simuler
from test_web import _televerser, app, client  # noqa: F401  (fixtures)


@pytest.fixture
def services(regles):
    return sim.services(regles)


@pytest.fixture
def workflow(services):
    return Workflow(services, relances=0, delai=0, attendre=lambda s: None)


@pytest.fixture
def page(tmp_path):
    f = tmp_path / "page_de_titre.png"
    f.write_bytes(png())
    return str(f)


def dossier(page, type_document=None):
    return Dossier(id="d1", document=Document(id="theses/CESOR/doc_01", type_document=type_document,
                                              type_fourni=type_document is not None, images=[page, page]))


# ---------------------------------------------------------------- client
@respx.mock
def test_client_multipart_et_cle():
    route = respx.post(f"{DOCTYPE_URL}/document-type").respond(json=sim.type_doc("mémoire", 0.83))
    res, appel = classer_type(ClientService("doctype-classifier", DOCTYPE_URL, "cle-test"), png(),
                              "s3://images/theses/x/page_de_titre.png?v=1")
    req = route.calls[0].request
    assert req.headers["X-API-Key"] == "cle-test" and req.headers["content-type"].startswith("multipart/form-data")
    assert b'name="file"; filename="page_de_titre.png"' in req.content
    assert (res.document_type, res.type, res.low_confidence) == ("mémoire", "memoire", False)
    assert res.probabilite == 0.83 and res.indices[0].mot == "doctorat" and res.modele["sklearn"] == "1.10.0"
    assert res.texte.startswith("UNIVERSITE")
    assert res.indices_par_mot == [("doctorat", "thèse", 0.41), ("master", "mémoire", 0.12)]
    # journal : fichier décrit sans ses octets, réponse sans le texte OCR en double
    assert appel.requete == {"file": {"fichier": "page_de_titre.png", "octets": len(png())}}
    assert "text" not in appel.reponse and appel.reponse["document_type"] == "mémoire"


@respx.mock
def test_client_sans_cle():
    route = respx.post(f"{DOCTYPE_URL}/document-type").respond(json=sim.type_doc())
    classer_type(ClientService("doctype-classifier", DOCTYPE_URL), png(), "p.png")
    assert "X-API-Key" not in route.calls[0].request.headers


# ---------------------------------------------------------------- étape « type »
@respx.mock
def test_these_confiante_puis_extraction(workflow, page):
    routes = simuler()
    d = workflow.executer(dossier(page))
    assert d.etapes["type"].statut == "ok" and d.document.type_document == "these"
    assert routes["type"].call_count == 1 and routes["vlm"].called
    assert d.type_doc.image == page  # première image seulement
    assert any(e.etape == "type" and e.type == "decision" and isinstance(e.detail, dict)
               and e.detail.get("resultat") == "poursuite" for e in d.journal)
    assert d.extraction.prompt.nom == "extraction_these.txt" and d.routage == "terminé"


@respx.mock
def test_memoire_routes_dissertation(workflow, page):
    routes = simuler(extraction=sim.EXTRACTION | {"degree_type": "Mémoire de master recherche 2e année"},
                     type_document=sim.type_doc("mémoire", 0.88))
    d = workflow.executer(dossier(page))
    assert d.document.type_document == "memoire" and d.extraction.prompt.nom == "extraction_memoire.txt"
    assert routes["alma"].calls[0].request.url.path == "/check/dissertation"


@respx.mock
def test_type_incertain_stop_puis_choix(workflow, page):
    routes = simuler(type_document=sim.type_doc("thèse", 0.55))
    d = workflow.executer(dossier(page))
    assert (d.routage, d.etape_arret) == ("à reprendre", "type")
    assert d.motif_arret == "Type de document : type de document incertain (thèse 0.55)"
    assert not routes["vlm"].called  # arrêt avant l'appel au VLM
    assert d.document.type_document is None and d.type_doc.type == "these"  # proposé, pas retenu
    choisir_type(d, "memoire", auteur="catalogueur", commentaire="mémoire de l'EPHE")
    workflow.executer(d)
    assert d.document.type_document == "memoire" and d.type_manuel == "memoire"
    assert routes["type"].call_count == 1  # classifieur non rappelé : choix du catalogueur
    assert routes["vlm"].called and d.extraction.prompt.nom == "extraction_memoire.txt"
    assert any(e.type == "resolution" and e.etape == "type" and e.auteur == "catalogueur" for e in d.journal)
    assert d.journal[-1].etape != "type" and any(
        isinstance(e.detail, dict) and e.detail.get("chemin") == ["choix du catalogueur"] for e in d.journal)
    with pytest.raises(Exception, match="choisir"):
        choisir_type(d, "rapport", auteur="x")


@respx.mock
def test_code_inconnu_jamais_devine(workflow, page):
    rep = sim.type_doc() | {"document_type": "rapport"}
    routes = simuler(type_document=rep)
    d = workflow.executer(dossier(page))
    assert (d.routage, d.etape_arret) == ("à reprendre", "type") and "« rapport »" in d.motif_arret
    assert d.document.type_document is None and not routes["vlm"].called


@respx.mock
def test_low_confidence_absent_sinon(workflow, page):
    rep = {k: v for k, v in sim.type_doc().items() if k != "low_confidence"}
    simuler(type_document=rep)
    d = workflow.executer(dossier(page))
    assert d.etape_arret == "type" and "réponse du classifieur non prévue" in d.motif_arret


@respx.mock
def test_service_absent_ou_desactive(regles, page):
    s = sim.services(regles)
    s.type_document = None
    simuler()
    d = Workflow(s, relances=0).executer(dossier(page))
    assert (d.routage, d.etape_arret) == ("à reprendre", "type") and "doctype-classifier" in d.motif_arret
    s = sim.services(regles)
    s.inactifs = {"type_document"}
    assert Workflow(s, relances=0).executer(dossier(page)).etape_arret == "type"


@respx.mock
def test_panne_et_page_sans_texte(workflow, page):
    respx.post(f"{DOCTYPE_URL}/document-type").respond(500)
    d = workflow.executer(dossier(page))
    assert (d.routage, d.etapes["type"].statut) == ("incident", "service_indisponible")
    respx.post(f"{DOCTYPE_URL}/document-type").respond(422, json={"detail": "no text"})
    d = workflow.executer(dossier(page))
    assert d.etapes["type"].statut == "service_indisponible" and "422" in d.etapes["type"].erreur
    # incident : le catalogueur peut aussi choisir le type
    choisir_type(d, "these", auteur="c")
    simuler()
    assert workflow.executer(d).routage == "terminé"


@respx.mock
def test_type_fourni_etape_sautee(workflow, page):
    routes = simuler()
    d = workflow.executer(dossier(page, "memoire"))
    assert d.etapes["type"].statut == "ignoree" and d.etapes["type"].motif == "type fourni : memoire"
    assert not routes["type"].called and d.document.type_document == "memoire"


def test_dossier_anterieur_au_16_12(page):
    """Dossier enregistré avant l'étape type : type venu du dossier TH / MM, gardé."""
    ancien = Dossier(id="d0", document=Document(id="TH/TH-01", type_document="these", images=[page]))
    brut = json.loads(ancien.model_dump_json())
    del brut["document"]["type_fourni"], brut["etapes"]["type"]
    d = Dossier.model_validate(brut)
    assert d.document.type_fourni and d.etapes["type"].statut == "ignoree"
    assert Document(id="x", type_document=None).type_fourni is False


# ---------------------------------------------------------------- application et interface
@respx.mock
def test_lot_mixte_et_filtre(app, page):
    simuler(type_document=sim.type_par_fichier({"memoire.png": "mémoire"}))
    m = page.replace("page_de_titre.png", "memoire.png")
    open(m, "wb").write(png())
    lot = app.creer_lot(EntreeLot(documents=[[page], [m], [page]]))
    r = app.vue_lot(lot.id)
    assert r.indicateurs.par_type == {"these": 2, "memoire": 1}
    assert r.indicateurs.libelle_types == "2 thèse(s) · 1 mémoire(s)"
    assert [x.lot.id for x in app.vue_lots(type_document="memoire").lots] == [lot.id]
    assert lot.parametres["type_document"] is None
    # type fourni pour tout le lot (API, CLI) : classifieur non appelé
    lot2 = app.creer_lot(EntreeLot(type_document="memoire", documents=[[page]]))
    (l2,) = app.store.lignes_du_lot(lot2.id)
    assert app.store.dossier(l2.id).document.type_fourni


@respx.mock
def test_pages_et_resolution(client, app):
    simuler(type_document=sim.type_doc("thèse", 0.52))
    dossier_id = _televerser(client).headers["location"].rsplit("/", 1)[1]
    page = html.unescape(client.get(f"/dossiers/{dossier_id}").text)
    assert "Type de document à choisir" in page and "type de document incertain (thèse 0.52)" in page
    assert "(proposé : thèse, à confirmer)" in page and "type à déterminer" in page
    assert "incertain" in page and "doctorat → thèse" in page and "Texte lu par l'OCR" in page
    r = client.post(f"/dossiers/{dossier_id}/type", data={"valeur": "these", "auteur": "Catalogueur A"})
    assert r.status_code == 303
    d = app.store.dossier(dossier_id)
    assert d.type_manuel == "these" and d.routage == "terminé"
    page = html.unescape(client.get(f"/dossiers/{dossier_id}").text)
    assert "choisi par un catalogueur" in page and "Corriger le type" in page
    # API : correction (mémoire), tout reprend
    v = client.post(f"/api/v1/dossiers/{dossier_id}/resolutions/type",
                    json={"auteur": "Catalogueur A", "type_document": "memoire"}).json()
    assert v["dossier"]["document"]["type_document"] == "memoire"


def test_banc_d_essai_et_formulaire(client, app):
    p = app.essayer_pipeline({"type": "these", "ephe": "oui", "type.low_confidence": "true"})
    assert [e.etape for e in p.etapes] == ["type"] and p.issue == "à reprendre"
    p = app.essayer_pipeline({"type": "these", "ephe": "oui", "alma.status": "academic_record_found"})
    assert [e.etape for e in p.etapes] == ["alma"]  # type saisi : type fourni, étape non évaluée
    formulaire = client.get("/traiter").text
    assert 'name="type_document"' not in formulaire and "page de titre" in formulaire
    admin = client.get("/admin").text
    assert "doctype-classifier" in admin and 'name="url.type_document"' in admin


def _vieillir(app, dossier_id):
    """Réécrit le dossier en base tel qu'il était enregistré avant le 16/12 (ni étape type,
    ni type_fourni, ordre d'exécution sans « type »)."""
    import sqlite3

    db = sqlite3.connect(app.store.chemin)
    (donnees,) = db.execute("SELECT donnees FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    d = json.loads(donnees)
    del d["document"]["type_fourni"], d["etapes"]["type"]
    d.pop("type_doc", None), d.pop("type_manuel", None)
    d["ordre"] = [e for e in d["ordre"] if e != "type"]
    d["journal"] = [e for e in d["journal"] if e["etape"] != "type"]
    db.execute("UPDATE dossiers SET donnees = ? WHERE id = ?", (json.dumps(d), dossier_id))
    db.commit()


@respx.mock
def test_dossier_anterieur_s_ouvre_et_se_relance(client, app, page):
    """Mise à jour du 16/12 sur le VPS : les dossiers déjà traités renvoyaient une erreur 500
    (ordre d'exécution noté sans l'étape type)."""
    routes = simuler()
    lot = app.creer_lot(EntreeLot(type_document="memoire", documents=[[page]]))
    (ligne,) = app.store.lignes_du_lot(lot.id)
    _vieillir(app, ligne.id)
    d = app.store.dossier(ligne.id)
    assert d.ordre[0] == "type" and d.etapes["type"].statut == "ignoree"
    for url in (f"/dossiers/{ligne.id}", f"/dossiers/{ligne.id}/apercu", f"/lots/{lot.id}"):
        assert client.get(url).status_code == 200, url
    assert "antérieur au 16/12" in html.unescape(client.get(f"/dossiers/{ligne.id}").text)
    app.relancer(ligne.id)
    d = app.store.dossier(ligne.id)
    assert d.document.type_document == "memoire" and not routes["type"].called and d.routage == "terminé"
