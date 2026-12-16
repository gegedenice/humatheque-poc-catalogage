"""Pages HTML (SPEC §9.3) et fragments HTMX. Chaque route appelle une fonction
de `application/` et rend un gabarit ; aucune logique métier ici."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from markupsafe import escape

from humatheque.application import ActionImpossible, Application, Introuvable, documents_depuis_liste
from humatheque.application.vues import EntreeLot
from humatheque.web import gabarits

routeur = APIRouter(include_in_schema=False)
COOKIE_AUTEUR = "catalogueur"


def _app(request: Request) -> Application:
    from humatheque.web import application_courante

    return application_courante(request)


def _plan(request: Request):
    from humatheque.web import planificateur_courant

    return planificateur_courant(request)


def _rendre(request: Request, gabarit: str, **contexte):
    contexte.setdefault("auteur", request.cookies.get(COOKIE_AUTEUR, ""))
    # Liste de l'administration : sélecteur « Catalogueur » de toutes les pages (01/12)
    contexte.setdefault("catalogueurs", _app(request).catalogueurs())
    # Projets (04/12) : sélecteur du bandeau
    from humatheque.web import projet_courant

    reg = request.app.state.registre
    contexte.setdefault("projets", reg.projets())
    contexte.setdefault("projet", reg.projet(projet_courant(request)))
    return gabarits.TemplateResponse(request, gabarit, contexte)


def _rediriger(url: str, auteur: str | None = None) -> RedirectResponse:
    r = RedirectResponse(url, status_code=303)
    if auteur:
        r.set_cookie(COOKIE_AUTEUR, auteur, max_age=3600 * 24 * 365, samesite="lax")
    return r


# ---------------------------------------------------------------- accueil
COOKIE_VISITE = "derniere_visite"


@routeur.get("/")
def accueil(request: Request):
    from datetime import UTC, datetime

    a = _app(request)
    try:
        visite = datetime.fromisoformat(request.cookies.get(COOKIE_VISITE, ""))
    except ValueError:
        visite = None
    nouveaux = a.lots_automatiques_depuis(visite) if visite else []
    r = _rendre(request, "accueil.html", vue=a.accueil(), nouveaux_lots=nouveaux, synthese=a.synthese_accueil())
    r.set_cookie(COOKIE_VISITE, datetime.now(UTC).isoformat(), max_age=3600 * 24 * 365, samesite="lax")
    return r


@routeur.get("/traiter")
def traiter(request: Request):
    """Chargement manuel : téléversement, URL, choix du fournisseur et paramètres avancés."""
    return _rendre(request, "traiter.html", vue=_app(request).accueil())


@routeur.post("/spec/recharger")
def recharger_spec(request: Request, retour: Annotated[str, Form()] = "/"):
    etat = _app(request).recharger_spec()
    if request.headers.get("HX-Request"):
        return _rendre(request, "_spec.html", spec=etat)
    return _rediriger(retour if retour.startswith("/") and not retour.startswith("//") else "/")


@routeur.post("/lots")
async def creer_lot(
    request: Request,
    fournisseur: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    liste_urls: Annotated[str, Form()] = "",
    un_seul_document: Annotated[bool, Form()] = False,
    images: Annotated[list[UploadFile] | None, File()] = None,
    dossiers: Annotated[list[UploadFile] | None, File()] = None,
):
    a = _app(request)
    # Téléversement d'une arborescence (input webkitdirectory : nom = chemin relatif)
    arborescence = [(f.filename or "", await f.read()) for f in (dossiers or []) if f.filename]
    if arborescence:
        # Type de chaque document : première étape du workflow (décision du 16/12)
        lot = a.televerser_dossiers(arborescence, fournisseur or None,
                                    await _reglages_formulaire(request))
        return _rediriger(f"/lots/{lot.id}")
    fichiers = [(f.filename or "image", await f.read()) for f in (images or []) if f.filename]
    if fichiers:
        documents, source = a.enregistrer_televersement(fichiers, un_seul_document), "televersement"
    elif url.strip():
        documents, source = [[url.strip()]], "url"
    elif liste_urls.strip():
        documents, source = documents_depuis_liste(liste_urls), "liste"
    else:
        raise ActionImpossible("Indiquez des images : téléversement, URL ou liste d'URL.")
    lot = a.creer_lot(EntreeLot(fournisseur=fournisseur or None,
                                documents=documents, source=source,
                                reglages_services=await _reglages_formulaire(request)))
    if lot.mode == 1:
        (ligne,) = a.store.lignes_du_lot(lot.id)
        return _rediriger(f"/dossiers/{ligne.id}")
    return _rediriger(f"/lots/{lot.id}")


# ---------------------------------------------------------------- projets (04/12)
@routeur.post("/projet")
def projet_choisi(request: Request, projet: Annotated[str, Form()], retour: Annotated[str, Form()] = "/"):
    """Projet courant (bandeau) : mémorisé dans le navigateur ; retour à l'accueil du projet."""
    from humatheque.web import COOKIE_PROJET

    if request.app.state.registre.projet(projet) is None:
        raise Introuvable(f"projet {projet}")
    r = RedirectResponse(retour if retour.startswith("/") and not retour.startswith("//") else "/", status_code=303)
    r.set_cookie(COOKIE_PROJET, projet, max_age=3600 * 24 * 365, samesite="lax")
    return r


def _vue_projets(request: Request) -> list[dict]:
    reg = request.app.state.registre
    vue = []
    for p in reg.projets(archives=True):
        s = reg.application(p.id).synthese_accueil() if not p.archive else {}
        vue.append({"projet": p, "synthese": s})
    return vue


@routeur.get("/projets")
def projets(request: Request):
    return _rendre(request, "projets.html", vue=_vue_projets(request))


@routeur.post("/projets")
def projet_creer(request: Request, id: Annotated[str, Form()], nom: Annotated[str, Form()],
                 source: Annotated[str, Form()] = "", reglages: Annotated[str, Form()] = ""):
    """Nouveau projet, copié d'un projet existant (règles, prompts ; réglages en option)."""
    from humatheque.web import COOKIE_PROJET

    p = request.app.state.registre.creer(id, nom, source or None, reglages == "1")
    r = RedirectResponse("/admin", status_code=303)
    r.set_cookie(COOKIE_PROJET, p.id, max_age=3600 * 24 * 365, samesite="lax")
    return r


@routeur.post("/projets/{ident}")
def projet_modifier(request: Request, ident: str, nom: Annotated[str, Form()] = "",
                    description: Annotated[str | None, Form()] = None, archive: Annotated[str, Form()] = ""):
    request.app.state.registre.modifier(ident, nom=nom or None, description=description,
                                        archive={"1": True, "0": False}.get(archive))
    return _rediriger("/projets")


# ---------------------------------------------------------------- recherche globale (04/12)
@routeur.get("/recherche")
def recherche(request: Request, q: str = "", archives: str = ""):
    """Documents de tous les lots (titre, chemin, auteur, PPN)."""
    return _rendre(request, "recherche.html", q=q.strip(), archives=archives == "1",
                   resultats=_app(request).rechercher(q, archives == "1"))


# ---------------------------------------------------------------- catalogueur courant
@routeur.post("/catalogueur")
def catalogueur_courant(request: Request, auteur: Annotated[str, Form()] = "", retour: Annotated[str, Form()] = "/"):
    """Choix du catalogueur courant (en-tête) : mémorisé dans le navigateur (cookie)."""
    noms = {c.nom for c in _app(request).catalogueurs()}
    if auteur and auteur not in noms:
        raise ActionImpossible(f"catalogueur inconnu : {auteur}")
    r = RedirectResponse(retour if retour.startswith("/") and not retour.startswith("//") else "/", status_code=303)
    if auteur:
        r.set_cookie(COOKIE_AUTEUR, auteur, max_age=3600 * 24 * 365, samesite="lax")
    else:
        r.delete_cookie(COOKIE_AUTEUR)
    return r


# ---------------------------------------------------------------- documents assignés
@routeur.get("/mes-documents")
def mes_documents(request: Request, catalogueur: str = ""):
    """Documents à reprendre assignés à un catalogueur (par défaut : celui du navigateur)."""
    a = _app(request)
    noms = {c.nom for c in a.catalogueurs()}
    nom = catalogueur or (request.cookies.get(COOKIE_AUTEUR, "") if request.cookies.get(COOKIE_AUTEUR) in noms else "")
    return _rendre(request, "mes_documents.html", nom=nom, docs=a.documents_assignes(nom) if nom else [])


# ---------------------------------------------------------------- lots
@routeur.get("/lots")
def lots(request: Request, etat: str = "", declencheur: str = "", type_document: str = ""):
    return _rendre(request, "lots.html", vue=_app(request).vue_lots(etat, declencheur, type_document))


# ---------------------------------------------------------------- lot (mode 2)
@routeur.get("/lots/{lot_id}")
def lot(request: Request, lot_id: str, filtre: str = "tous", q: str = "", assigne: str = "", etape: str = "",
        prevenir: str = "", ids: str = "", validees: int | None = None, laissees: str = "",
        absents: int | None = None, verifies: int = 0, hors_bucket: int = 0,
        retires: int | None = None, laisses: int = 0):
    a = _app(request)
    # Après une assignation : lien « Prévenir par mail » (mailto, messagerie de l'utilisateur)
    lien = a.lien_prevenir(prevenir, [i for i in ids.split(",") if i], str(request.base_url)) if prevenir else None
    return _rendre(request, "lot.html", vue=a.vue_lot(lot_id, filtre, q, assigne, etape),
                   prevenir=prevenir, lien_prevenir=lien, nb_prevenir=len([i for i in ids.split(",") if i]),
                   validation=None if validees is None else {"validees": validees, "laissees": laissees},
                   verification=None if absents is None else {"absents": absents, "verifies": verifies,
                                                              "hors_bucket": hors_bucket},
                   retrait=None if retires is None else {"retires": retires, "laisses": laisses})


@routeur.get("/lots/{lot_id}/fragment")
def lot_fragment(request: Request, lot_id: str, filtre: str = "tous", q: str = "", assigne: str = "", etape: str = ""):
    """Liste des documents + journal, indicateurs et bandeau en hx-swap-oob (rafraîchissement)."""
    return _rendre(request, "_lot_fragment.html", vue=_app(request).vue_lot(lot_id, filtre, q, assigne, etape), oob=True)


@routeur.get("/lots/{lot_id}/documents")
def lot_documents(request: Request, lot_id: str, filtre: str = "tous", q: str = "", assigne: str = "",
                  etape: str = ""):
    """Liste des documents seule (filtres et recherche), sans toucher au champ de recherche ;
    l'adresse de la page suit le filtre et la recherche (HX-Push-Url)."""
    from urllib.parse import urlencode

    r = _rendre(request, "_lot_documents.html", vue=_app(request).vue_lot(lot_id, filtre, q, assigne, etape))
    params = {k: v for k, v in {"filtre": filtre if filtre != "tous" else "", "q": q.strip(),
                                "assigne": assigne, "etape": etape}.items() if v}
    r.headers["HX-Push-Url"] = f"/lots/{lot_id}" + (f"?{urlencode(params)}" if params else "")
    return r


@routeur.post("/lots/archiver-termines")
def lots_archiver_termines(request: Request):
    _app(request).archiver_lots_termines()
    return _rediriger("/lots")


@routeur.post("/lots/{lot_id}/valider-notices")
def lot_valider_notices(request: Request, lot_id: str, auteur: Annotated[str, Form()] = ""):
    """Validation groupée des notices sans point à valider ; retour sur les notices restant à valider."""
    from urllib.parse import urlencode

    auteur = _auteur(auteur)
    b = _app(request).valider_notices_lot(lot_id, auteur)
    laissees = ", ".join(f"{n} {m}" for m, n in sorted(b.laissees.items(), key=lambda x: -x[1]))
    return _rediriger(f"/lots/{lot_id}?" + urlencode({"filtre": "a_valider", "validees": b.validees,
                                                       "laissees": laissees}), auteur)


@routeur.post("/lots/{lot_id}/archive")
def lot_archive(request: Request, lot_id: str, archive: Annotated[str, Form()] = "1"):
    _app(request).archiver_lot(lot_id, archive == "1")
    return _rediriger(f"/lots/{lot_id}")


@routeur.post("/lots/{lot_id}/supprimer")
def lot_supprimer(request: Request, lot_id: str):
    _app(request).supprimer_lot(lot_id)
    return _rediriger("/lots?etat=archives")


@routeur.post("/lots/{lot_id}/assigner")
async def lot_assigner(request: Request, lot_id: str):
    """Assignation des documents cochés ; retour au lot avec le lien « Prévenir par mail »."""
    from urllib.parse import urlencode

    f = await request.form()
    ids = [str(v) for v in f.getlist("dossiers")]
    nom, auteur = str(f.get("a") or ""), _auteur(str(f.get("auteur") or ""))
    _app(request).assigner(ids, nom, auteur)
    retour = str(f.get("retour") or f"/lots/{lot_id}")
    if not retour.startswith(f"/lots/{lot_id}"):
        retour = f"/lots/{lot_id}"
    if nom:
        retour += ("&" if "?" in retour else "?") + urlencode({"prevenir": nom, "ids": ",".join(ids)})
    return _rediriger(retour, auteur)


@routeur.post("/lots/{lot_id}/verifier-bucket")
def lot_verifier_bucket(request: Request, lot_id: str):
    """Images du lot encore présentes dans le bucket ? (retour du 04/12)"""
    from urllib.parse import urlencode

    b = _app(request).verifier_bucket_lot(lot_id)
    params = {"absents": len(b.absents), "verifies": b.verifies, "hors_bucket": b.hors_bucket}
    if b.absents:
        params["filtre"] = "incidents"
    return _rediriger(f"/lots/{lot_id}?" + urlencode(params))


@routeur.post("/lots/{lot_id}/retirer")
async def lot_retirer(request: Request, lot_id: str):
    """Retire du lot les documents cochés en incident (les autres sont laissés)."""
    from urllib.parse import urlencode

    f = await request.form()
    auteur = _auteur(str(f.get("auteur") or ""))
    b = _app(request).retirer_du_lot(lot_id, [str(v) for v in f.getlist("dossiers")], auteur)
    return _rediriger(f"/lots/{lot_id}?" + urlencode({"retires": len(b.retires), "laisses": b.laisses}), auteur)


@routeur.post("/lots/{lot_id}/nom")
def lot_nom(request: Request, lot_id: str, nom: Annotated[str, Form()] = ""):
    _app(request).renommer_lot(lot_id, nom)
    return _rediriger(f"/lots/{lot_id}")


@routeur.get("/lots/{lot_id}/rapport.csv")
def rapport(request: Request, lot_id: str):
    return Response(_app(request).export_csv(lot_id), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="rapport-{lot_id}.csv"'})


@routeur.get("/lots/{lot_id}/notices.{format_}")
def notices(request: Request, lot_id: str, format_: str):
    if format_ not in ("mrc", "xml"):
        raise Introuvable(f"format {format_}")
    mime = "application/marc" if format_ == "mrc" else "application/xml"
    return Response(_app(request).export_notices(lot_id, format_), media_type=mime,
                    headers={"Content-Disposition": f'attachment; filename="notices-{lot_id}.{format_}"'})


# ---------------------------------------------------------------- dossier (mode 1)
@routeur.get("/dossiers/{dossier_id}")
def dossier(request: Request, dossier_id: str):
    a = _app(request)
    vue = a.vue_dossier(dossier_id)
    assignation = vue.dossier.assignation
    lien = a.lien_prevenir(assignation.a, [dossier_id], str(request.base_url)) if assignation else None
    return _rendre(request, "dossier.html", vue=vue, notice=a.vue_notice(dossier_id), lien_prevenir=lien)


@routeur.post("/dossiers/{dossier_id}/assigner")
def dossier_assigner(request: Request, dossier_id: str, auteur: Annotated[str, Form()],
                     a: Annotated[str, Form()] = ""):
    _app(request).assigner([dossier_id], a, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.get("/dossiers/{dossier_id}/apercu")
def apercu(request: Request, dossier_id: str):
    """Consultation en lecture seule : images et notice finale."""
    return _rendre(request, "apercu.html", vue=_app(request).vue_apercu(dossier_id))


@routeur.get("/dossiers/{dossier_id}/fragment")
def dossier_fragment(request: Request, dossier_id: str):
    """Panneau droit du dossier, rafraîchi tant que le traitement est en cours ; à la fin,
    rechargement complet pour monter l'éditeur (îlot hors fragment rafraîchi)."""
    vue = _app(request).vue_dossier(dossier_id)
    reponse = _rendre(request, "_dossier_panneau.html", vue=vue, oob=True)
    if vue.etat == "termine":
        reponse.headers["HX-Refresh"] = "true"
    return reponse


@routeur.get("/dossiers/{dossier_id}/versions")
def versions_notice(request: Request, dossier_id: str):
    """Versions de la notice et régénération en attente (rafraîchi après chaque enregistrement)."""
    return _rendre(request, "_notice_versions.html", notice=_app(request).vue_notice(dossier_id),
                   dossier_id=dossier_id)


@routeur.post("/dossiers/{dossier_id}/propositions/{numero}")
def proposition(request: Request, dossier_id: str, numero: int, choix: Annotated[str, Form()],
                auteur: Annotated[str, Form()]):
    a = _app(request)
    if choix == "reporter":
        a.reporter_proposition(dossier_id, numero, _auteur(auteur))
    else:
        a.ignorer_proposition(dossier_id, numero, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.get("/dossiers/{dossier_id}/telecharger/{fichier}")
def telecharger(request: Request, dossier_id: str, fichier: str):
    nom, contenu, mime = _app(request).telecharger(dossier_id, fichier)
    return Response(contenu, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{nom}"'})


@routeur.post("/dossiers/{dossier_id}/relancer")
def relancer(request: Request, dossier_id: str, depuis: Annotated[str, Form()] = ""):
    _app(request).relancer(dossier_id, depuis or None)
    return _rediriger(f"/dossiers/{dossier_id}")


@routeur.post("/dossiers/{dossier_id}/type")
def type_document(request: Request, dossier_id: str, valeur: Annotated[str, Form()],
                  auteur: Annotated[str, Form()], commentaire: Annotated[str, Form()] = ""):
    _app(request).choisir_type(dossier_id, valeur, _auteur(auteur), commentaire)
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/provenance")
def provenance(request: Request, dossier_id: str, valeur: Annotated[str, Form()],
               auteur: Annotated[str, Form()], commentaire: Annotated[str, Form()] = ""):
    _app(request).choisir_provenance(dossier_id, valeur, _auteur(auteur), commentaire)
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/faux-positif")
def faux_positif(request: Request, dossier_id: str, service: Annotated[str, Form()],
                 auteur: Annotated[str, Form()], commentaire: Annotated[str, Form()] = ""):
    _app(request).declarer_faux_positif(dossier_id, service, commentaire, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/ppn")
def ppn(request: Request, dossier_id: str, exception: Annotated[int, Form()], auteur: Annotated[str, Form()],
        ppn: Annotated[str, Form()] = "", saisie: Annotated[str, Form()] = ""):
    choix = (saisie or ppn).strip()
    _app(request).choisir_ppn(dossier_id, exception, None if choix in ("", "sans-lien") else choix, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/ppns")
async def ppns(request: Request, dossier_id: str):
    """Validation groupée des choix IdRef : champs ppn_<index> (candidat ou « sans-lien »)
    et saisie_<index> (PPN saisi, prioritaire) ; une exception sans choix reste ouverte."""
    formulaire = await request.form()
    auteur = str(formulaire.get("auteur", ""))
    choix: dict[int, str | None] = {}
    for cle in formulaire:
        prefixe, _, index = cle.partition("_")
        if prefixe not in ("ppn", "saisie") or not index.isdigit():
            continue
        i = int(index)
        valeur = (str(formulaire.get(f"saisie_{i}", "")).strip() or str(formulaire.get(f"ppn_{i}", "")).strip())
        if valeur:
            choix[i] = None if valeur == "sans-lien" else valeur
    _app(request).choisir_ppns(dossier_id, choix, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/dewey")
def dewey(request: Request, dossier_id: str, exception: Annotated[int, Form()], code: Annotated[str, Form()],
          auteur: Annotated[str, Form()]):
    _app(request).choisir_dewey(dossier_id, exception, code, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/notice-existante")
def notice_existante(request: Request, dossier_id: str, auteur: Annotated[str, Form()],
                     commentaire: Annotated[str, Form()] = ""):
    _app(request).confirmer_notice_existante(dossier_id, commentaire, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


@routeur.post("/dossiers/{dossier_id}/hors-outil")
def hors_outil(request: Request, dossier_id: str, auteur: Annotated[str, Form()],
               commentaire: Annotated[str, Form()] = ""):
    _app(request).traiter_hors_outil(dossier_id, commentaire, _auteur(auteur))
    return _rediriger(f"/dossiers/{dossier_id}", auteur)


async def _reglages_formulaire(request: Request) -> dict:
    """Champs « reglage.<service>.<paramètre> » du formulaire → {service: {paramètre: valeur}}."""
    reglages: dict = {}
    for cle, valeur in (await request.form()).multi_items():
        if cle.startswith("reglage.") and cle.count(".") == 2 and isinstance(valeur, str):
            _, service, parametre = cle.split(".")
            reglages.setdefault(service, {})[parametre] = valeur
    return reglages


def _auteur(auteur: str) -> str:
    if not auteur.strip():
        raise ActionImpossible("Indiquez votre nom (catalogueur) pour journaliser la résolution.")
    return auteur.strip()


# ---------------------------------------------------------------- historique, fichiers
@routeur.get("/historique")
def historique(request: Request, purges: int | None = None):
    return _rendre(request, "historique.html", vue=_app(request).historique(), purges=purges)


@routeur.post("/historique/purger")
def historique_purger(request: Request, vides: Annotated[str, Form()] = "", jours: Annotated[str, Form()] = ""):
    n = _app(request).purger_historique(vides == "1", int(jours) if jours.strip().isdigit() else None)
    return _rediriger(f"/historique?purges={n}")


@routeur.get("/fichiers/{chemin:path}")
def fichier(request: Request, chemin: str):
    return FileResponse(_app(request).chemin_fichier(chemin))


# ---------------------------------------------------------------- stockage S3 (SPEC §3.1)
@routeur.post("/minio/balayer")
def balayer(request: Request, bucket: Annotated[str, Form()] = ""):
    """Liste les dossiers d'un bucket du projet et leur dernier statut (balayage journalisé)."""
    a = _app(request)
    return _rendre(request, "_minio.html", vue=a.balayer("manuel", bucket or None), fournisseurs=a.accueil().fournisseurs,
                   reglables=a.reglables())


@routeur.post("/minio/lancer")
async def lancer_selection(request: Request, dossiers: Annotated[list[str] | None, Form()] = None,
                           fournisseur: Annotated[str, Form()] = "", bucket: Annotated[str, Form()] = ""):
    lot = _app(request).lancer_selection(dossiers or [], fournisseur or None,
                                         reglages=await _reglages_formulaire(request), bucket=bucket or None)
    if request.headers.get("HX-Request"):
        r = Response(status_code=204)
        r.headers["HX-Redirect"] = f"/lots/{lot.id}"
        return r
    return _rediriger(f"/lots/{lot.id}")


@routeur.get("/minio/objet")
def objet_s3(request: Request, uri: str):
    contenu, mime = _app(request).objet_s3(uri)
    return Response(contenu, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@routeur.post("/minio/evenements")
def evenements_s3(request: Request, jeton: str = ""):
    """Notification d'évènement S3 (ING-F-003) : signalée au planificateur, qui crée le lot
    après le délai de stabilisation. Protégée par le jeton affiché dans /admin."""
    import hmac

    # Le projet est celui dont le jeton correspond (un jeton par projet, 04/12)
    fourni = jeton or request.headers.get("Authorization", "").removeprefix("Bearer ")
    reg = request.app.state.registre
    for ident, a in reg.applications().items():
        ev = a.reglages_admin().declencheurs.evenements
        if fourni and ev.jeton and hmac.compare_digest(fourni, ev.jeton):
            if not ev.actif:
                return Response("Déclencheur « évènements S3 » désactivé (page Administration).", status_code=403)
            request.app.state.planificateurs(ident).signaler_evenement()
            return Response(f"Évènement pris en compte (projet {ident}) : traitement après {ev.delai_secondes} s "
                            "sans nouvel évènement.", status_code=202)
    ev = _app(request).reglages_admin().declencheurs.evenements
    if not ev.actif:
        return Response("Déclencheur « évènements S3 » désactivé (page Administration).", status_code=403)
    return Response("Jeton absent ou invalide.", status_code=401)


# ---------------------------------------------------------------- administration (étape 8)
@routeur.get("/admin")
def administration(request: Request):
    a = _app(request)
    return _rendre(request, "admin.html", reglages=a.reglages_admin(), reglables=a.reglables(),
                   inference=a.inference_services(), services_projet=a.services_projet(),
                   services_declares=a.services_declares(), profils_services=a.profils_services(), profils_par_type=a.profils_par_type(),
                   buckets_projet=a.buckets_projet(), bucket_affiche=a.bucket_affiche(),
                   buckets_accessibles=a.buckets_accessibles(),
                   fournisseurs=a.accueil().fournisseurs, vlm=a.fournisseurs_vlm(), etat=_plan(request).etat(),
                   s3=a.depot is not None, base=str(request.base_url).rstrip("/"),
                   mot_de_passe=bool(a.reglages.mot_de_passe.get_secret_value()))


@routeur.get("/admin/prompts")
def page_prompts(request: Request, nom: str = "extraction_these.txt", enregistre: str = "", variables: str = ""):
    a = _app(request)
    return _rendre(request, "admin_prompts.html", prompts=a.prompts(), prompt=a.prompt(nom),
                   correspondances=a.correspondances(), journal=a.journal_prompts(), enregistre=enregistre,
                   variables_enregistrees=bool(variables))


@routeur.post("/admin/prompts")
def enregistrer_prompt(request: Request, nom: Annotated[str, Form()], texte: Annotated[str, Form()],
                       auteur: Annotated[str, Form()] = ""):
    a = _app(request)
    try:
        a.enregistrer_prompt(nom, texte, _auteur(auteur))
    except ActionImpossible as e:  # brouillon conservé, motif affiché
        r = _rendre(request, "admin_prompts.html", prompts=a.prompts(), prompt=a.prompt(nom), texte=texte,
                    refus=str(e), correspondances=a.correspondances(), journal=a.journal_prompts(), enregistre="")
        r.status_code = 422
        return r
    return _rediriger(f"/admin/prompts?nom={nom}&enregistre=1", auteur)


@routeur.post("/admin/prompts/variables")
async def enregistrer_variables(request: Request):
    from humatheque.application import ReglesRefusees

    a = _app(request)
    f = await request.form()
    nom = str(f.get("nom") or "extraction_these.txt")
    auteur = _auteur(str(f.get("auteur") or ""))
    indices = sorted({int(k.split("-")[1]) for k in f.keys() if k.startswith("l-") and k.split("-")[1].isdigit()})
    lignes = [{"champ": f.get(f"l-{i}-champ"), "ancien": f.get(f"l-{i}-ancien"), "variable": f.get(f"l-{i}-variable"),
               "type": f.get(f"l-{i}-type"), "liste": f.get(f"l-{i}-liste") == "1",
               "disponible": f.get(f"l-{i}-disponible") == "1"} for i in indices]
    try:
        a.enregistrer_variables(lignes, auteur)
    except (ReglesRefusees, ActionImpossible) as e:
        r = _rendre(request, "admin_prompts.html", prompts=a.prompts(), prompt=a.prompt(nom),
                    correspondances=a.correspondances(), journal=a.journal_prompts(), enregistre="",
                    refus_variables=getattr(e, "rapport", None) or str(e))
        r.status_code = 422
        return r
    return _rediriger(f"/admin/prompts?nom={nom}&variables=1", auteur)


@routeur.get("/admin/modeles")
def modeles(request: Request, fournisseur: str):
    """Options de la liste des modèles d'un fournisseur (chargées à l'ouverture de la liste)."""
    a = _app(request)
    vue = next((v for v in a.fournisseurs_vlm() if v.nom == fournisseur), None)
    if vue is None:
        raise Introuvable(f"fournisseur {fournisseur}")
    deja = {vue.modele_env, vue.modele}
    noms = [m for m in a.modeles_accessibles(fournisseur) if m not in deja]
    if not noms:
        return HTMLResponse('<option disabled>(aucun autre modèle obtenu de l\'API)</option>')
    return HTMLResponse("".join(f'<option value="{escape(m)}">{escape(m)}</option>' for m in noms))


@routeur.get("/idref/{ppn}")
def idref_notice(request: Request, ppn: str):
    """Résumé de la notice IdRef d'un PPN proposé (chargé à l'affichage, aide au choix)."""
    return gabarits.TemplateResponse(request, "_idref_notice.html", {"n": _app(request).notice_idref(ppn)})


@routeur.get("/admin/endpoint-hf")
def endpoint_hf_etat(request: Request, fournisseur: str = ""):
    """État de l'endpoint HF dédié (fragment chargé à l'affichage, sans le réveiller) ;
    `fournisseur` (formulaire de traitement) : rien si un autre fournisseur est choisi."""
    if fournisseur and fournisseur != "custom-hf-endpoint":
        return HTMLResponse("")
    return gabarits.TemplateResponse(request, "_endpoint_hf.html", {"e": _app(request).etat_endpoint_hf()})


@routeur.post("/admin/endpoint-hf/reveiller")
def endpoint_hf_reveiller(request: Request):
    """Réveil explicite de l'endpoint HF dédié (resume ou requête de santé)."""
    return gabarits.TemplateResponse(request, "_endpoint_hf.html",
                                     {"e": _app(request).etat_endpoint_hf(reveiller=True), "reveil": True})


@routeur.get("/admin/sante")
def sante(request: Request):
    return _rendre(request, "_sante.html", sante=_app(request).sante())


@routeur.post("/admin/services-projet")
async def services_projet(request: Request):
    """Services du projet : actif.<code> (case), service.<code> (service déclaré),
    url.<code> (vide : adresse du service)."""
    from humatheque.application.administration import TYPES_SERVICES

    f = await request.form()
    valeurs = {code: {"actif": f.get(f"actif.{code}") == "1", "url": str(f.get(f"url.{code}") or ""),
                      "service": str(f.get(f"service.{code}") or "")}
               for code in TYPES_SERVICES}
    auteur = _auteur(str(f.get("auteur") or ""))
    _app(request).enregistrer_services_projet(valeurs, auteur)
    return _rediriger("/admin#services-projet", auteur)


@routeur.post("/admin/services")
def services_ajout(request: Request, nom: Annotated[str, Form()], profil: Annotated[str, Form()],
                   url: Annotated[str, Form()], auteur: Annotated[str, Form()] = "",
                   cle_env: Annotated[str, Form()] = "", seuil: Annotated[str, Form()] = ""):
    """Nouveau service déclaré (décision du 08/12), commun à tous les projets."""
    auteur = _auteur(auteur)
    _app(request).ajouter_service(nom, profil, url, cle_env, _seuil(seuil), auteur)
    return _rediriger("/admin#services-declares", auteur)


@routeur.post("/admin/services/modifier")
def services_modification(request: Request, nom: Annotated[str, Form()], profil: Annotated[str, Form()],
                          url: Annotated[str, Form()], auteur: Annotated[str, Form()] = "",
                          cle_env: Annotated[str, Form()] = "", seuil: Annotated[str, Form()] = ""):
    """Modification d'un service livré ou ajouté (adresse, variable de clé, seuil, profil)."""
    auteur = _auteur(auteur)
    _app(request).modifier_service(nom, profil, url, cle_env, _seuil(seuil), auteur)
    return _rediriger("/admin#services-declares", auteur)


def _seuil(seuil: str) -> float | None:
    try:
        return float(seuil.replace(",", ".")) if seuil.strip() else None
    except ValueError as e:
        raise ActionImpossible(f"seuil : nombre attendu, « {seuil} » reçu") from e


@routeur.post("/admin/services/retablir")
def services_retablissement(request: Request, nom: Annotated[str, Form()]):
    """Service livré : efface ses modifications, .env s'applique de nouveau."""
    _app(request).retablir_service(nom)
    return _rediriger("/admin#services-declares")


@routeur.post("/admin/services/retirer")
def services_retrait(request: Request, nom: Annotated[str, Form()]):
    _app(request).retirer_service(nom)
    return _rediriger("/admin#services-declares")


@routeur.post("/admin/services/tester")
def services_test(request: Request, url: Annotated[str, Form()] = ""):
    """Contrôle d'une adresse avant l'ajout : /health et /openapi.json (fragment HTMX)."""
    if not url.strip().startswith(("http://", "https://")):
        return HTMLResponse('<p class="text-decision-fonce">Saisissez une adresse http(s):// à tester.</p>')
    s = _app(request).tester_service(url)
    from html import escape

    couleur = "text-auto-fonce" if s.ok else "text-sortie-fonce"
    return HTMLResponse(f'<p class="{couleur}">{"✓" if s.ok else "✗"} {escape(s.detail)}'
                        f'{f" · {s.duree} s" if s.duree is not None else ""}</p>')


@routeur.post("/admin/buckets")
async def buckets(request: Request):
    """Buckets du projet (cases bucket.<nom>, préfixe.<nom>) et bucket affiché par défaut."""
    f = await request.form()
    choisis = [{"bucket": str(v), "prefixe": str(f.get(f"prefixe.{v}") or "")} for v in f.getlist("bucket")]
    auteur = _auteur(str(f.get("auteur") or ""))
    _app(request).enregistrer_buckets(choisis, str(f.get("actif") or ""), auteur)
    return _rediriger("/admin#buckets", auteur)


@routeur.post("/admin/catalogueurs")
async def catalogueurs(request: Request):
    """Liste des catalogueurs (lignes c.<i>.nom / c.<i>.email, c.<i>.retirer)."""
    f = await request.form()
    lignes: dict[int, dict[str, str]] = {}
    for cle, valeur in f.multi_items():
        parties = cle.split(".")
        if len(parties) == 3 and parties[0] == "c" and parties[1].isdigit():
            lignes.setdefault(int(parties[1]), {})[parties[2]] = str(valeur)
    liste = [l for _, l in sorted(lignes.items()) if not l.get("retirer")]
    auteur = _auteur(str(f.get("auteur") or ""))
    _app(request).enregistrer_catalogueurs(liste, auteur)
    return _rediriger("/admin#catalogueurs", auteur)


@routeur.post("/admin/reglages")
async def reglages_admin(request: Request):
    from humatheque.application.administration import (
        Balayage, Declencheurs, Evenements, Planification, ReglagesAdmin,
    )

    a = _app(request)
    f = await request.form()
    actuel = a.reglages_admin()

    def entier(cle: str, defaut: int) -> int:
        try:
            return int(str(f.get(cle) or defaut))
        except ValueError as e:
            raise ActionImpossible(f"{cle} : nombre entier attendu") from e

    try:
        nouveaux = ReglagesAdmin(
            fournisseur=str(f.get("fournisseur") or actuel.fournisseur),
            modeles={k.removeprefix("modele."): str(v).strip() for k, v in f.items()
                     if k.startswith("modele.") and str(v).strip()},
            reglages_services=await _reglages_formulaire(request),
            declencheurs=Declencheurs(
                balayage=Balayage(actif=f.get("balayage_actif") == "on",
                                  intervalle_minutes=entier("balayage_intervalle", 60)),
                planification=Planification(actif=f.get("planification_actif") == "on",
                                            cron=str(f.get("planification_cron") or "").strip()),
                evenements=Evenements(actif=f.get("evenements_actif") == "on",
                                      jeton=actuel.declencheurs.evenements.jeton,
                                      delai_secondes=entier("evenements_delai", 60))))
    except ValueError as e:  # bornes pydantic
        raise ActionImpossible(f"réglage invalide : {e.errors()[0]['loc'][-1]} hors bornes"
                               if hasattr(e, "errors") else str(e)) from e
    a.modifier_reglages_admin(nouveaux, _auteur(str(f.get("auteur") or "")))
    return _rediriger("/admin", str(f.get("auteur") or ""))


@routeur.post("/admin/jeton")
def jeton(request: Request, auteur: Annotated[str, Form()]):
    _app(request).renouveler_jeton(_auteur(auteur))
    return _rediriger("/admin", auteur)


@routeur.post("/admin/tick")
def tick(request: Request):
    """Exécute un tour du planificateur tout de suite (essai)."""
    resultat = _plan(request).tick()
    return _rediriger("/admin")


# ---------------------------------------------------------------- connexion (MOT_DE_PASSE)
@routeur.get("/login")
def connexion(request: Request, suite: str = "/"):
    return _rendre(request, "login.html", suite=suite, erreur=None)


@routeur.post("/login")
def connexion_post(request: Request, mot_de_passe: Annotated[str, Form()], suite: Annotated[str, Form()] = "/"):
    import hmac

    from humatheque.web.auth import COOKIE, jeton_session

    attendu = _app(request).reglages.mot_de_passe.get_secret_value()
    if not attendu:
        return _rediriger("/")
    if not hmac.compare_digest(mot_de_passe, attendu):
        r = _rendre(request, "login.html", suite=suite, erreur="Mot de passe incorrect.")
        r.status_code = 401
        return r
    r = _rediriger(suite if suite.startswith("/") and not suite.startswith("//") else "/")
    r.set_cookie(COOKIE, jeton_session(attendu), httponly=True, samesite="lax", max_age=3600 * 12)
    return r


@routeur.get("/logout")
def deconnexion(request: Request):
    from humatheque.web.auth import COOKIE

    r = _rediriger("/login")
    r.delete_cookie(COOKIE)
    return r
