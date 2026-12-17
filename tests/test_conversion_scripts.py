"""Scripts de conversion (décision du 03/12) : regles/conversions/*.yaml, transposition
UNIMARC du script Abes AReproTheseOaAa (thèse électronique → reproduction imprimée) et
scripts déduits (originale → reproduction, électronique → originale, reproduction →
originale, microfiche → reproduction, microfiche → originale)."""

import html

import pytest
import respx
from pydantic import ValidationError

import services_simules as sim
from humatheque.conversion import convertir, unimarc_xml_vers_iso
from humatheque.conversion.scripts import appliquer, choisir
from humatheque.regles.modeles import Operation, ScriptConversion
from humatheque.workflow.moteur import zones_du_modele
from contextes import REPRODUCTION_HORS_EPHE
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
    assert choisir(regles.conversions, TO, {"ephe": "oui", "status": "electronic_only"}).id \
        == "these-electronique-vers-originale"


# Les six branches « conversion » des thèses dans pipeline.yaml ont chacune leur script
@pytest.mark.parametrize("notice, faits, script", [
    (TR, {"status": "electronic_only", "ephe": "non"}, "these-electronique-vers-reproduction"),
    (TO, {"status": "electronic_only", "ephe": "oui"}, "these-electronique-vers-originale"),
    (TR, {"status": "duplicate_found", "thesis_state": "printed_original", "ephe": "non"},
     "these-originale-vers-reproduction"),
    (TO, {"status": "duplicate_found", "thesis_state": "printed_reproduction", "ephe": "oui"},
     "these-reproduction-vers-originale"),
    (TR, {"status": "duplicate_found", "thesis_state": "microfiche_reproduction", "ephe": "non"},
     "these-microfiche-vers-reproduction"),
    (TO, {"status": "duplicate_found", "thesis_state": "microfiche_reproduction", "ephe": "oui"},
     "these-microfiche-vers-originale"),
])
def test_un_script_par_branche_de_conversion(regles, notice, faits, script):
    s = choisir(regles.conversions, notice, {"type": "these", **faits})
    assert s is not None and s.id == script and s.notice == notice


REPRO = "\n".join([
    "001 999", "100 0#$a2005", "105 ##$ay   va  00|yy", "181 ##$P01$ctxt", "182 ##$P01$cn", "183 ##$P01$anga",
    "214 #2$aLille$cANRT$d2005", "215 ##$a350 p.$d30 cm", "328 #0$zReproduction de$bThèse$eParis, EPHE$d1998",
    "455 ##$0123456789", "702 #1$aX$4727"])
MICRO = "\n".join([
    "001 888", "105 ##$ay   ma  00|yy", "115 ##$a...", "181 ##$P01$ctxt", "182 ##$P01$ch", "183 ##$P01$ahdz",
    "215 ##$a4 microfiches$d105 x 148 mm", "328 #0$bThèse$eParis, EPHE$d1998", "325 ##$aReproduction ANRT"])


def test_reproduction_vers_originale(regles):
    r = appliquer(regles.conversions["these-reproduction-vers-originale"], REPRO, "999",
                  nnt=lambda: "1998EPHE6000",
                  zones_modele=lambda: ["100 0#$a1998", "214 #1$d1998", "215 ##$a1 volume"])
    lignes = r["texte"].splitlines()
    assert "029 ##$aFR$b1998EPHE6000" in lignes and "105 ##$ay   ma  00|yy" in lignes
    assert "328 #0$bThèse$eParis, EPHE$d1998" in lignes and "701 #1$aX$4727" in lignes
    assert not any(l[:3] in ("001", "455") for l in lignes) and "215 ##$a350 p.$d30 cm" in lignes
    # 100 et 214 viennent du modèle de notice cible ; la 215 réelle de la source est gardée
    assert "100 0#$a1998" in lignes and "214 #1$d1998" in lignes and "214 #2$aLille$cANRT$d2005" not in lignes


def test_microfiche_vers_reproduction_et_originale(regles):
    r = appliquer(regles.conversions["these-microfiche-vers-reproduction"], MICRO, "888")
    lignes = r["texte"].splitlines()
    assert {"182 ##$P01$cn", "183 ##$P01$anga", "455 ##$0888", "105 ##$ay   va  00|yy"} <= set(lignes)
    assert "328 #0$zReproduction de$bThèse$eParis, EPHE$d1998" in lignes
    assert not any(l.startswith(("115 ", "182 ##$P01$ch", "215 ##$a4 microfiches")) for l in lignes)
    assert any("325" in v for v in r["verifications"])
    appele = []
    r = appliquer(regles.conversions["these-microfiche-vers-originale"], MICRO, "888",
                  nnt=lambda: appele.append(1) or "1998EPHE6001")
    lignes = r["texte"].splitlines()
    assert "029 ##$aFR$b1998EPHE6001" in lignes and appele == [1]
    assert "328 #0$bThèse$eParis, EPHE$d1998" in lignes and "105 ##$ay   ma  00|yy" in lignes
    assert "182 ##$P01$cn" in lignes and not any(l.startswith("455 ") for l in lignes)


def test_electronique_vers_originale_sans_nnt(regles):
    """Source sans 029 et NNT non attribuable : zone omise, point à vérifier (jamais inventée)."""
    r = appliquer(regles.conversions["these-electronique-vers-originale"],
                  "001 1\n200 1#$aTitre$bRessource électronique\n856 4#$uhttp://x", "1", nnt=lambda: None,
                  zones_modele=lambda: ["100 0#$a2017", "200 1#$aAutre"])
    lignes = r["texte"].splitlines()
    assert lignes[0].startswith("100 ") and "200 1#$aTitre" in lignes and not any(l[:3] in ("029", "856") for l in lignes)
    assert any(v.startswith("029 : NNT non attribué") for v in r["verifications"])
    # 214 et 215 non produites par le modèle (variable absente) : jamais inventées, signalées
    assert not any(l[:3] in ("214", "215") for l in lignes)
    assert any(v.startswith("215 : non produite par le modèle") for v in r["verifications"])


def test_verbe_modele_et_variables():
    """Décision du 17/12 : zones du modèle cible et {variable: nom}, sans rien inventer."""
    s = _script({"modele": ["100", "215"]}, {"ajouter": "328 #0$bThèse$d{variable: defense_year}"},
                {"ajouter": "541 ##$a{variable: titre_traduit}"})
    appels = []
    r = appliquer(s, "100 0#$a[source]\n215 ##$a350 p.", "1", variables={"defense_year": "2014"},
                  zones_modele=lambda: appels.append(1) or ["100 0#$a2014", "214 #1$d2014"])
    lignes = r["texte"].splitlines()
    assert lignes == ["100 0#$a2014", "215 ##$a350 p.", "328 #0$bThèse$d2014"] and appels == [1]
    assert any(v.startswith("215 : non produite par le modèle") for v in r["verifications"])
    assert any("titre_traduit absente du dossier" in v for v in r["verifications"])
    # Sans dossier (banc d'essai sur un PPN) : modèle non appliqué, signalé
    r = appliquer(s, "100 0#$a[source]", "1")
    assert "100 0#$a[source]" in r["texte"] and any("pas de variables" in v for v in r["verifications"])


def test_script_abes_sur_une_vraie_notice(regles):
    iso = unimarc_xml_vers_iso(sim.notice_xml())
    valeurs = REPRODUCTION_HORS_EPHE | {"defense_year": "2014"}
    n = convertir(iso, TR, regles.conversions["these-electronique-vers-reproduction"], "229969437",
                  variables=valeurs, zones_modele=lambda: zones_du_modele(regles, valeurs, TR))
    lignes = n.texte.splitlines()
    assert not any(l[:3] in ("001", "003", "005", "033", "035", "135", "230", "304", "337", "801", "856", "930", "991")
                   for l in lignes)
    assert "105 ##$ay   va  00|yy" in lignes and "455 ##$0229969437" in lignes and "182 ##$P01$cn" in lignes
    assert "328 #0$zReproduction de$bThèse de doctorat$cHistoire et civilisations$eParis, EHESS$d2017" in lignes
    assert {"100 0#$a2014", "214 #1$d2014", "215 ##$a1 volume"} <= set(lignes) and n.iso.startswith("0")
    assert not any(l.startswith("214 #2") for l in lignes) and not n.a_completer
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
    assert len(ops) == len(d.notice_convertie.journal) >= 7 and ops[0].detail["script"] == d.notice_convertie.script
    # 100, 214, 215 : modèle de notice cible alimenté par les variables du dossier (décision du 17/12)
    lignes = d.notice_convertie.texte.splitlines()
    annee = d.contexte.valeurs["defense_year"]
    assert f"100 0#$a{annee}" in lignes and f"214 #1$d{annee}" in lignes and not d.notice_convertie.a_completer
    page = html.unescape(client.get(dossier).text)
    assert "À faire dans WinIBW" in page and f"214 #1$d{annee}" in page and "Année de diffusion" not in page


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
    r = html.unescape(client.post("/admin/regles/conversions/essai",
                                  data={"script": "these-electronique-vers-reproduction", "dossier": dossier_id}).text)
    assert "215 ##$a1 volume" in r and "214 #1$d" in r
    r = client.post("/admin/regles/conversions/essai", data={"script": "these-originale-vers-reproduction"})
    assert "choisir un dossier" in html.unescape(r.text)
