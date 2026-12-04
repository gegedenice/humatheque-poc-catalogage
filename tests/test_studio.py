"""Studio de catalogage (SPEC §9.3), onglet « Notice UNIMARC » : modèles de notice
complets (sans socle commun, décision du 04/12) édités par formulaire, dupliqués,
supprimés ; non-régression."""

import html

import pytest
import respx

from humatheque.application import ActionImpossible
from humatheque.regles.modeles import ZoneRegle
import services_simules as sim
from services_simules import simuler
from test_web import _televerser, app, client  # noqa: F401  (fixtures)

AUTEUR = {"auteur": "Camille"}


def _txt(r):
    return html.unescape(r.text)


# ---------------------------------------------------------------- notice UNIMARC
ORIG, MEM = "these-originale-imprimee", "memoire-original-imprime"


def test_un_onglet_par_modele_sans_socle(client):
    page = _txt(client.get("/admin/regles?onglet=notice"))
    assert "Socle" not in page and "socle" not in page
    assert "Thèse originale imprimée" in page and "Mémoire original imprimé" in page
    assert "Note de thèse" in page and "Rendu des autorités" in page and "Dupliquer ce modèle" in page
    assert "Aperçu de la notice" in page and "Choisi par" in page
    memoire = _txt(client.get(f"/admin/regles?onglet=notice&modele={MEM}"))
    assert f'name="source" value="{MEM}"' in memoire


def test_editeur_de_zone_et_brouillon(client):
    r = _txt(client.get("/admin/regles/notice/zone", params={"modele": ORIG, "id": "328"}))
    assert "Diplôme" in r and "Utiliser une valeur de repli" in r and 'value="19.."' in r
    assert "Aperçu sur l'exemple" in r and "Thèse de doctorat" in r and "ne touche que ce modèle" in r
    # brouillon : ajout d'une sous-zone, rien n'est écrit
    donnees = {"modele": ORIG, "ancien_id": "328", "id": "328", "zone": "328",
               "indicateurs": "#0", "libelle": "Note de thèse", "actif": "1", "action": "ajouter_sz",
               "sz-0-code": "b", "sz-0-genre": "variable", "sz-0-variable": "diplome", "sz-0-si_absente": "omettre"}
    r = _txt(client.post("/admin/regles/notice/zone/brouillon", data=donnees))
    assert r.count('name="sz-1-code"') == 1 and "Valeur fixe" in r


def _formulaire_328(**changements):
    d = {"modele": ORIG, "ancien_id": "328", "id": "328", "zone": "328", "indicateurs": "#0",
         "libelle": "Note de thèse", "priorite": "1", "a_valider": "1", "actif": "1",
         "sz-0-code": "b", "sz-0-genre": "variable", "sz-0-variable": "diplome", "sz-0-si_absente": "omettre",
         "sz-1-code": "c", "sz-1-genre": "variable", "sz-1-variable": "discipline", "sz-1-si_absente": "omettre",
         "sz-2-code": "e", "sz-2-genre": "variable", "sz-2-variable": "etablissement", "sz-2-si_absente": "omettre",
         "sz-3-code": "d", "sz-3-genre": "variable", "sz-3-variable": "annee", "sz-3-si_absente": "repli",
         "sz-3-repli": "19..", **AUTEUR}
    d.update(changements)
    return d


def _zone(app, modele, id_):
    return next(z for z in app.regles.notices[modele].zones if z.id == id_)


def test_enregistrer_zone_ne_touche_que_son_modele(client, app):
    avant = len(app.regles.notices[ORIG].zones)
    memoire = app.texte_regles(f"notice/{MEM}.yaml")
    r = client.post("/admin/regles/notice/zone", data=_formulaire_328(**{"sz-1-si_absente": "verification"}))
    assert r.status_code == 303 and f"modele={ORIG}" in r.headers["location"]
    z = _zone(app, ORIG, "328")
    assert z.sous_zones[1].si_absente == "verification" and len(app.regles.notices[ORIG].zones) == avant
    assert "si_absente: verification" in app.texte_regles(f"notice/{ORIG}.yaml")
    assert app.texte_regles(f"notice/{MEM}.yaml") == memoire  # l'autre modèle ne bouge pas
    # la vérification demandée apparaît à la génération si la discipline manque
    assert not app.apercu_profil(ORIG).verifications  # l'exemple a une discipline
    from humatheque.regles.notice import generer
    n = generer(app.regles, ORIG, {**app.exemple_variables(), "discipline": None})
    assert any("328 $c" in v for v in n.verifications)


def test_ajouter_puis_supprimer_une_zone(client, app):
    zone = ZoneRegle.model_validate({"id": "330-resume", "zone": "330", "indicateurs": "##",
                                     "sous_zones": [{"code": "a", "variable": "discipline"}]})
    app.enregistrer_zone(ORIG, None, zone, "C")
    assert "330 ##$aBiologie marine" in app.apercu_profil(ORIG).texte
    assert "330-resume" not in {z.id for z in app.regles.notices[MEM].zones}
    with pytest.raises(ActionImpossible, match="existe déjà"):
        app.enregistrer_zone(ORIG, None, zone, "C")
    r = client.post("/admin/regles/notice/zone/supprimer", data={"modele": ORIG, "id": "330-resume", **AUTEUR})
    assert r.status_code == 303
    assert "330-resume" not in {z.id for z in app.regles.notices[ORIG].zones}


def test_zone_invalide_refusee(client, app):
    ancien = app.texte_regles(f"notice/{ORIG}.yaml")
    r = client.post("/admin/regles/notice/zone", data=_formulaire_328(**{"sz-0-variable": "inexistante"}))
    assert r.status_code == 422 and "variable inconnue" in _txt(r) and "Enregistrement refusé" in _txt(r)
    assert app.texte_regles(f"notice/{ORIG}.yaml") == ancien


def test_proprietes_et_rendus_par_modele(client, app):
    client.post("/admin/regles/notice/modele", data={"modele": ORIG, "libelle": "Thèse originale (papier)",
                                                     "description": "", "rendu.personne": "nom_prenom",
                                                     "rendu.organisme": "ppn_sinon_forme", **AUTEUR})
    assert app.regles.notices[ORIG].rendus["personne"] == "nom_prenom"
    assert app.regles.notices[ORIG].libelle == "Thèse originale (papier)"
    assert app.regles.notices[MEM].rendus["personne"] == "ppn_sinon_nom_prenom"  # les autres modèles gardent le leur
    a = app.apercu_profil(ORIG)
    assert "700 #1$aDurand$bMarie$4070" in a.texte and "$3026594803" not in a.texte.split("701")[0]


def test_dupliquer_puis_supprimer_un_modele(client, app):
    """Décision du 04/12 : un nouveau modèle se crée en dupliquant un modèle existant."""
    r = client.post("/admin/regles/notice/dupliquer", data={"source": MEM, "nom": "memoire-numerique",
                                                            "libelle": "Mémoire numérique", **AUTEUR})
    assert r.status_code == 303 and "modele=memoire-numerique" in r.headers["location"]
    copie = app.regles.notices["memoire-numerique"]
    assert copie.fichier == "notice/memoire-numerique.yaml" and copie.libelle == "Mémoire numérique"
    assert [z.id for z in copie.zones] == sorted((z.id for z in app.regles.notices[MEM].zones),
                                                 key=lambda i: _zone(app, MEM, i).zone)
    assert copie.rendus == app.regles.notices[MEM].rendus
    assert "notice/memoire-numerique.yaml (création)" in [j.fichier for j in app.journal_regles()]
    page = _txt(client.get("/admin/regles?onglet=notice&modele=memoire-numerique"))
    assert "Aucune branche du pipeline ne mène encore à ce modèle" in page
    with pytest.raises(ActionImpossible, match="existe déjà"):
        app.dupliquer_modele(MEM, "memoire-numerique", "X", "C")
    with pytest.raises(ActionImpossible, match="identifiant"):
        app.dupliquer_modele(MEM, "Mémoire Numérique", "X", "C")
    # un modèle utilisé par le pipeline ne se supprime pas ; la copie, oui (archivée)
    with pytest.raises(ActionImpossible, match="utilisé par"):
        app.supprimer_modele(MEM, "C")
    r = client.post("/admin/regles/notice/supprimer", data={"modele": "memoire-numerique", **AUTEUR})
    assert r.status_code == 303 and "memoire-numerique" not in app.regles.notices
    assert not (app.reglages.dossier_regles / "notice" / "memoire-numerique.yaml").exists()
    assert any((app.reglages.dossier_regles / "archives").glob("*/notice/memoire-numerique.yaml"))


def test_migration_du_socle(tmp_path):
    """Règles d'avant le 04/12 (socle + variantes) : un modèle complet par variante."""
    from humatheque.regles.migration import fusionner_socle

    d = tmp_path / "regles"
    (d / "notice" / "variantes").mkdir(parents=True)
    (d / "notice" / "socle.yaml").write_text(
        "rendus: {personne: nom_prenom}\nzones:\n- {id: '200', zone: '200'}\n- {id: '328', zone: '328'}\n"
        "- {id: '686', zone: '686'}\n", encoding="utf-8")
    (d / "notice" / "variantes" / "memoire.yaml").write_text(
        "variante: memoire\nlibelle: Mémoire\nretirer: ['686']\n"
        "remplacer:\n- {id: '328', zone: '328', libelle: Note de mémoire}\najouter:\n- {id: '101', zone: '101'}\n",
        encoding="utf-8")
    faites = fusionner_socle(d)
    assert len(faites) == 2 and not (d / "notice" / "socle.yaml").exists()
    import yaml
    m = yaml.safe_load((d / "notice" / "memoire.yaml").read_text(encoding="utf-8"))
    assert m["notice"] == "memoire" and m["rendus"] == {"personne": "nom_prenom"}
    assert [(z["id"], z.get("libelle")) for z in m["zones"]] == [("101", None), ("200", None), ("328", "Note de mémoire")]
    assert any((d / "archives").glob("*-socle/notice/socle.yaml"))
    assert fusionner_socle(d) == []  # idempotent




# ---------------------------------------------------------------- non-régression
@respx.mock
def test_non_regression(client, app):
    simuler()
    _televerser(client)
    r = _txt(client.post("/admin/regles/non-regression"))
    assert "Aucun changement sur les 1 notice(s)" in r
    client.post("/admin/regles/notice/zone", data=_formulaire_328(**{"sz-3-genre": "constante",
                                                                    "sz-3-constante": "2099"}))
    r = _txt(client.post("/admin/regles/non-regression"))
    assert "change la zone 328 sur 1 des 1 notices" in r.replace("<strong>", "").replace("</strong>", "")
