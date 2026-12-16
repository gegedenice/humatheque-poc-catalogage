"""NNT des thèses originales imprimées de l'EPHE (décision du 16/12) : registre de
l'instance à partir de 6000, attribution idempotente, zone 029 ‹annee›‹code_etab›‹numero_nnt›."""

import threading

import pytest
import respx

import services_simules as sim
from services_simules import EXTRACTION, simuler
from humatheque.conversion.scripts import appliquer
from humatheque.nnt import RegistreNNT
from humatheque.regles.modeles import ScriptConversion
from humatheque.workflow import Workflow
from humatheque.workflow.modeles import Document, Dossier
from test_web import app, client  # noqa: F401  (fixtures)


@pytest.fixture
def registre(tmp_path):
    return RegistreNNT(tmp_path / "nnt.db")


def test_registre_suite_idempotence_et_annee(registre):
    a = registre.attribuer("D1", "2004", "EPHE", 6000, projet="p", document="TH/1")
    b = registre.attribuer("D2", "2015", "EPHE", 6000)
    assert (a.nnt, b.nnt) == ("2004EPHE6000", "2015EPHE6001")
    # Même dossier : même numéro ; l'année corrigée suit, le numéro ne change pas
    assert registre.attribuer("D1", "2004", "EPHE", 6000).numero == 6000
    c = registre.attribuer("D1", "2005", "EPHE", 6000)
    assert (c.numero, c.nnt, c.modifie_le is not None) == (6000, "2005EPHE6000", True)
    assert registre.attribuer("D3", "2016", "EPHE", 6000).numero == 6002
    assert [x.numero for x in registre.liste()] == [6002, 6001, 6000]
    assert registre.du_dossier("D2").nnt == "2015EPHE6001" and registre.du_dossier("X") is None


def test_registre_sans_doublon_en_parallele(registre):
    """Traitements simultanés (fils du lot, autres projets) : jamais deux fois le même numéro."""
    numeros: list[int] = []

    def attribuer(i):
        numeros.append(registre.attribuer(f"D{i}", "2000", "EPHE", 6000).numero)

    fils = [threading.Thread(target=attribuer, args=(i,)) for i in range(20)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert sorted(numeros) == list(range(6000, 6020))


def _workflow(regles, registre):
    return Workflow(sim.services(regles, registre_nnt=registre), relances=2, delai=0, attendre=lambda s: None)


def _dossier(image, i="d1", type_document="these"):
    return Dossier(id=i, document=Document(id=f"TH/TH-{i}", type_document=type_document, images=[image]))


@pytest.fixture
def image(tmp_path):
    (tmp_path / "p.png").write_bytes(sim.png())
    return str(tmp_path / "p.png")


@respx.mock
def test_workflow_attribue_puis_garde_le_numero(regles, registre, image):
    simuler()
    w = _workflow(regles, registre)
    d1, d2 = w.executer(_dossier(image, "d1")), w.executer(_dossier(image, "d2"))
    assert "029 ##$aFR$b1998EPHE6000" in d1.notice_texte.splitlines()
    assert "029 ##$aFR$b1998EPHE6001" in d2.notice_texte.splitlines()
    (e,) = [e for e in d1.journal if e.type == "nnt"]
    assert e.etape == "generation" and e.detail["nnt"] == "1998EPHE6000" and e.detail["nouveau"]
    # Relance de la génération : même numéro, aucun nouveau
    d1.etapes["generation"].statut = "a_faire"
    w.executer(d1)
    assert d1.nnt.numero == 6000 and len(registre.liste()) == 2


@respx.mock
def test_sans_annee_ni_029_ni_numero(regles, registre, image):
    simuler(extraction=EXTRACTION | {"defense_year": None})
    d = _workflow(regles, registre).executer(_dossier(image))
    assert d.notice is not None and not d.notice.zones_de("029")
    assert "nnt:annee_absente" in d.alertes and registre.liste() == [] and d.nnt is None


@pytest.mark.parametrize("extraction, type_document", [
    (EXTRACTION | {"granting_institution": "Université de Lyon"}, "these"),  # hors EPHE : reproduction
    (EXTRACTION, "memoire"),                                                 # mémoire : pas de 029
])
@respx.mock
def test_pas_de_nnt_hors_these_originale_ephe(regles, registre, image, extraction, type_document):
    simuler(extraction=extraction)
    d = _workflow(regles, registre).executer(_dossier(image, type_document=type_document))
    assert d.notice is not None and not d.notice.zones_de("029")
    assert registre.liste() == [] and d.nnt is None


def _script(*operations):
    return ScriptConversion(id="t", notice="these-originale-imprimee", operations=list(operations))


def test_conversion_nnt_seulement_si_029_absente():
    appels = []

    def nnt():
        appels.append(1)
        return "2004EPHE6000"

    s = _script({"ajouter_si_absente": "029 ##$aFR$b{nnt}"})
    r = appliquer(s, "200 1#$aTitre", "123", nnt)
    assert "029 ##$aFR$b2004EPHE6000" in r["texte"].splitlines() and len(appels) == 1
    # 029 de la notice source (NNT déjà attribué, ex. thèse électronique) : gardée, aucun numéro consommé
    r = appliquer(s, "029 ##$aFR$b2017EPHE0033\n200 1#$aTitre", "123", nnt)
    assert r["texte"].splitlines()[0] == "029 ##$aFR$b2017EPHE0033" and len(appels) == 1
    # Sans NNT (année inconnue) : ligne non ajoutée, point à vérifier
    r = appliquer(s, "200 1#$aTitre", "123", lambda: None)
    assert not r["texte"].startswith("029") and "NNT non attribué" in r["verifications"][0]


def test_api_registre(client, app):
    from humatheque.nnt import RegistreNNT

    RegistreNNT(app.reglages.racine / "data" / "nnt.db").attribuer("D9", "2010", "EPHE", 6000)
    r = client.get("/api/v1/admin/nnt")
    assert r.status_code == 200 and r.json()[0]["nnt"] == "2010EPHE6000"
