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
from humatheque.services.dewey import NO_DISCIPLINE, champs_dewey, classer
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
    res, (appel,) = classer(ClientService("dewey-encoder", ENCODER), m, None, {"method": "knn"}, "dewey_encoder")
    corps = _corps(route)
    assert corps["text"] == {"discipline": "Histoire", "title": "La question de l'hygiène : les enjeux médicaux",
                             "abstract": None}
    assert corps["method"] == "knn" and corps["top_k"] == 5 and "seuil_tete" not in corps
    assert (res.statut, res.code, res.score) == ("au_dessus_seuil", "900", 1.0)
    assert (res.service, res.methode, res.ood, res.valeur_ood) == ("dewey-encoder", "knn", True, "true")
    assert res.similarite_max == 0.8452 and len(res.voisins) == 10 and res.voisins[0].rang == 351161
    assert "FAISS" in res.modele


def _reponse(methode: str, code: str, score: float) -> dict:
    return {"method": methode, "model": "m", "results": [{"classes": [{"dewey": code, "label": "L", "score": score}],
                                                          "ood": False, "max_centroid_sim": 0.9}]}


@respx.mock
def test_hybride_tete_sure_un_seul_appel():
    """Mode hybride : tête au-dessus du seuil → ses classes, pas d'appel k-NN."""
    route = respx.post(f"{ENCODER}/classify").respond(json=_reponse("head", "340", 0.92))
    res, appels = classer(ClientService("dewey-encoder", ENCODER), {"title": "T"}, None,
                          {"method": "hybride", "seuil_tete": 0.6}, "dewey_encoder")
    assert route.call_count == 1 and len(appels) == 1
    corps = _corps(route)
    assert corps["method"] == "head" and "seuil_tete" not in corps
    assert (res.code, res.methode, res.repli, res.score_tete, res.seuil_tete) == ("340", "hybride (head)", False, 0.92, 0.6)


@respx.mock
def test_hybride_repli_knn_si_tete_peu_sure():
    """Tête sous le seuil → repli sur le vote k-NN ; les deux appels sont tracés."""
    def repondre(requete):
        methode = json.loads(requete.content)["method"]
        return httpx.Response(200, json=_reponse("head", "340", 0.31) if methode == "head"
                              else _reponse("knn", "900", 0.8))
    route = respx.post(f"{ENCODER}/classify").mock(side_effect=repondre)
    res, appels = classer(ClientService("dewey-encoder", ENCODER), {"title": "T"}, None,
                          {"method": "hybride", "seuil_tete": 0.6}, "dewey_encoder")
    assert [a.requete["method"] for a in appels] == ["head", "knn"] and route.call_count == 2
    assert (res.code, res.score, res.methode, res.repli, res.score_tete) == ("900", 0.8, "hybride (knn)", True, 0.31)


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
    assert not any(r.parametre == "seuil_tete" for r in app.reglables())  # propre à dewey-encoder
    _passer_a_l_encoder(app)
    dewey = next(r for r in app.reglables() if r.service == "dewey")
    assert (dewey.defaut, dewey.choix) == ("knn", ["knn", "head", "hybride"])
    tete = next(r for r in app.reglables() if r.parametre == "seuil_tete")
    assert (tete.defaut, tete.min, tete.max) == (0.5, 0, 1)
    assert app.valider_reglages({"dewey": {"method": "hybride", "seuil_tete": "0,7"}}) == \
        {"dewey": {"method": "hybride", "seuil_tete": 0.7}}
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
    with pytest.raises(ActionImpossible, match="livré"):
        app.modifier_service("dewey-classifier", "dewey-classifier", ENCODER, "", None, AUTEUR)


def test_modifier_service_web_et_api(client, app):
    client.post("/admin/services", data={"nom": "dewey-encoder", "profil": "dewey-encoder", "url": ENCODER,
                                         "cle_env": "", "seuil": "", "auteur": AUTEUR})
    page = html.unescape(client.get("/admin").text)
    assert 'id="modifier-dewey-encoder"' in page and "réglé dans .env" in page
    r = client.post("/admin/services/modifier", data={"nom": "dewey-encoder", "profil": "dewey-encoder", "url": ENCODER,
                                                      "cle_env": "DEWEY_ENCODER_API_KEY", "seuil": "0,4", "auteur": AUTEUR})
    assert r.status_code == 303
    x = next(s for s in app.services_declares() if s["nom"] == "dewey-encoder")
    assert (x["cle_env"], x["seuil"]) == ("DEWEY_ENCODER_API_KEY", 0.4)
    r = client.put("/api/v1/admin/services/dewey-encoder", json={"profil": "dewey-encoder", "url": ENCODER,
                                                                 "auteur": AUTEUR, "cle_env": ""})
    assert r.status_code == 200 and r.json()["cle_env"] == "" and r.json()["seuil"] is None
