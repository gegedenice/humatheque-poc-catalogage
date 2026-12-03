"""Projets (décision du 04/12) : un projet = ses règles, prompts, réglages, catalogueurs,
buckets et lots ; migration de l'installation d'avant en « Thèses et mémoires »."""

import html
import shutil
import sqlite3

import pytest
import respx
from fastapi.testclient import TestClient

import services_simules as sim
from conftest import RACINE
from humatheque.application import ActionImpossible, Application, ExecuteurSynchrone
from humatheque.application.projets import Registre, migrer
from humatheque.config import Reglages
from humatheque.web import create_app
from services_simules import simuler

PROJET = RACINE / "projets" / "theses-memoires"


def _racine(tmp_path):
    shutil.copytree(PROJET / "regles", tmp_path / "projets" / "theses-memoires" / "regles",
                    ignore=shutil.ignore_patterns("archives"))
    shutil.copytree(PROJET / "prompts", tmp_path / "projets" / "theses-memoires" / "prompts",
                    ignore=shutil.ignore_patterns("archives"))
    shutil.copy(PROJET / "projet.yaml", tmp_path / "projets" / "theses-memoires" / "projet.yaml")
    return Reglages(_env_file=None).model_copy(update={"racine": tmp_path})


@pytest.fixture
def registre(tmp_path):
    r = _racine(tmp_path)
    return Registre(r, fabrique=lambda rr: Application(reglages=rr, executeur=ExecuteurSynchrone(), depot=None,
                                                         fabrique=lambda s, f: sim.services(s, f)))


def test_migration_de_l_installation_d_avant(tmp_path):
    shutil.copytree(PROJET / "regles", tmp_path / "regles")
    shutil.copytree(PROJET / "prompts", tmp_path / "config" / "prompts")
    (tmp_path / "data" / "uploads").mkdir(parents=True)
    sqlite3.connect(tmp_path / "data" / "humatheque.db").close()
    (tmp_path / "data" / "journal-regles.jsonl").write_text("{}\n")
    faites = migrer(tmp_path)
    cible = tmp_path / "projets" / "theses-memoires"
    assert (cible / "regles" / "pipeline.yaml").exists() and (cible / "prompts" / "extraction_these.txt").exists()
    assert "Thèses et mémoires" in (cible / "projet.yaml").read_text()
    assert (tmp_path / "data" / "projets" / "theses-memoires" / "humatheque.db").exists()
    assert (tmp_path / "data" / "projets" / "theses-memoires" / "journal-regles.jsonl").exists()
    assert (tmp_path / "data" / "uploads").is_dir() and not (tmp_path / "regles").exists()
    assert len(faites) == 4 and migrer(tmp_path) == []  # idempotent


def test_creer_un_projet_par_copie(registre):
    a = registre.application()
    a.enregistrer_catalogueurs([{"nom": "Camille Durand", "email": "c@exemple.fr"}], "admin")
    assert [p.id for p in registre.projets()] == ["theses-memoires"] and registre.projets()[0].nom == "Thèses et mémoires"
    with pytest.raises(ActionImpossible, match="identifiant"):
        registre.creer("Mauvais Id", "X")
    p = registre.creer("memoires-master", "Mémoires de master", "theses-memoires", copier_reglages=True)
    b = registre.application("memoires-master")
    assert p.nom == "Mémoires de master" and b is not a
    assert b.reglages.dossier_regles.parent.name == "memoires-master" and set(b.regles.conversions) == set(a.regles.conversions)
    assert [c.nom for c in b.catalogueurs()] == ["Camille Durand"]  # réglages copiés
    assert b.store.lots() == [] and (b.reglages.dossier_prompts / "extraction_these.txt").exists()
    with pytest.raises(ActionImpossible, match="existe déjà"):
        registre.creer("memoires-master", "Encore")
    registre.modifier("memoires-master", nom="Masters", archive=True)
    assert [p.id for p in registre.projets()] == ["theses-memoires"] and registre.projet("memoires-master").archive


@respx.mock
def test_projet_courant_et_bascule(registre):
    registre.creer("memoires-master", "Mémoires de master")
    c = TestClient(create_app(registre), follow_redirects=False)
    page = html.unescape(c.get("/lots").text)
    assert 'id="projet-courant"' in page and "Mémoires de master" in page
    # lot traité dans le projet « memoires-master »
    c.cookies.set("projet", "memoires-master")
    simuler()
    lot = c.post("/lots", data={"type_document": "memoire", "fournisseur": "vlm-local"},
                 files=[("images", (f"p{i}.png", sim.png(), "image/png")) for i in range(2)]).headers["location"]
    assert registre.application("memoires-master").store.lot(lot.rsplit("/", 1)[1]) is not None
    assert registre.application("theses-memoires").store.lots() == []
    # depuis l'autre projet, le lien bascule sur le bon projet
    c.cookies.set("projet", "theses-memoires")
    r = c.get(lot)
    assert r.status_code == 303 and "projet=memoires-master" in r.headers["set-cookie"]
    r = c.post("/projet", data={"projet": "theses-memoires", "retour": "/lots"})
    assert r.headers["location"] == "/lots" and "projet=theses-memoires" in r.headers["set-cookie"]
    # page Projets, création par formulaire
    assert "Nouveau projet" in html.unescape(c.get("/projets").text)
    r = c.post("/projets", data={"id": "autre-projet", "nom": "Autre", "source": "theses-memoires", "reglages": "1"})
    assert r.status_code == 303 and registre.projet("autre-projet") is not None
    # API : choix du projet par en-tête
    assert c.get("/api/v1/lots", headers={"X-Projet": "memoires-master"}).json()["total"] == 1
