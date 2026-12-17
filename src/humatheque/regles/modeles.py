"""Modèles des règles de catalogage (SPEC §7, §8) : variables, pipeline (étapes et
arbre de décision sur les codes renvoyés par les API), notice structurée (un modèle complet par type de notice, décision du 04/12).

Les fichiers YAML sont validés à la lecture ; aucune expression : les
conditions sont des nœuds d'arbre, les zones des objets configurables.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Variable(BaseModel):
    model_config = ConfigDict(extra="allow")

    nom: str
    source: str = ""
    type: Literal["texte", "personne", "organisme"] = "texte"
    liste: bool = False
    disponible: bool = True
    transformation: str = Field("", description="ce que fait le démonstrateur entre le prompt et la notice")
    description: str = ""
    # Numérotation (numero_nnt, décision du 16/12) : premier numéro et condition d'attribution
    # sur les valeurs du pipeline (ex. {ephe: oui}), comme un nœud `si`
    debut: int | None = Field(None, description="numéro incrémental : premier numéro attribué")
    si: dict[str, str | list[str]] | None = Field(None, description="condition d'attribution (valeurs du pipeline)")


# ------------------------------------------------------------------ pipeline (étapes et arbre de décision)
Resultat = Literal["stop", "stop à reprendre", "conversion", "poursuite", "poursuite avec alerte",
                   "poursuite à reprendre", "création"]
# Ordre des étapes du pipeline (décision du 11/11) : l'ordre du fichier fait foi à
# l'intérieur de chaque groupe ; les groupes se suivent toujours dans cet ordre
# (vérifications avant la notice à produire, enrichissements après, création à la fin).
# Le type de document (décision du 16/12) forme un groupe à lui seul, toujours en tête.
GROUPES_ETAPES: list[list[str]] = [["type"], ["provenance", "alma", "sudoc"], ["idref", "dewey"], ["creation"]]

RESULTATS: dict[str, str] = {
    "stop": "le traitement s'arrête : rien à faire (terminé)",
    "stop à reprendre": "le traitement s'arrête pour une vérification manuelle (à reprendre)",
    "conversion": "la notice Sudoc trouvée est convertie (notice cible), puis le traitement s'arrête (terminé)",
    "poursuite": "le traitement passe à l'étape suivante",
    "poursuite avec alerte": "le traitement continue ; une alerte est ajoutée au dossier",
    "poursuite à reprendre": "le traitement continue ; le document sera à reprendre (vérification manuelle)",
    "création": "la notice est créée (notice cible)",
}
Valeurs = str | list[str]


def _texte(x: Any) -> str:
    """Valeur d'un nœud : un booléen YAML (true) s'écrit comme le code de l'API (« true »)."""
    return ("true" if x else "false") if isinstance(x, bool) else str(x)


def _valeurs(v: Any) -> Any:
    if v is None:
        return {}
    if isinstance(v, dict):
        return {str(k): ([_texte(y) for y in x] if isinstance(x, list) else _texte(x)) for k, x in v.items()}
    return v


class Noeud(BaseModel):
    """Un nœud de l'arbre : conditions (`si` : ET entre variables, OU entre valeurs ;
    `sauf` : valeurs exclues), puis soit des sous-branches, soit un résultat."""

    model_config = ConfigDict(extra="forbid")

    si: dict[str, Valeurs] = Field(default_factory=dict)
    sauf: dict[str, Valeurs] = Field(default_factory=dict)
    branches: list[Noeud] = Field(default_factory=list)
    sinon: Noeud | None = Field(None, description="aucune sous-branche ne correspond")
    resultat: Resultat | None = None
    notice: str | None = Field(None, description="conversion, création : modèle de notice cible")
    motif: str | None = None
    alerte: str | None = Field(None, description="poursuite avec alerte : texte de l'alerte")

    _si = field_validator("si", "sauf", mode="before")(classmethod(lambda cls, v: _valeurs(v)))

    @staticmethod
    def liste(v: Valeurs) -> list[str]:
        return [v] if isinstance(v, str) else list(v)

    def correspond(self, valeurs: dict[str, Any]) -> bool:
        def egal(var: str) -> Any:
            x = valeurs.get(var)
            return None if x is None else str(x)
        return (all(egal(k) in self.liste(v) for k, v in self.si.items())
                and not any(egal(k) in self.liste(v) for k, v in self.sauf.items()))

    @property
    def condition(self) -> str:
        """Condition en clair : « status = a OU b ET EPHE = oui SAUF … »."""
        parties = [f"{k} = {' OU '.join(self.liste(v))}" for k, v in self.si.items()]
        parties += [f"SAUF {k} = {' OU '.join(self.liste(v))}" for k, v in self.sauf.items()]
        return " ET ".join(parties) or "toujours"

    @property
    def texte_resultat(self) -> str:
        if not self.resultat:
            return ""
        r = self.resultat.upper() if self.resultat in ("stop", "poursuite", "conversion", "création") else \
            self.resultat.replace("stop", "STOP").replace("poursuite", "POURSUITE")
        if self.notice:
            r += f" {self.notice}" + (" puis STOP" if self.resultat == "conversion" else "")
        return r


class EtapePipeline(BaseModel):
    """Une étape du pipeline : variables lues (codes renvoyés par l'API) et arbre."""

    model_config = ConfigDict(extra="forbid")

    id: str
    libelle: str
    source: str = ""
    variables: dict[str, list[str]] = Field(default_factory=dict, description="variable → valeurs possibles")
    branches: list[Noeud] = Field(default_factory=list)
    sinon: Noeud = Field(default_factory=lambda: Noeud(resultat="stop à reprendre", motif="cas non prévu"))
    note: str = ""


class FamilleAlerte(BaseModel):
    """Famille d'alertes (regles/alertes.yaml) : libellé affiché, montrée ou non."""

    model_config = ConfigDict(extra="forbid")

    libelle: str
    afficher: bool = True


# ---------------------------------------------------------------- scripts de conversion
# Décision du 03/12 : une conversion de notice Sudoc est un script, liste ordonnée
# d'opérations sur les lignes de la notice (format WinIBW), sur le modèle des scripts
# de l'Abes ; pas de mapping champ à champ. Verbes et forme de leur valeur :
VERBES_CONVERSION: dict[str, str] = {
    "supprimer": "liste de zones supprimées (toutes leurs occurrences) ; « 9XX » : toutes les 9..",
    "modele": "liste de zones produites par le modèle de notice cible avec les variables du dossier "
              "(remplacent celles de la source) : « [100, 214, 215] »",
    "ajouter": "ligne ajoutée (« 455 ##$0{ppn_source} », « 100 0#$a{a_completer: Année d'édition} », "
               "« 328 #0$d{variable: annee} »)",
    "ajouter_si_absente": "ligne ajoutée si sa zone est absente ({nnt} : NNT attribué seulement dans ce cas)",
    "remplacer": "{zones: [...], texte, par} : remplacement de texte dans ces zones (toutes si omis)",
    "renumeroter": "{ancienne: nouvelle} : changement d'étiquette (702: 701)",
    "retirer": "{zone, texte} : texte retiré de la zone",
    "prefixer": "{zones: [...], texte} : texte inséré après les indicateurs",
    "position": "{zone, sous_zone, positions: \"4-7\", de, par} : code changé dans une sous-zone codée (105 $a)",
    "retirer_autorite": "{zones: [...], ppn} : retire le lien $3<ppn> et le libellé qui le suit",
    "verifier": "point à vérifier par le catalogueur, sans modification",
    "a_faire": "action hors outil (dans WinIBW), affichée au dossier",
}


def _zone(v: Any) -> str:
    """Étiquette de zone : « 001 » ; un entier YAML (1, 702) est complété à 3 chiffres ;
    « 9XX » (X : n'importe quel chiffre) est gardé tel quel."""
    v = str(v).upper()
    return v if "X" in v else v.zfill(3)


class Operation(BaseModel):
    verbe: str
    valeur: Any

    @model_validator(mode="before")
    @classmethod
    def _depuis_yaml(cls, v: Any) -> Any:
        if isinstance(v, dict) and set(v) - {"verbe", "valeur"}:
            if len(v) != 1:
                raise ValueError("une opération = un seul verbe")
            (verbe, valeur), = v.items()
            v = {"verbe": verbe, "valeur": valeur}
        verbe, valeur = v.get("verbe"), v.get("valeur")
        if verbe not in VERBES_CONVERSION:
            raise ValueError(f"verbe inconnu « {verbe} » ({', '.join(VERBES_CONVERSION)})")
        if verbe in ("supprimer", "modele"):
            valeur = [_zone(z) for z in (valeur if isinstance(valeur, list) else [valeur])]
        elif verbe in ("ajouter", "ajouter_si_absente"):
            if not isinstance(valeur, str) or len(valeur) < 4 or valeur[3] != " ":
                raise ValueError(f"{verbe} : ligne « ZZZ II$a… » attendue")
        elif verbe == "renumeroter":
            if not isinstance(valeur, dict) or not valeur:
                raise ValueError("renumeroter : {ancienne: nouvelle} attendu")
            valeur = {_zone(a): _zone(b) for a, b in valeur.items()}
        elif verbe == "position":
            if not isinstance(valeur, dict) or not all(valeur.get(k) for k in ("zone", "positions", "de", "par")):
                raise ValueError("position : clés zone, positions (« 4-7 »), de, par attendues")
            debut, _, fin = str(valeur["positions"]).partition("-")
            valeur = {**valeur, "zone": _zone(valeur["zone"]), "sous_zone": str(valeur.get("sous_zone") or "a"),
                      "debut": int(debut), "fin": int(fin or debut)}
        elif verbe == "retirer_autorite":
            if not isinstance(valeur, dict) or not valeur.get("ppn"):
                raise ValueError("retirer_autorite : clé ppn attendue")
            valeur = {**valeur, "ppn": str(valeur["ppn"]), "zones": [_zone(z) for z in valeur.get("zones") or []]}
        elif verbe in ("remplacer", "retirer", "prefixer"):
            if not isinstance(valeur, dict) or not valeur.get("texte"):
                raise ValueError(f"{verbe} : clé texte attendue")
            if verbe == "remplacer" and "par" not in valeur:
                raise ValueError("remplacer : clé par attendue")
            if verbe == "retirer" and not valeur.get("zone"):
                raise ValueError("retirer : clé zone attendue")
            valeur = {**valeur, "zones": [_zone(z) for z in (valeur.get("zones") or ([valeur["zone"]] if valeur.get("zone") else []))]}
        elif not isinstance(valeur, str) or not valeur.strip():
            raise ValueError(f"{verbe} : texte attendu")
        return {"verbe": verbe, "valeur": valeur}

    def texte(self) -> str:
        v = self.valeur
        if self.verbe == "supprimer":
            return "supprimer " + ", ".join(v)
        if self.verbe == "modele":
            return "zones du modèle de notice cible : " + ", ".join(v)
        if self.verbe == "renumeroter":
            return "renuméroter " + ", ".join(f"{a} → {b}" for a, b in v.items())
        if self.verbe == "remplacer":
            return f"remplacer « {v['texte']} » par « {v['par']} »" + (f" dans {', '.join(v['zones'])}" if v["zones"] else "")
        if self.verbe == "retirer":
            return f"retirer « {v['texte']} » de {', '.join(v['zones'])}"
        if self.verbe == "prefixer":
            return f"préfixer {', '.join(v['zones'])} par « {v['texte']} »"
        if self.verbe == "position":
            return f"{v['zone']} ${v['sous_zone']} positions {v['debut']}-{v['fin']} : code « {v['de']} » → « {v['par']} »"
        if self.verbe == "retirer_autorite":
            return f"retirer le lien $3{v['ppn']} et son libellé" + (f" dans {', '.join(v['zones'])}" if v["zones"] else "")
        libelles = {"ajouter": "ajouter", "ajouter_si_absente": "ajouter si absente", "verifier": "à vérifier",
                    "a_faire": "à faire dans WinIBW"}
        return f"{libelles[self.verbe]} : {v}"


class ScriptConversion(BaseModel):
    """`regles/conversions/<id>.yaml` : conversion vers une notice cible, quand les valeurs de
    la décision (type, ephe, status, thesis_state…) correspondent à `quand`."""

    id: str
    libelle: str = ""
    origine: str = Field("", description="d'où vient le script (ex. script Abes)")
    statut: str = Field("à valider", description="validé | à valider")
    notice: str = Field(description="modèle de notice cible, comme dans le pipeline")
    quand: dict[str, Any] = Field(default_factory=dict, description="valeurs de la décision (une valeur ou une liste)")
    operations: list[Operation]
    fichier: str = ""

    def correspond(self, faits: dict[str, Any]) -> bool:
        for k, v in self.quand.items():
            admis = v if isinstance(v, list) else [v]
            if faits.get(k) not in admis:
                return False
        return True


class Regles(BaseModel):
    """Règles chargées, avec leur provenance et leur version."""

    variables: dict[str, Variable]
    communes: dict[str, list[str]] = Field(default_factory=dict, description="variables lues à toutes les étapes")
    etapes: dict[str, EtapePipeline] = Field(default_factory=dict, description="pipeline, dans l'ordre")
    notices: dict[str, "ModeleNotice"] = Field(default_factory=dict, description="modèles de notice (regles/notice/)")
    alertes: dict[str, FamilleAlerte] = Field(default_factory=dict, description="familles d'alertes affichées")
    conversions: dict[str, ScriptConversion] = Field(default_factory=dict, description="scripts de conversion")

    emplacement: str = Field(description="dossier des règles")
    horodatage: datetime
    empreinte: str = Field(description="SHA-256 (12 caractères) des fichiers de règles")
    avertissements: list[str] = Field(default_factory=list)
    textes: dict[str, str] = Field(default_factory=dict, description="chemin relatif → texte YAML lu")

    @property
    def profils(self) -> dict[str, "NoticeModele"]:
        """Notices-modèles, telles que les lit le générateur."""
        return {nom: m.modele() for nom, m in self.notices.items()}

    @property
    def version(self) -> str:
        return f"{self.horodatage:%Y-%m-%dT%H:%M:%SZ} {self.empreinte}"


# ------------------------------------------------------------------ notice structurée (modèles de notice)
SiAbsente = Literal["omettre", "repli", "verification"]


class Partie(BaseModel):
    """Morceau d'une valeur composée : texte fixe ou variable."""

    texte: str | None = None
    variable: str | None = None
    attribut: str | None = None


class SousZoneRegle(BaseModel):
    """Une sous-zone configurable. Sa valeur est d'un seul genre : constante,
    variable, composition (parties) ou autorité (rendu PPN / nom-prénom)."""

    model_config = ConfigDict(extra="forbid")

    code: str
    libelle: str = ""
    constante: str | None = None
    variable: str | None = None
    attribut: str | None = Field(None, description="forme (défaut), nom, prenom, ppn")
    parties: list[Partie] | None = Field(None, description="composition de textes et de variables")
    autorite: str | None = Field(None, description="variable personne / organisme rendue selon `rendu`")
    rendu: str | None = Field(None, description="mode de rendu d'autorité (défaut : celui du type)")
    prefixe: str = ""
    suffixe: str = ""
    liste: Literal["repeter", "joindre"] = Field("repeter", description="variable liste : une sous-zone par "
                                                 "valeur, ou valeurs jointes")
    separateur: str = ", "
    dernier: str | None = Field(None, description="séparateur avant la dernière valeur (défaut : separateur)")
    si_absente: SiAbsente = "omettre"
    repli: str | None = None
    remarque: str | None = None

    @field_validator("code", "constante", "repli", mode="before")
    @classmethod
    def _chaine(cls, v: Any) -> Any:
        return None if v is None else str(v)

    @property
    def genre(self) -> str:
        if self.autorite:
            return "autorite"
        if self.parties:
            return "composition"
        if self.variable:
            return "variable"
        if self.constante is not None:
            return "constante"
        return "vide"

    def variables(self) -> list[str]:
        if self.autorite:
            return [self.autorite]
        if self.parties:
            return [p.variable for p in self.parties if p.variable]
        return [self.variable] if self.variable else []

    @property
    def presence(self) -> str:
        """Résumé lisible : toujours, si renseignée, repli, vérification."""
        if self.genre == "constante":
            return "toujours"
        if self.si_absente == "repli":
            return f"repli « {self.repli} » si absente"
        if self.si_absente == "verification":
            return "vérification si absente"
        return "si renseignée"


class ZoneRegle(BaseModel):
    """Une zone de notice : étiquette, indicateurs, sous-zones configurables."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    zone: str
    libelle: str = ""
    indicateurs: str | None = Field(None, description="2 caractères ; absent : zone de contrôle")
    sous_zones: list[SousZoneRegle] = Field(default_factory=list)
    priorite: int | None = None
    a_valider: bool = Field(False, alias="à_valider")
    actif: bool = Field(True, description="false : zone documentée mais non produite")
    remarque: str | None = None
    origine: str = Field("", description="modèle de notice de la zone (renseigné au chargement)")

    @field_validator("id", "zone", "indicateurs", mode="before")
    @classmethod
    def _chaine(cls, v: Any) -> Any:
        return None if v is None else str(v)

    @property
    def etiquette(self) -> str:
        return self.zone

    @property
    def statut(self) -> str:
        return "à valider" if self.a_valider else "validée"

    @property
    def trace(self) -> str:
        return f"{self.id} ({self.origine})" if self.origine else self.id

    def variables(self) -> list[str]:
        return [v for sz in self.sous_zones for v in sz.variables()]

    @property
    def iteree(self) -> str | None:
        """Variable d'autorité de la zone : une zone par élément."""
        return next((sz.autorite for sz in self.sous_zones if sz.autorite), None)

    def apercu(self) -> str:
        """Forme compacte, façon WinIBW, pour les listes : 200 1#$a‹titre_classement›…"""
        morceaux = []
        for sz in self.sous_zones:
            if sz.genre == "constante":
                v = sz.constante
            elif sz.genre == "autorite":
                v = f"‹{sz.autorite} : {sz.rendu or 'rendu du type'}›"
                morceaux.append(f"{v}")
                continue
            elif sz.genre == "composition":
                v = "".join(p.texte or f"‹{p.variable}›" for p in sz.parties or [])
            elif sz.genre == "variable":
                v = f"‹{sz.variable}{'.' + sz.attribut if sz.attribut else ''}›"
            else:
                v = ""
            morceaux.append(f"${sz.code}{sz.prefixe}{v}{sz.suffixe}")
        return f"{self.zone} {self.indicateurs or ''}{''.join(morceaux)}"


class ModeleNotice(BaseModel):
    """Modèle de notice (décision du 04/12, plus de socle commun) : toutes ses zones, champ
    par champ, et le rendu de ses autorités. Un fichier `regles/notice/<notice>.yaml` par
    modèle ; un nouveau modèle se crée en dupliquant un modèle existant."""

    model_config = ConfigDict(extra="forbid")

    notice: str
    libelle: str = ""
    description: str = ""
    rendus: dict[str, str] = Field(default_factory=dict, description="type (personne, organisme) → mode de rendu")
    zones: list[ZoneRegle] = Field(default_factory=list)
    fichier: str = ""

    def modele(self) -> "NoticeModele":
        return NoticeModele(profil=self.notice, libelle=self.libelle, fichier=self.fichier, zones=list(self.zones),
                            rendus=dict(self.rendus))


class NoticeModele(BaseModel):
    """Notice-modèle (ce que choisit une décision), lue par le générateur."""

    profil: str
    libelle: str = ""
    fichier: str = ""
    zones: list[ZoneRegle]
    rendus: dict[str, str] = Field(default_factory=dict)

    @property
    def variables(self) -> list[str]:
        return list(dict.fromkeys(v for z in self.zones if z.actif for v in z.variables()))


Regles.model_rebuild()
