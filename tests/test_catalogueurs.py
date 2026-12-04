"""Catalogueurs et assignation des documents à reprendre (décision du 01/12) ou à valider (04/12) :
liste nom + adresse dans l'administration, sélecteur « Catalogueur », assignation
depuis le lot ou le dossier, page « Mes documents », lien mailto (aucun envoi)."""

import html
from urllib.parse import unquote

import pytest
import respx

import services_simules as sim
from humatheque.application import ActionImpossible
from services_simules import simuler
from test_web import _televerser, app, client  # noqa: F401  (fixtures)

EQUIPE = [{"nom": "Camille Durand", "email": "camille@exemple.fr"}, {"nom": "Alex Martin", "email": "alex@exemple.fr"}]


def test_liste_des_catalogueurs(client, app):
    with pytest.raises(ActionImpossible, match="adresse"):
        app.enregistrer_catalogueurs([{"nom": "X", "email": "pas-une-adresse"}], "admin")
    with pytest.raises(ActionImpossible, match="double"):
        app.enregistrer_catalogueurs(EQUIPE + [{"nom": "camille durand", "email": "c2@exemple.fr"}], "admin")
    # sans liste : saisie libre ; avec liste : menu déroulant
    assert '<select' not in client.get("/admin").text.split('id="catalogueurs"')[1].split("</form>")[0]
    r = client.post("/admin/catalogueurs", data={"c.0.nom": "Camille Durand", "c.0.email": "camille@exemple.fr",
                                                 "c.1.nom": "Alex Martin", "c.1.email": "alex@exemple.fr",
                                                 "c.2.nom": "", "c.2.email": "", "auteur": "admin"})
    assert r.status_code == 303 and [c.nom for c in app.catalogueurs()] == ["Alex Martin", "Camille Durand"]
    page = html.unescape(client.get("/admin").text)
    assert '<option value="Camille Durand"' in page and 'name="auteur"' in page
    client.post("/admin/catalogueurs", data={"c.0.nom": "Alex Martin", "c.0.email": "alex@exemple.fr",
                                             "c.0.retirer": "1", "c.1.nom": "Camille Durand",
                                             "c.1.email": "camille@exemple.fr", "auteur": "admin"})
    assert [c.nom for c in app.catalogueurs()] == ["Camille Durand"]


@respx.mock
def test_assigner_depuis_le_lot_et_prevenir(client, app):
    app.enregistrer_catalogueurs(EQUIPE, "admin")
    simuler(alma=sim.alma("off_profile_match_only", ppn="111111111"))
    lot = _televerser(client, n=2).headers["location"]
    lot_id = lot.rsplit("/", 1)[1]
    ids = [l.dossier_id for l in app.vue_lot(lot_id).file]
    page = html.unescape(client.get(lot).text)
    assert 'id="form-assigner"' in page and page.count('name="dossiers"') == 2
    # retour du 04/12 : titre cliquable, action dans la colonne Issue, plus de colonne Action
    assert page.count(f'href="/dossiers/{ids[0]}"') == 2 and 'class="sr-only">Action' not in page
    # la sélection reste en place quel que soit le filtre (ici aucune ligne affichée)
    filtre = html.unescape(client.get(f"{lot}/documents", params={"filtre": "creees"}).text)
    assert 'id="form-assigner"' in filtre and "Tout cocher" in filtre and 'name="dossiers"' not in filtre
    r = client.post(f"{lot}/assigner", data={"dossiers": ids[:1], "a": "Camille Durand", "auteur": "Alex Martin",
                                             "retour": f"/lots/{lot_id}?filtre=a_reprendre"})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/lots/{lot_id}?filtre=a_reprendre&prevenir=")
    page = html.unescape(client.get(r.headers["location"]).text)
    assert "assigné(s) à <strong>Camille Durand</strong>" in page and "mailto:camille@exemple.fr?subject=" in page
    corps = unquote(page.split("mailto:")[1].split('"')[0])
    assert f"/dossiers/{ids[0]}" in corps and "Bonjour Camille Durand" in corps
    # filtre par catalogueur, journal, page « Mes documents »
    assert [l.dossier_id for l in app.vue_lot(lot_id, assigne="Camille Durand").file] == ids[:1]
    d = app.vue_dossier(ids[0]).dossier
    assert d.assignation.a == "Camille Durand" and d.assignation.par == "Alex Martin"
    assert any(e.type == "assignation" and e.auteur == "Alex Martin" for e in d.journal)
    mes = html.unescape(client.get("/mes-documents", params={"catalogueur": "Camille Durand"}).text)
    assert f"/dossiers/{ids[0]}" in mes and f"/dossiers/{ids[1]}" not in mes
    with pytest.raises(ActionImpossible, match="inconnu"):
        app.assigner(ids, "Inconnu", "Alex Martin")


@respx.mock
def test_assigner_depuis_le_dossier(client, app):
    app.enregistrer_catalogueurs(EQUIPE, "admin")
    simuler(alma=sim.alma("off_profile_match_only", ppn="111111111"))
    dossier = _televerser(client).headers["location"]
    page = html.unescape(client.get(dossier).text)
    assert "Non assigné." in page and 'action="' + dossier + '/assigner"' in page
    client.post(f"{dossier}/assigner", data={"a": "Alex Martin", "auteur": "Camille Durand"})
    page = html.unescape(client.get(dossier).text)
    assert "Assigné à <strong>Alex Martin</strong>" in page and "mailto:alex@exemple.fr" in page
    client.post(f"{dossier}/assigner", data={"a": "", "auteur": "Camille Durand"})
    assert app.vue_dossier(dossier.rsplit("/", 1)[1]).dossier.assignation is None


@respx.mock
def test_notice_a_valider_assignable_puis_reglee(client, app):
    """Décision du 04/12 : une notice créée non validée s'assigne ; validée, le document est
    réglé : il sort de « Mes documents » et ne s'assigne plus."""
    app.enregistrer_catalogueurs(EQUIPE, "admin")
    simuler()
    dossier = _televerser(client).headers["location"].rsplit("/", 1)[1]
    v = app.vue_dossier(dossier)
    lot = f"/lots/{v.lot_id}"
    assert v.dossier.routage == "terminé" and v.a_faire == "a_valider"
    assert 'action="/dossiers/' + dossier + '/assigner"' in html.unescape(client.get(f"/dossiers/{dossier}").text)
    assert 'name="dossiers"' in html.unescape(client.get(lot).text)  # case dans la liste du lot
    assert app.assigner([dossier], "Alex Martin", "Camille Durand") == 1
    page = html.unescape(client.get("/mes-documents", params={"catalogueur": "Alex Martin"}).text)
    assert "Notice à valider" in page and ">Valider</a>" in page
    assert [(r.a_faire, r.assigne) for r in app.rechercher("democratie")] == [("a_valider", "Alex Martin")]
    app.valider_notice(dossier, "Alex Martin")
    assert app.vue_dossier(dossier).a_faire is None and app.documents_assignes("Alex Martin") == []
    assert app.assigner([dossier], "Camille Durand", "Alex Martin") == 0


def test_catalogueur_courant_en_tete(client, app):
    app.enregistrer_catalogueurs(EQUIPE, "admin")
    page = html.unescape(client.get("/lots").text)
    assert 'action="/catalogueur"' in page and "Qui êtes-vous ?" in page
    r = client.post("/catalogueur", data={"auteur": "Alex Martin", "retour": "/lots?etat=termines"})
    assert r.status_code == 303 and r.headers["location"] == "/lots?etat=termines"
    client.cookies.set("catalogueur", "Alex Martin")
    page = html.unescape(client.get("/lots").text)
    assert '<option value="Alex Martin" selected>' in page and ">AM<" in page
    assert client.post("/catalogueur", data={"auteur": "Intrus"}).status_code == 422
    assert client.post("/catalogueur", data={"auteur": "Alex", "retour": "//ailleurs"}).status_code == 422
    assert client.post("/catalogueur", data={"auteur": "", "retour": "//ailleurs.fr"}).headers["location"] == "/"
