"""Scripts de conversion (décision du 03/12) : regles/conversions/*.yaml, transposition
UNIMARC du script Abes AReproTheseOaAa (thèse électronique → reproduction imprimée) et
script déduit (thèse originale imprimée → reproduction)."""

import html

import pytest
import respx
from pydantic import ValidationError

import services_simules as sim
from humatheque.conversion import convertir, unimarc_xml_vers_iso
from humatheque.conversion.scripts import appliquer, choisir
from humatheque.regles.modeles import Operation, ScriptConversion
from services_simules import EXTRACTION, simuler
from test_web import _televerser, app, client  # noqa: F401  (fixtures)

TO, TR = "these-originale-imprimee", "these-reproduction-imprimee"
SOURCE = "\n".join([
    "001 123", "105 ##$ay   ma  00|yy", "328 #0$bThèse$d2017",
    "606 ##$3027248135$aSanté$3027253139$jThèses et écrits académiques$2rameau",
    "702 #1$aX$4727", "930 ##$5exemplaire", "200 1#$aTitre$bRessource électronique"])


def _script(*ops, **k):
    return ScriptConversion.model_validate({"id": "t", "notice": TR, "operations": list(ops), **k})


def test_verbes():
    s = _script({"supprimer": ["001", "9XX"]}, {"ajouter": "100 0#$a{a_completer: Année d'édition}"},
                {"ajouter_si_absente": "105 ##$ax"},
                {"position": {"zone": 105, "positions": "4-7", "de": "m", "par": "v"}},
                {"prefixer": {"zones": ["328"], "texte": "$zReproduction de"}},
                {"retirer_autorite": {"zones": ["606"], "ppn": "027253139"}}, {"renumeroter": {702: 701}},
                {"retirer": {"zone": 200, "texte": "$bRessource électronique"}},
                {"ajouter": "455 ##$0{ppn_source}"}, {"verifier": "215"}, {"a_faire": "456 dans {ppn_source}"})
    r = appliquer(s, SOURCE, "229969437")
    assert r["texte"].splitlines() == [
        "100 0#$a[À COMPLÉTER : Année d'édition]", "105 ##$ay   va  00|yy", "200 1#$aTitre",
        "328 #0$zReproduction de$bThèse$d2017", "455 ##$0229969437",
        "606 ##$3027248135$aSanté$2rameau", "701 #1$aX$4727"]
    assert r["a_completer"] == ["Année d'édition"] and r["verifications"] == ["215"]
    assert r["a_faire"] == ["456 dans 229969437"] and len(r["journal"]) == 8
    assert r["journal"][0]["avant"] == ["001 123", "930 ##$5exemplaire"]


@pytest.mark.parametrize("op, message", [({"inventer": "x"}, "verbe inconnu"), ({"ajouter": "100"}, "ligne"),
                                         ({"remplacer": {"texte": "a"}}, "par"),
                                         ({"supprimer": [], "ajouter": "x"}, "un seul")])
def test_operations_refusees(op, message):
    with pytest.raises(ValidationError, match=message):
        Operation.model_validate(op)


def test_choix_du_script(regles):
    assert choisir(regles.conversions, TR, {"type": "these", "ephe": "non", "status": "electronic_only"}).id \
        == "these-electronique-vers-reproduction"
    assert choisir(regles.conversions, TR, {"ephe": "non", "status": "duplicate_found",
                                            "thesis_state": "printed_original"}).id == "these-originale-vers-reproduction"
    assert choisir(regles.conversions, TO, {"ephe": "oui", "status": "electronic_only"}) is None


def test_script_abes_sur_une_vraie_notice(regles):
    iso = unimarc_xml_vers_iso(sim.notice_xml())
    n = convertir(iso, TR, regles.conversions["these-electronique-vers-reproduction"], "229969437")
    lignes = n.texte.splitlines()
    assert not any(l[:3] in ("001", "003", "005", "033", "035", "135", "230", "304", "337", "801", "856", "930", "991")
                   for l in lignes)
    assert "105 ##$ay   va  00|yy" in lignes and "455 ##$0229969437" in lignes and "182 ##$P01$cn" in lignes
    assert "328 #0$zReproduction de$bThèse de doctorat$cHistoire et civilisations$eParis, EHESS$d2017" in lignes
    assert "100 0#$a[À COMPLÉTER : Année d'édition]" in lignes and n.iso.startswith("0")
    assert len(n.a_completer) == 5 and "conversion_a_completer:Année d'édition" in n.alertes
    assert "456" in n.a_faire[0] and n.script_statut == "validé"


@respx.mock
def test_workflow_et_dossier(client, app):
    """Thèse hors EPHE, Sudoc electronic_only : script appliqué, opérations au journal, Bilan."""
    simuler(extraction=EXTRACTION | {"granting_institution": "Université de Lille"},
            sudoc=sim.sudoc([("229969437", 0.95, "electronic")], "electronic_only"))
    dossier = _televerser(client).headers["location"]
    d = app.vue_dossier(dossier.rsplit("/", 1)[1]).dossier
    assert d.decision.profil_cible == TR and d.notice_convertie.script == "these-electronique-vers-reproduction"
    assert "conversion_non_implementee" not in d.alertes
    ops = [e for e in d.journal if e.type == "transformation" and e.etape == "conversion"]
    assert len(ops) == len(d.notice_convertie.journal) >= 8 and ops[0].detail["script"] == d.notice_convertie.script
    page = html.unescape(client.get(dossier).text)
    assert "À compléter dans la notice (5)" in page and "À faire dans WinIBW" in page and "Année de diffusion" in page


@respx.mock
def test_studio_onglet_et_banc_d_essai(client, app):
    simuler(extraction=EXTRACTION | {"granting_institution": "Université de Lille"},
            sudoc=sim.sudoc([("229969437", 0.95, "electronic")], "electronic_only"))
    dossier_id = _televerser(client).headers["location"].rsplit("/", 1)[1]
    page = html.unescape(client.get("/admin/regles?onglet=conversions").text)
    assert "Thèse électronique → thèse reproduction imprimée" in page and "à valider" in page
    assert "retirer le lien $3027253139" in page and dossier_id in page
    r = html.unescape(client.post("/admin/regles/conversions/essai",
                                  data={"script": "these-originale-vers-reproduction", "dossier": dossier_id}).text)
    assert "Notice convertie" in r and "455 ##$0229969437" in r and "215 : pagination" in r
    r = client.post("/admin/regles/conversions/essai", data={"script": "these-originale-vers-reproduction"})
    assert "choisir un dossier" in html.unescape(r.text)
