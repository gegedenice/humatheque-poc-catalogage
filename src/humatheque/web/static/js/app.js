// Comportements globaux HTMX (SPEC §9.1) : jamais d'échec silencieux.
(function () {
  "use strict";
  function afficherErreur(message) {
    var bandeau = document.getElementById("bandeau-erreur");
    var texte = document.getElementById("bandeau-erreur-texte");
    if (!bandeau || !texte) return;
    texte.textContent = message;
    bandeau.hidden = false;
  }
  document.addEventListener("htmx:responseError", function (e) {
    var xhr = e.detail.xhr;
    var corps = (xhr.responseText || "").replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
    afficherErreur(corps ? corps.slice(0, 400) : "Erreur " + xhr.status + " sur " + e.detail.pathInfo.requestPath);
  });
  document.addEventListener("htmx:sendError", function () {
    afficherErreur("Le serveur ne répond pas. Vérifiez qu'il est démarré, puis réessayez.");
  });
  document.addEventListener("htmx:beforeRequest", function () {
    var bandeau = document.getElementById("bandeau-erreur");
    if (bandeau) bandeau.hidden = true;
  });
})();

// Composants d'interface (Material 3) : onglets, liste des fichiers déposés,
// valeur affichée des curseurs. Délégation sur le document : fonctionne aussi
// après une navigation hx-boost ou un rafraîchissement de fragment.
(function () {
  "use strict";
  // onglet choisi par conteneur (id) : réappliqué quand un fragment est remplacé
  var choix = {};

  function activer(onglet) {
    var conteneur = onglet.closest("[data-onglets]");
    if (!conteneur) return;
    conteneur.querySelectorAll('[role="tab"]').forEach(function (o) {
      var actif = o === onglet;
      o.setAttribute("aria-selected", actif ? "true" : "false");
      o.tabIndex = actif ? 0 : -1;
      var volet = document.getElementById(o.getAttribute("aria-controls"));
      if (volet) volet.hidden = !actif;
    });
    if (conteneur.id) choix[conteneur.id] = onglet.id;
  }

  document.addEventListener("click", function (e) {
    var onglet = e.target.closest('[data-onglets] [role="tab"]');
    if (onglet) activer(onglet);
    // lien vers un onglet (ex. pastille « exceptions à reprendre » de l'en-tête du dossier)
    // data-cible : élément vers lequel défiler ensuite (ex. carte d'une étape, bilan du dossier)
    var lien = e.target.closest("[data-ouvrir-onglet], [data-cible]");
    var cible = lien && document.getElementById(lien.getAttribute("data-ouvrir-onglet"));
    var element = lien && document.getElementById(lien.getAttribute("data-cible"));
    if (cible) activer(cible);
    if (element) {
      element.scrollIntoView({ behavior: "smooth", block: "start" });
    } else if (cible) {
      cible.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "nearest" });
      cible.focus({ preventScroll: true });
    }
  });
  document.addEventListener("keydown", function (e) {
    var onglet = e.target.closest('[data-onglets] [role="tab"]');
    if (!onglet || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
    var tous = Array.prototype.slice.call(onglet.parentElement.querySelectorAll('[role="tab"]'));
    var i = tous.indexOf(onglet) + (e.key === "ArrowRight" ? 1 : -1);
    var cible = tous[(i + tous.length) % tous.length];
    activer(cible);
    cible.focus();
  });
  document.addEventListener("htmx:load", function (e) {
    e.detail.elt.querySelectorAll("[data-onglets][id]").forEach(function (c) {
      var o = choix[c.id] && document.getElementById(choix[c.id]);
      if (o && c.contains(o)) activer(o);
    });
  });

  // liste des fichiers choisis sous la zone de dépôt
  document.addEventListener("change", function (e) {
    var champ = e.target;
    if (!champ.matches || !champ.matches('input[type="file"]')) return;
    var liste = document.querySelector('[data-liste-fichiers="' + champ.name + '"]');
    if (!liste) return;
    liste.textContent = "";
    var fichiers = Array.prototype.slice.call(champ.files || []);
    fichiers.slice(0, 30).forEach(function (f) {
      var li = document.createElement("li");
      li.className = "puce-contour h-8 text-[13px] font-mono";
      li.textContent = f.webkitRelativePath || f.name;
      liste.appendChild(li);
    });
    if (fichiers.length > 30) {
      var plus = document.createElement("li");
      plus.className = "text-[13px] text-sourdine self-center";
      plus.textContent = "+ " + (fichiers.length - 30) + " autre(s)";
      liste.appendChild(plus);
    }
  });

  // valeur d'un curseur à côté de son libellé
  document.addEventListener("input", function (e) {
    var c = e.target;
    if (!c.matches || !c.matches('input[type="range"]')) return;
    var sortie = c.closest("label") && c.closest("label").querySelector("[data-curseur-valeur]");
    if (sortie) sortie.textContent = Number(c.value).toFixed(2);
  });

  // Formulaires [data-suivi-modifs] : indicateur « modifications non enregistrées »
  // et confirmation avant de quitter la page sans enregistrer.
  var modifie = null;
  function suivre(e) {
    var f = e.target.form || e.target.closest && e.target.closest("form");
    if (!f || !f.hasAttribute("data-suivi-modifs") || e.target.name === "auteur") return;
    modifie = f;
    f.querySelectorAll("[data-indicateur-modifs]").forEach(function (i) { i.hidden = false; });
  }
  document.addEventListener("input", suivre);
  document.addEventListener("change", suivre);
  document.addEventListener("submit", function (e) { if (e.target === modifie) modifie = null; });
  window.addEventListener("beforeunload", function (e) {
    if (modifie && document.body.contains(modifie)) { e.preventDefault(); e.returnValue = ""; }
  });
})();

// Plage de lignes affichées d'un tableau (retour du 04/12) : double curseur premier /
// dernier document, boutons précédents / suivants / tout afficher. La taille de la
// plage est mémorisée dans le navigateur ; la position est gardée tant qu'on reste sur
// la page (rafraîchissements et filtres HTMX) et ramenée dans les bornes de la liste.
// Une ligne masquée est décochée et n'est pas cochée par « Tout cocher ».
(function () {
  "use strict";
  var CLE = "humatheque.plage";
  var debutCourant = 1;

  function taille() {
    try { return parseInt(localStorage.getItem(CLE), 10) || 10; } catch (e) { return 10; }
  }
  function memoriser(n) {
    try { localStorage.setItem(CLE, String(n)); } catch (e) { /* stockage indisponible */ }
  }
  function lignes(bloc) {
    var table = document.querySelector(bloc.getAttribute("data-plage-lignes"));
    return table ? table.querySelectorAll("tbody tr[data-ligne]") : [];
  }
  function appliquer(bloc, debut, fin) {
    var trs = lignes(bloc);
    var total = trs.length;
    if (!total) return;
    debut = Math.max(1, Math.min(debut, total));
    fin = Math.max(debut, Math.min(fin, total));
    var a = bloc.querySelector('[data-borne="debut"]');
    var b = bloc.querySelector('[data-borne="fin"]');
    a.max = b.max = total;
    a.value = debut;
    b.value = fin;
    var plage = bloc.querySelector(".double-curseur-plage");
    if (plage) {
      var pas = total > 1 ? 100 / (total - 1) : 0;
      plage.style.left = (debut - 1) * pas + "%";
      plage.style.width = (fin - debut) * pas + "%";
    }
    trs.forEach(function (tr, i) {
      tr.hidden = i < debut - 1 || i >= fin;
      if (tr.hidden) tr.querySelectorAll('input[type="checkbox"]').forEach(function (c) { c.checked = false; });
    });
    var sortie = bloc.querySelector("output");
    if (sortie) sortie.textContent = debut + " à " + fin + " sur " + total;
    var prec = bloc.querySelector('[data-plage="precedents"]');
    var suiv = bloc.querySelector('[data-plage="suivants"]');
    if (prec) prec.disabled = debut <= 1;
    if (suiv) suiv.disabled = fin >= total;
    debutCourant = debut;
  }
  function bornes(bloc) {
    return [parseInt(bloc.querySelector('[data-borne="debut"]').value, 10),
            parseInt(bloc.querySelector('[data-borne="fin"]').value, 10)];
  }
  function tout() {
    document.querySelectorAll("[data-plage-lignes]").forEach(function (bloc) {
      appliquer(bloc, debutCourant, debutCourant + taille() - 1);
    });
  }
  document.addEventListener("input", function (e) {
    var bloc = e.target.closest("[data-plage-lignes]");
    if (!bloc || !e.target.matches("[data-borne]")) return;
    var v = bornes(bloc);
    // les deux poignées ne se croisent pas : celle qu'on déplace pousse l'autre
    if (v[0] > v[1]) {
      if (e.target.getAttribute("data-borne") === "debut") v[1] = v[0]; else v[0] = v[1];
    }
    memoriser(v[1] - v[0] + 1);
    appliquer(bloc, v[0], v[1]);
  });
  document.addEventListener("click", function (e) {
    var bouton = e.target.closest("[data-plage]");
    if (!bouton) return;
    var bloc = bouton.closest("[data-plage-lignes]");
    var v = bornes(bloc), n = v[1] - v[0] + 1, total = lignes(bloc).length;
    var action = bouton.getAttribute("data-plage");
    if (action === "tout") { memoriser(total); appliquer(bloc, 1, total); return; }
    var debut = action === "suivants" ? Math.min(v[0] + n, Math.max(1, total - n + 1)) : Math.max(1, v[0] - n);
    appliquer(bloc, debut, debut + n - 1);
  });
  document.addEventListener("DOMContentLoaded", tout);
  document.addEventListener("htmx:afterSettle", tout);
  // navigation hx-boost vers une autre page : on repart du premier document
  document.addEventListener("htmx:beforeHistorySave", function () { debutCourant = 1; });
})();
