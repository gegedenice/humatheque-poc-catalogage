"""Application web (SPEC §9) : pages HTML rendues côté serveur (Jinja2 + HTMX)
et API JSON `/api/v1`. Les deux appellent les mêmes fonctions de
`humatheque.application` ; aucune logique métier ici."""

from __future__ import annotations

import re
from pathlib import Path

from markupsafe import Markup, escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from humatheque.application import ActionImpossible, Application, Conflit, Introuvable

ICI = Path(__file__).parent
gabarits = Jinja2Templates(directory=str(ICI / "templates"))

# Issue d'un document (humatheque.issues) → jeton de couleur et libellé affiché.
COULEURS_ROUTAGE = {"terminé": "auto", "à reprendre": "decision", "incident": "sortie"}
LIBELLES_ROUTAGE = {"terminé": "Terminé", "à reprendre": "À reprendre", "incident": "Incident"}


def _classe_routage(routage: str | None) -> str:
    from humatheque.issues import normaliser

    return COULEURS_ROUTAGE.get(normaliser(routage) or "", "sourdine")


def _colorer_notice(texte: str | None) -> Markup:
    """Notice WinIBW → lignes HTML colorées (zone, indicateurs, sous-zones), en lecture seule."""
    lignes = []
    for brute in (texte or "").splitlines():
        zone, reste = brute[:3], brute[4:] if len(brute) > 3 else ""
        ind = ""
        if len(reste) > 2 and reste[2] == "$":
            ind, reste = reste[:2], reste[2:]
        corps = re.sub(r"(\$.)", r'<span class="text-[#b3261e] font-semibold">\1</span>', str(escape(reste)))
        lignes.append(f'<span class="text-primaire font-semibold">{escape(zone)}</span> '
                      f'<span class="text-decision">{escape(ind)}</span>{corps}')
    return Markup("\n".join(lignes))


gabarits.env.filters["colorer_notice"] = _colorer_notice


def _survol_variables(html: Markup, infos: dict[str, dict]) -> Markup:
    """Variables `{nom}` / `{nom.attribut}` d'une ligne de profil : source et exemple au survol."""
    def remplacer(m: re.Match) -> str:
        nom = m.group(1)
        info = infos.get(nom)
        if not info:
            return m.group(0)
        titre = f"{nom} : source {info.get('source') or 'non renseignée'}"
        titre += f"\nexemple : {info['exemple']}" if info.get("exemple") else "\nexemple : (vide)"
        if not info.get("disponible", True):
            titre += "\nindisponible : jamais renseignée"
        return (f'<span class="underline decoration-dotted decoration-contour cursor-help" '
                f'title="{escape(titre)}">{m.group(0)}</span>')

    return Markup(re.sub(r"\{(\w+)(?:\.\w+)?\}", remplacer, str(html)))


gabarits.env.filters["survol_variables"] = _survol_variables


def _apercu_valeur(v) -> str:
    from humatheque.application.regles_admin import _apercu_valeur as apercu

    return apercu(v)


gabarits.env.filters["apercu_valeur"] = _apercu_valeur
def _libelle_routage(routage: str | None) -> str:
    from humatheque.issues import normaliser

    r = normaliser(routage)
    return LIBELLES_ROUTAGE.get(r or "", r or "-")


_VERSIONS: dict[str, tuple[float, str]] = {}


def _version_statique(chemin: str) -> str:
    """Empreinte courte d'un fichier statique : l'URL change quand le fichier change
    (sinon le navigateur garde l'ancienne feuille de style en cache). Recalculée à chaque
    page dès que le fichier change sur le disque (retour du 04/12 : calculée au seul
    démarrage, elle servait l'ancien CSS et l'ancien JS avec des gabarits à jour)."""
    import hashlib

    fichier = ICI / "static" / chemin
    try:
        mtime = fichier.stat().st_mtime
        if chemin not in _VERSIONS or _VERSIONS[chemin][0] != mtime:
            _VERSIONS[chemin] = (mtime, hashlib.sha256(fichier.read_bytes()).hexdigest()[:10])
        return _VERSIONS[chemin][1]
    except OSError:
        return "0"


gabarits.env.globals.update(classe_routage=_classe_routage, libelle_routage=_libelle_routage,
                            version_statique=_version_statique)
gabarits.env.filters["date"] = lambda d, f="%d/%m %H:%M": d.astimezone().strftime(f) if d else ""


COOKIE_PROJET = "projet"


def registre(request: Request):
    return request.app.state.registre


def projet_courant(request: Request) -> str:
    """Projet courant (décision du 04/12) : en-tête X-Projet ou paramètre projet (API),
    sinon cookie (choix dans le bandeau), sinon le projet par défaut."""
    r = registre(request)
    ids = {p.id for p in r.projets(archives=True)}
    for choix in (request.headers.get("X-Projet"), request.query_params.get("projet"),
                  request.cookies.get(COOKIE_PROJET)):
        if choix and choix in ids:
            return choix
    return r.defaut()


def application_courante(request: Request) -> Application:
    return registre(request).application(projet_courant(request))


def planificateur_courant(request: Request):
    return request.app.state.planificateurs(projet_courant(request))


def create_app(application=None, planificateur: bool = False) -> FastAPI:
    """`application` : une Application (un seul projet, tests), un Registre, ou rien (projets
    de l'instance). `planificateur=True` démarre les déclencheurs automatiques de chaque
    projet (humatheque serve)."""
    from contextlib import asynccontextmanager

    from humatheque.application.planificateur import Planificateur
    from humatheque.application.projets import Registre

    if application is None:
        reg = Registre()
    elif isinstance(application, Registre):
        reg = application
    else:
        reg = Registre.unique(application)
    plans: dict[str, Planificateur] = {}

    def plan_de(ident: str) -> Planificateur:
        if ident not in plans:
            plans[ident] = Planificateur(reg.application(ident))
            if planificateur:
                plans[ident].demarrer()
        return plans[ident]

    @asynccontextmanager
    async def cycle(_app: FastAPI):
        if planificateur:  # un planificateur par projet actif
            for p in reg.projets():
                plan_de(p.id)
        yield
        for p in plans.values():
            p.arreter()

    app = FastAPI(title="humatheque-catalogage", docs_url="/api/v1/docs", openapi_url="/api/v1/openapi.json",
                  lifespan=cycle)
    app.state.registre = reg
    app.state.planificateurs = plan_de
    from humatheque.web.auth import Authentification

    app.add_middleware(Authentification)
    app.mount("/static", StaticFiles(directory=str(ICI / "static")), name="static")

    from humatheque.web import api, pages, pages_regles

    app.include_router(pages.routeur)
    app.include_router(pages_regles.routeur)
    app.include_router(api.routeur, prefix="/api/v1")

    @app.exception_handler(Introuvable)
    async def _introuvable(request: Request, exc: Introuvable):
        # Lien vers un lot ou un dossier d'un autre projet : bascule sur ce projet (04/12)
        m = re.match(r"^/(lots|dossiers)/([A-Za-z0-9-]+)", request.url.path)
        if m and request.method == "GET" and not request.url.path.startswith("/api/"):
            ident = reg.projet_de(**({"lot_id": m.group(2)} if m.group(1) == "lots" else {"dossier_id": m.group(2)}))
            if ident and ident != projet_courant(request):
                from fastapi.responses import RedirectResponse

                r = RedirectResponse(str(request.url), status_code=303)
                r.set_cookie(COOKIE_PROJET, ident, max_age=3600 * 24 * 365, samesite="lax")
                return r
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": f"introuvable : {exc}"}, status_code=404)
        return gabarits.TemplateResponse(request, "erreur.html", {"message": f"Introuvable : {exc}"},
                                         status_code=404)

    @app.exception_handler(Conflit)
    async def _conflit(request: Request, exc: Conflit):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ActionImpossible)
    async def _impossible(request: Request, exc: ActionImpossible):
        if request.url.path.startswith("/api/"):
            details = [d.model_dump() if hasattr(d, "model_dump") else d for d in exc.details]
            return JSONResponse({"detail": str(exc), "marqueurs": details}, status_code=422)
        # Requête HTMX : le texte est affiché par le bandeau d'erreur global.
        if request.headers.get("HX-Request"):
            return HTMLResponse(str(exc), status_code=422)
        return gabarits.TemplateResponse(request, "erreur.html", {"message": str(exc)}, status_code=422)

    return app
