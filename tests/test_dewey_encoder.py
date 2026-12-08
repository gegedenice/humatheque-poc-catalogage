"""Services déclarés et dewey-encoder (décision du 08/12) : profil d'appel, passage de
dewey-classifier à dewey-encoder sans modifier le code, rétrocompatibilité."""

import html
import json

import httpx
import pytest
import respx

import services_simules as sim
from humatheque.application import ActionImpossible
from humatheque.services import ClientService
from humatheque.services.dewey import NO_DISCIPLINE, champs_dewey, classer, seuil_hybride
from humatheque.workflow import Workflow, services_depuis_reglages
from services_simules import simuler
from test_web import _televerser, app, client  # noqa: F401  (fixtures)

ENCODER = "https://dewey-encoder.test"
AUTEUR = "Camille"


def _corps(route):
    return json.loads(route.calls.last.request.content)


# ---------------------------------------------------------------- client
@respx.mock
def test_profil_champs_dewey_encoder():
    route = respx.post(f"{ENCODER}/classify").respond(json=sim.fixture("dewey_encoder"))
    m = {"title": "La question de l'hygiène", "subtitle": "les enjeux médicaux", "discipline": "Histoire"}
    res, appel = classer(ClientService("dewey-encoder", ENCODER), m, None, {"method": "knn"}, "dewey_encoder")
    corps = _corps(route)
    assert corps["text"] == {"discipline": "Histoire", "title": "La question de l'hygiène : les enjeux médicaux",
                             "abstract": None}
    assert corps["method"] == "knn" and corps["top_k"] == 5
    assert (res.statut, res.code, res.score) == ("au_dessus_seuil", "900", 1.0)
    assert (res.service, res.methode, res.ood, res.valeur_ood) == ("dewey-encoder", "knn", True, "true")
    assert res.similarite_max == 0.8452 and len(res.voisins) == 10 and res.voisins[0].rang == 351161
    assert "FAISS" in res.modele


@respx.mock
def test_methode_hybrid_du_service():
    """Mode hybrid fait par dewey-encoder : `decided_by` et HYBRID_MIN_SCORE (lu dans `model`)."""
    route = respx.post(f"{ENCODER}/classify").respond(json={
        "method": "hybrid", "model": "Geraldine/dewey-classifier-lfm2-5-encoder-350m head, FAISS k-NN (k=10) below 0.5",
        "results": [{"classes": [{"dewey": "900", "label": "Histoire", "score": 0.6}], "ood": False,
                     "max_centroid_sim": 0.9, "decided_by": "knn",
                     "neighbors": [{"dewey": "900", "score": 0.93, "row_index": 1}]}]})
    res, appel = classer(ClientService("dewey-encoder", ENCODER), {"title": "T"}, None, {"method": "hybrid"},
                         "dewey_encoder")
    assert _corps(route)["method"] == "hybrid" and set(_corps(route)) == {"text", "classification_type", "top_k",
                                                                          "threshold", "method"}
    assert (res.code, res.methode, res.decide_par, res.seuil_hybride, len(res.voisins)) == ("900", "hybrid", "knn", 0.5, 1)
    assert seuil_hybride("modèle sans seuil") is None


def test_discipline_absente_et_resume():
    assert champs_dewey({"title": "T"}) == {"discipline": NO_DISCIPLINE, "title": "T", "abstract": None}
    assert champs_dewey({"title": "T", "discipline": " ", "abstract": "Résumé."})["abstract"] == "Résumé."


@respx.mock
def test_dewey_classifier_inchange():
    """Rétrocompatibilité : profil historique, texte en chaîne, pas d'ood."""
    route = respx.post(f"{sim.DEWEY_URL}/classify").respond(json=sim.dewey())
    res, _ = classer(ClientService("dewey-classifier", sim.DEWEY_URL),
                     {"title": "Titre", "subtitle": "Sous-titre", "discipline": "Histoire"}, None)
    corps = _corps(route)
    assert corps["text"] == "Titre Sous-titre Histoire" and corps["method"] == "albert"
    assert res.ood is None and res.valeur_ood == "absent" and res.voisins == []


def test_ancien_dossier_lisible():
    from humatheque.services.dewey import ResultatDewey

    r = ResultatDewey.model_validate({"statut": "au_dessus_seuil", "code": "900", "classes": []})
    assert r.service is None and r.valeur_ood == "absent"


# ---------------------------------------------------------------- services déclarés
def test_ajouter_choisir_et_retirer_un_service(app):
    noms = {s["nom"] for s in app.services_declares()}
    assert {"alma-checker", "sudoc-checker", "idref-linker", "dewey-classifier"} <= noms
    with pytest.raises(ActionImpossible, match="_API_KEY"):  # jamais un autre secret de .env
        app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER, "MINIO_SECRET_KEY", None, AUTEUR)
    with pytest.raises(ActionImpossible, match="profil"):
        app.ajouter_service("dewey-encoder", "inconnu", ENCODER, "", None, AUTEUR)
    app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER + "/", "DEWEY_ENCODER_API_KEY", 0.3, AUTEUR)
    with pytest.raises(ActionImpossible, match="existe déjà"):
        app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER, "", None, AUTEUR)
    assert (app.reglages.racine / "data" / "services.json").is_file()
    sp = app.services_projet()
    assert sp["dewey"]["service"] == "dewey-classifier" and sp["dewey"]["possibles"] == ["dewey-classifier", "dewey-encoder"]
    assert sp["alma"]["possibles"] == ["alma-checker"]
    # un service d'un autre type est refusé pour une étape
    with pytest.raises(ActionImpossible, match="autre type"):
        app.enregistrer_services_projet({**_valeurs(app), "alma": {"actif": True, "service": "dewey-encoder"}}, AUTEUR)
    app.enregistrer_services_projet({**_valeurs(app), "dewey": {"actif": True, "service": "dewey-encoder"}}, AUTEUR)
    assert app.services_projet()["dewey"]["url_effective"] == ENCODER and app.config_dewey() == "dewey_encoder"
    with pytest.raises(ActionImpossible, match="utilisé"):
        app.retirer_service("dewey-encoder")
    with pytest.raises(ActionImpossible, match="livré"):
        app.retirer_service("dewey-classifier")
    app.enregistrer_services_projet({**_valeurs(app), "dewey": {"actif": True, "service": "dewey-classifier"}}, AUTEUR)
    app.retirer_service("dewey-encoder")
    assert "dewey-encoder" not in {s["nom"] for s in app.services_declares()}


def _valeurs(app):
    return {c: {"actif": v["actif"], "url": v["url"], "service": v["service"]} for c, v in app.services_projet().items()}


def _passer_a_l_encoder(app, seuil=None):
    app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER, "", seuil, AUTEUR)
    valeurs = _valeurs(app)
    for c in ("alma", "sudoc", "idref"):  # .env vide en test : adresses propres au projet
        valeurs[c]["url"] = f"https://{c}.test"
    app.enregistrer_services_projet({**valeurs, "dewey": {"actif": True, "service": "dewey-encoder"}}, AUTEUR)


def test_reglages_suivent_le_service_choisi(app):
    """La méthode réglable par lot est celle du profil choisi ; un ancien choix (albert)
    devenu invalide est ignoré, jamais envoyé."""
    dewey = next(r for r in app.reglables() if r.service == "dewey")
    assert (dewey.defaut, dewey.choix) == ("albert", ["albert", "local"])
    _passer_a_l_encoder(app)
    dewey = next(r for r in app.reglables() if r.service == "dewey")
    assert (dewey.defaut, dewey.choix) == ("knn", ["knn", "head", "hybrid"])
    assert app.valider_reglages({"dewey": {"method": "hybrid"}}) == {"dewey": {"method": "hybrid"}}
    assert app.valider_reglages({"dewey": {"method": "head"}}) == {"dewey": {"method": "head"}}
    with pytest.raises(ActionImpossible, match="hors de"):
        app.valider_reglages({"dewey": {"method": "albert"}})
    s = services_depuis_reglages(app.regles, "albert", app.config_services_projet(), app.reglages)
    assert (s.dewey.nom, s.dewey.base_url, s.config_dewey, s.seuil_dewey) == ("dewey-encoder", ENCODER, "dewey_encoder", None)
    s.reglages_lot = {"dewey": {"method": "albert"}}  # lot créé avant le passage
    assert s.parametres("dewey")["method"] == "knn"


@respx.mock
def test_pipeline_avec_dewey_encoder(app):
    """Bout en bout : le projet passe à dewey-encoder, le document est classé par lui ;
    la variable `ood` est lue par l'étape dewey (règle par défaut : poursuite)."""
    _passer_a_l_encoder(app, seuil=0.5)

    def fabrique(regles, fournisseur):
        reels = services_depuis_reglages(regles, "albert", app.config_services_projet(), app.reglages)
        s = sim.services(regles, fournisseur)
        s.dewey, s.config_dewey, s.seuil_dewey = reels.dewey, reels.config_dewey, reels.seuil_dewey
        return s

    app.fabrique = fabrique
    simuler()
    route = respx.post(f"{ENCODER}/classify").respond(json=sim.fixture("dewey_encoder"))
    from test_web import _televerser as televerser
    from fastapi.testclient import TestClient
    from humatheque.web import create_app

    c = TestClient(create_app(app), follow_redirects=False)
    televerser(c)
    (lot,) = app.store.lots(5)
    (ligne,) = app.store.lignes_du_lot(lot.id)
    d = app.vue_dossier(ligne.id).dossier
    assert route.called and _corps(route)["text"]["discipline"] == sim.EXTRACTION["discipline"]
    assert (d.dewey.service, d.dewey.code, d.dewey.ood) == ("dewey-encoder", "900", True)
    decision = next(e.detail for e in d.journal if e.type == "decision" and e.detail.get("etape") == "dewey")
    assert decision["valeurs"]["ood"] == "true" and decision["resultat"] == "poursuite"
    page = html.unescape(c.get(f"/dossiers/{ligne.id}").text)
    assert "hors distribution" in page and "10 thèse(s) voisine(s)" in page and "FAISS k-NN" in page


# ---------------------------------------------------------------- administration (web)
@respx.mock
def test_admin_services_declares(client, app):
    page = html.unescape(client.get("/admin").text)
    assert "Services déclarés" in page and "Ajouter un service" in page and "dewey-encoder (modèle affiné)" in page
    respx.get(f"{ENCODER}/health").respond(json={"ok": True, "knn": True})
    respx.get(f"{ENCODER}/openapi.json").respond(json={"info": {"title": "Humatheque Dewey Classifier API"},
                                                       "paths": {"/classify": {}, "/health": {}}})
    r = html.unescape(client.post("/admin/services/tester", data={"url": ENCODER}).text)
    assert "✓" in r and "Humatheque Dewey Classifier API" in r and "/classify" in r
    r = client.post("/admin/services", data={"nom": "dewey-encoder", "profil": "dewey-encoder", "url": ENCODER,
                                             "cle_env": "", "seuil": "", "auteur": AUTEUR})
    assert r.status_code == 303
    r = client.post("/admin/services-projet", data={
        "auteur": AUTEUR, **{f"actif.{c}": "1" for c in ("alma", "sudoc", "idref", "dewey")},
        **{f"service.{c}": v["service"] for c, v in app.services_projet().items()}, "service.dewey": "dewey-encoder"})
    assert r.status_code == 303 and app.services_projet()["dewey"]["service"] == "dewey-encoder"
    page = html.unescape(client.get("/admin").text)
    assert 'value="dewey-encoder" selected' in page and "Dewey (dewey-encoder)" in page
    r = client.post("/admin/services/retirer", data={"nom": "dewey-encoder"})
    assert r.status_code in (400, 409, 422) or "utilisé" in html.unescape(r.text)


def test_api_services(client, app):
    r = client.post("/api/v1/admin/services", json={"nom": "dewey-encoder", "profil": "dewey-encoder",
                                                    "url": ENCODER, "auteur": AUTEUR, "seuil": 0.4})
    assert r.status_code == 200 and r.json()["seuil"] == 0.4
    projet = client.get("/api/v1/admin/services").json()["projet"]
    choix = {c: {"actif": True, "url": "", "service": v["service"]} for c, v in projet.items()}
    choix["dewey"]["service"] = "dewey-encoder"
    r = client.put("/api/v1/admin/services-projet", json={"services": choix, "auteur": AUTEUR})
    assert r.status_code == 200 and r.json()["dewey"]["service"] == "dewey-encoder"
    assert client.delete("/api/v1/admin/services/dewey-encoder").status_code >= 400  # utilisé


def test_modifier_un_service_ajoute(app, monkeypatch):
    """Variable de clé oubliée à l'ajout : le service se modifie, le nom reste ;
    profil d'une autre étape et service livré refusés."""
    from humatheque.services import catalogue

    app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER, "", None, AUTEUR)
    s = app.modifier_service("dewey-encoder", "dewey-encoder", ENCODER + "/", "DEWEY_ENCODER_API_KEY", 0.3, "Alex")
    assert (s.cle_env, s.seuil, s.url, s.modifie_par, s.ajoute_par) == \
        ("DEWEY_ENCODER_API_KEY", 0.3, ENCODER, "Alex", AUTEUR)
    monkeypatch.setenv("DEWEY_ENCODER_API_KEY", "cle-factice")
    assert catalogue.resoudre(app.reglages, "dewey-encoder").cle == "cle-factice"
    app.modifier_service("dewey-encoder", "dewey-classifier", ENCODER, "", None, AUTEUR)  # même étape : permis
    with pytest.raises(ActionImpossible, match="même étape"):
        app.modifier_service("dewey-encoder", "sudoc-checker", ENCODER, "", None, AUTEUR)
    with pytest.raises(ActionImpossible, match="_API_KEY"):
        app.modifier_service("dewey-encoder", "dewey-encoder", ENCODER, "S3_SECRET_KEY", None, AUTEUR)


def test_modifier_un_service_livre(app, monkeypatch):
    """Service livré : les valeurs saisies priment sur .env (seuls les écarts sont
    enregistrés) ; « Rétablir .env » les efface."""
    from humatheque.services import catalogue

    monkeypatch.setenv("AUTRE_API_KEY", "cle-factice-2")
    avant = next(s for s in catalogue.catalogue(app.reglages) if s.nom == "dewey-classifier")
    s = app.modifier_service("dewey-classifier", "dewey-classifier", "https://autre.test", "AUTRE_API_KEY", 0.2, AUTEUR)
    assert (s.url, s.cle_env, s.seuil, s.surcharge, s.livre) == ("https://autre.test", "AUTRE_API_KEY", 0.2, True, True)
    r = catalogue.resoudre(app.reglages, "dewey-classifier")
    assert (r.url, r.cle, r.seuil) == ("https://autre.test", "cle-factice-2", 0.2)
    x = next(v for v in app.services_declares() if v["nom"] == "dewey-classifier")
    assert x["surcharge"] and x["cle_configuree"] is True
    with pytest.raises(ActionImpossible):  # un service livré ne se retire pas
        app.retirer_service("dewey-classifier")
    app.retablir_service("dewey-classifier")
    apres = next(s for s in catalogue.catalogue(app.reglages) if s.nom == "dewey-classifier")
    assert apres == avant and not apres.surcharge


def test_cle_lue_comme_l_application(app, monkeypatch):
    """CLASSIFICATION_API_KEY réglée : présente pour dewey-classifier ET pour un service
    ajouté qui la désigne (même lecture que Reglages)."""
    from pydantic import SecretStr

    from humatheque.services import catalogue

    monkeypatch.delenv("CLASSIFICATION_API_KEY", raising=False)
    app.reglages = app.reglages.model_copy(update={"classification_api_key": SecretStr("cle-factice")})
    app.ajouter_service("dewey-encoder", "dewey-encoder", ENCODER, "CLASSIFICATION_API_KEY", None, AUTEUR)
    vus = {v["nom"]: v["cle_configuree"] for v in app.services_declares()}
    assert vus["dewey-encoder"] is True and vus["dewey-classifier"] is True and vus["sudoc-checker"] is None
    assert catalogue.resoudre(app.reglages, "dewey-encoder").cle == "cle-factice"
    app.reglages = app.reglages.model_copy(update={"classification_api_key": SecretStr("")})
    assert {v["nom"]: v["cle_configuree"] for v in app.services_declares()}["dewey-encoder"] is False


def test_modifier_service_web_et_api(client, app):
    client.post("/admin/services", data={"nom": "dewey-encoder", "profil": "dewey-encoder", "url": ENCODER,
                                         "cle_env": "", "seuil": "", "auteur": AUTEUR})
    page = html.unescape(client.get("/admin").text)
    assert 'id="modifier-dewey-encoder"' in page and 'id="modifier-dewey-classifier"' in page
    r = client.post("/admin/services/modifier", data={"nom": "dewey-encoder", "profil": "dewey-encoder", "url": ENCODER,
                                                      "cle_env": "DEWEY_ENCODER_API_KEY", "seuil": "0,4", "auteur": AUTEUR})
    assert r.status_code == 303
    x = next(s for s in app.services_declares() if s["nom"] == "dewey-encoder")
    assert (x["cle_env"], x["seuil"]) == ("DEWEY_ENCODER_API_KEY", 0.4)
    r = client.put("/api/v1/admin/services/dewey-encoder", json={"profil": "dewey-encoder", "url": ENCODER,
                                                                 "auteur": AUTEUR, "cle_env": ""})
    assert r.status_code == 200 and r.json()["cle_env"] == "" and r.json()["seuil"] is None
