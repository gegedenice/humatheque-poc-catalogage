"""Aide au choix des PPN IdRef (décision du 30/11) : notice d'autorité (200, 103, 340)
lue dans l'export UNIMARC/XML d'IdRef, mise en cache, affichée sous chaque PPN proposé."""

import html

import httpx
import respx

from test_web import app, client  # noqa: F401  (fixtures)

from humatheque.services.idref_notice import analyser, lire

XML = """<?xml version="1.0" encoding="UTF-8"?>
<record xmlns="http://www.loc.gov/MARC21/slim">
  <leader>     cx  a22     3  45  </leader>
  <controlfield tag="001">026940345</controlfield>
  <datafield tag="103" ind1=" " ind2=" "><subfield code="a">19520412</subfield><subfield code="b">20200101</subfield></datafield>
  <datafield tag="200" ind1=" " ind2="1"><subfield code="a">Jorland</subfield><subfield code="b">Gérard</subfield><subfield code="f">1952-2020</subfield></datafield>
  <datafield tag="340" ind1=" " ind2=" "><subfield code="a">Historien des sciences. Directeur de recherche au CNRS</subfield></datafield>
  <datafield tag="340" ind1=" " ind2=" "><subfield code="a">Directeur d'études à l'EHESS</subfield></datafield>
  <datafield tag="810" ind1=" " ind2=" "><subfield code="a">La raison du vivant / G. Jorland, 1992</subfield><subfield code="b">p. de t. (Gérard Jorland)</subfield></datafield>
  <datafield tag="810" ind1=" " ind2=" "><subfield code="a">BN Cat. gén. 1960-1969</subfield></datafield>
</record>"""


def test_analyser_notice():
    n = analyser("026940345", XML)
    assert n.forme == "Jorland, Gérard (1952-2020)" and n.dates == "1952-2020"
    assert n.notes == ["Historien des sciences. Directeur de recherche au CNRS", "Directeur d'études à l'EHESS"]
    assert n.sources == ["La raison du vivant / G. Jorland, 1992 : p. de t. (Gérard Jorland)", "BN Cat. gén. 1960-1969"]


@respx.mock
def test_lire_erreurs():
    respx.get("https://idref.test/02694034X.xml").respond(404)
    assert "indisponible" in lire("02694034X", "https://idref.test/{ppn}.xml").erreur
    assert lire("abc", "https://idref.test/{ppn}.xml").erreur == "PPN invalide"


@respx.mock
def test_fragment_et_cache(tmp_path):
    from fastapi.testclient import TestClient

    from humatheque.application import Application, ExecuteurSynchrone
    from humatheque.config import Reglages
    from humatheque.store import Store
    from humatheque.web import create_app
    import shutil
    from conftest import RACINE

    shutil.copytree(RACINE / "projets" / "theses-memoires" / "regles", tmp_path / "projets" / "theses-memoires" / "regles", ignore=shutil.ignore_patterns("archives"))
    r = Reglages(_env_file=None).model_copy(update={"racine": tmp_path, "idref_notice_url": "https://idref.test/{ppn}.xml"})
    app = Application(store=Store(tmp_path / "t.db"), reglages=r, executeur=ExecuteurSynchrone(), depot=None)
    route = respx.get("https://idref.test/026940345.xml").respond(200, content=XML.encode())
    c = TestClient(create_app(app))
    texte = html.unescape(c.get("/idref/026940345").text)
    assert "Jorland, Gérard" in texte and "Historien des sciences" in texte and "Sources (810)" in texte
    c.get("/idref/026940345")
    assert route.call_count == 1  # cache


@respx.mock
def test_aide_au_choix_dans_le_bilan(client):  # noqa: F811
    """Les PPN IdRef à reprendre chargent leur notice à l'affichage."""
    import services_simules as sim
    from services_simules import simuler
    from test_web import _televerser

    simuler(idref_statut="low_confidence")
    page = client.get(_televerser(client).headers["location"]).text
    assert 'hx-get="/idref/026940345"' in page and 'hx-trigger="revealed"' in page
