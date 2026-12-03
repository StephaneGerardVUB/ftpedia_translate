# Handoff — ajouter un moteur Ollama local à `split_ftpedia.py`

Document destiné à l'IA qui maintient `split_ftpedia.py` / `md2latex.py`.
Il résume un banc d'essai réalisé **hors du projet**, dans
`~/Desktop/AI_OLLAMA/`, et spécifie l'intégration recommandée.

Ne pas se fier à des chiffres inventés : tout ce qui suit a été mesuré sur le
corpus réel de `~/Desktop/AI_testing_DS41_Test3/output/`.

---

## 1. Objectif

Remplacer DeepL (payant) par un modèle local servi par **Ollama**, sans
dépendance cloud, sans clé API, sans quota. Le matériel existe déjà :

| Élément | Valeur |
|---|---|
| Serveur | `m66.wn.iihe.ac.be` (IP privée `192.168.10.104`) |
| GPU | 1× RTX 3090, 24 576 MiB |
| Ollama | 0.34.0, `/usr/local/bin/ollama`, service systemd `ollama` |
| Modèle validé | `mistral-small3.1:24b` (24B, Q4_K_M, 15 GB, contexte 128K) |
| Écoute | `127.0.0.1:11434` uniquement |
| Accès depuis le laptop | tunnel SSH : `ssh -fN m66` → `http://127.0.0.1:11434` |
| Modèle déjà présent | `qwen3.8:27b` (17 GB) — ne tient pas en VRAM **avec** le 24B |

Contrainte : **m66 reste propre** — aucun script du projet n'y est installé ;
tout passe par l'API HTTP locale.

---

## 2. Résultats mesurés (5 articles, 13 numéros disponibles)

Corpus : 156 paires `.md` (allemand) / `.fr.md` (DeepL) dans
`~/Desktop/AI_testing_DS41_Test3/output/<numéro>/articles/<article>/`.

| Article | Taille DE | Temps | tok/s | chrF vs DeepL |
|---|---|---|---|---|
| `01_Camera_obscura` | 7 032 c | 72 s | 23,9 | 79,4 |
| `08_Modelle_steuern_mit_Python…` | 10 486 c | 51 s | 45,8 | 85,6 |
| `03_Farbenfrohe_und_flexible_I2C_Kabel` | 9 235 c | 51 s | 46,0 | 82,9 |
| `05_Getriebe_fur_Mecanum_Rader` | 11 091 c | 110 s | 47,4 | 83,1 |
| `05_Es_quietscht…_Orgel_Teil_4` | 24 782 c | 170 s | 43,7 | 86,2 |

Total : 62 626 caractères en 454 s. Structure Markdown **identique** sur les
5 articles (titres, 64 figures, bloc de code, 2 notes, 18 lignes de tableau,
listes). Aucun nombre, unité ou référence de pièce perdu.

`chrF` (similarité caractères 1–6-grammes avec DeepL, β=2) mesure la
proximité de surface, **pas** la qualité : une reformulation correcte fait
baisser le score. Ne pas l'utiliser comme critère d'acceptation unique.

### Points forts constatés vs DeepL

- phrases que le pipeline DeepL avait **tronquées** (« …ou en inversant… »)
  traduites complètement ;
- références de pièces replacées naturellement (« **La lentille fischertechnik
  203323** » vs « Le 203323 de lentille ») ;
- « camera obscura » conservé ; « Insulation-Displacement Contact » correct
  (DeepL : « Isolament-Déplacement ») ;
- cohérence terminologique sur document entier (pas de traduction ligne à ligne).

### Défauts constatés (à corriger par glossaire/relecture, pas par le pipeline)

- « DC3-Stecker » laissé en allemand et relation connecteur/fiche inversée ;
- calque « Cependant, halt : » pour « Doch halt: » ;
- préposition sautée : « quatre moteurs XS ou encodeurs » au lieu de
  « XS ou à encodeur » ;
- une note et deux URLs **supprimées** par le modèle sur l'article Mecanum →
  d'où l'exigence de validation des sentinelles (§ 4.5).

Aucun de ces défauts n'est bloquant pour un brouillon, mais **aucune sortie ne
doit être publiée sans relecture** — DeepL non plus (phrases tronquées dans la
référence).

---

## 3. Pourquoi l'architecture actuelle ne convient pas telle quelle

`translate_markdown()` (ligne ~2236) découpe chaque ligne en segments
(`tr`, `link`, `bold`, `italic`, `bi`, `elink`, `lit`) puis `translate_texts()`
envoie ces **fragments courts** par lots (`MAX_BATCH_ITEMS=100`,
`MAX_BATCH_CHARS=45000`).

C'est le mode « ligne à ligne » : le modèle ne voit jamais une phrase entière
avec son contexte. C'est précisément ce qui produit les défauts de DeepL
observés (phrases coupées, références de pièces disloquées, terminologie
incohérente).

**Conséquence :** brancher Ollama comme 5e entrée du dictionnaire `_translate_batch`
(ligne 2000) est trivial mais **gâche l'avantage du modèle**. Il faut un mode
« document ».

---

## 4. Spécification recommandée

### 4.1 CLI

```python
parser.add_argument("--engine", default="azure",
                    choices=["azure", "deepl", "argos", "libre", "ollama"], ...)
parser.add_argument("--ollama-url", default="http://127.0.0.1:11434",
                    help="Ollama endpoint (local or via SSH tunnel)")
parser.add_argument("--ollama-model", default="mistral-small3.1:24b")
parser.add_argument("--ollama-ctx", type=int, default=24576,
                    help="num_ctx (prompt + réponse)")
parser.add_argument("--ollama-timeout", type=int, default=1800,
                    help="HTTP timeout in seconds per request")
```

Aucune clé, aucun quota. `_USAGE` peut rester alimenté (requêtes/caractères)
pour information.

### 4.2 `build_translation_config()`

Ajouter une branche :

```python
elif engine == "ollama":
    config["endpoint"] = ollama_url or "http://127.0.0.1:11434"
    config["model"] = ollama_model or "mistral-small3.1:24b"
    config["ctx"] = ollama_ctx or 24576
    config["timeout"] = ollama_timeout or 1800
    config["_max_items"], config["_max_chars"] = 1, 10**9
    config["_label"] = f"Ollama {config['model']}"
```

`_document_mode = True` pour cet engine (voir 4.3).

### 4.3 Aiguillage

En tête de `translate_markdown()` :

```python
if config.get("_engine") == "ollama" and config.get("_document_mode"):
    return translate_markdown_ollama(md_path, config, force=force)
```

`translate_markdown_ollama()` produit le même fichier de sortie
(`md_path[:-3] + f".{lang}.md"`), respecte `force`, et réutilise :

- `translate_math_lines(lines, config)` — les phrases dans `$$…$$` restent
  traitées par le moteur « segments » (`_ollama_translate` sur des chaînes
  courtes, c'est adapté) ;
- `meta_label()` et `META_RE` pour les lignes `**Kategorie:**` / `**Autor:**`.

### 4.4 Protection du Markdown

Traduire le document entier impose de protéger ce que le modèle ne doit pas
toucher. Remplacer par des sentinelles `@@K1@@`, `@@K2@@`… **avant** l'envoi,
restaurer **après** :

| Type | Regex (ordre d'application) |
|---|---|
| blocs de code | <code>```.*?```</code> (<code>re.S</code>) |
| maths display | `\$\$.*?\$\$` (<code>re.S</code>) |
| images entières | `!\[[^\]]*\]\([^)]+\)` |
| notes | `\[\^\d+\]` (références **et** marqueur de définition) |
| code inline | <code>`[^`\n]+`</code> |
| cibles de liens | `\[([^\]]*)\]\(((?:[^()\n]|\([^()\n]*\))*)\)` → jeton `@@U<n>@@` pour le groupe 2 |

Les cibles de liens sont masquées par `@@U<n>@@` et conservées dans une table
ordonnée. Après traduction, `repair_broken_links` reconstruit les liens dont le
modèle a cassé la syntaxe (ou réinsère un lien perdu en fin de ligne, avec une
ancre retraduite), puis `reinject` réécrit chaque cible depuis la table :
appariement par jeton quand il a survécu, sinon par position. Le modèle n'a donc
jamais à recopier une URL.

Les sentinelles doivent être recopiées telles quelles ; c'est ce qui a été
validé sur les 5 articles.

Cas propres au projet, **non couverts** par ces regex :

- `<!-- ftpedia-flow: image=… caption="…" -->` : protéger tout le commentaire,
  puis traduire le `caption` dans une passe séparée (chaîne courte, via
  `translate_texts`) ;
- `\text{…}` dans les maths : déjà géré par `translate_math_lines` ;
- `**Kategorie:**` / `**Autor:**` : sortir ces deux lignes avant l'envoi et les
  réinjecter avec `meta_label()` ; **ne jamais traduire le nom d'auteur** ;
- numéros de début de ligne (`4 abgefragt.`) : risque de transformation en
  liste par le modèle → vérifier le nombre d'items de liste après coup.

### 4.5 Validation et reprise

Après chaque réponse :

1. `done_reason` doit valoir `stop` ; sinon, échec explicite (pas de sortie
   partielle) ;
2. toutes les sentinelles doivent être présentes ; sinon :
   - **essai 2** : même prompt + rappel ciblé
     `RAPPEL: recopie EXACTEMENT ces jetons … : @@N9@@, @@U21@@` ;
   - **essai 3** : découper le morceau en deux sur `\n\n` et traduire les
     deux moitiés (profondeur max 2) ;
   - au-delà : lever une erreur (le pipeline affiche « traduction échouée » et
     continue avec l'article suivant) ;
3. retirer un éventuel préambule (« Voici la traduction : »).

Ce mécanisme a évité une sortie corrompue sur l'article Mecanum.

### 4.6 Prompt système (verbatim, validé)

```text
Tu es un traducteur technique professionnel allemand → français, spécialisé
dans les documents fischertechnik (revue ft:pedia).

Règles impératives :
- Traduis le document ENTIER et fidèlement. Ne résume pas, n'ajoute rien, ne
  commente pas, ne mets ni préambule ni conclusion.
- Conserve exactement la structure Markdown : titres (#, ##), listes,
  gras/italique, citations (>), tableaux, lignes vides.
- Recopie les jetons de protection @@…@@ tels quels, au même endroit, sans les
  traduire ni les modifier.
- Conserve les unités, les nombres, les formules, les références de pièces
  (ex. 038, 1000-0) et les noms propres.
- « Abb. » → « Fig. » ; « Bild » → « figure » ; « Tabelle » → « tableau ».
- Vouvoiement systématique. Registre technique soutenu, phrases naturelles.
- Typographie française : espace avant : ; ! ? et à l'intérieur de « ».
- Corrige les erreurs OCR évidentes (mots collés, caractères parasites) sans
  changer le sens.

Terminologie imposée : Baustein → brique ; Grundbaustein → brique de base ;
Baukasten → kit de construction ; Getriebe → transmission ; Zahnrad → roue
dentée ; Ritzel → pignon ; Schnecke → vis sans fin ; Achse → axe ; Welle →
arbre ; Lager → palier ; Hebel → levier ; Übersetzung → rapport de
transmission ; Drehmoment → couple ; Beanspruchung → sollicitation ;
Festigkeit → résistance ; Werkstoff → matériau ; Zug → traction ; Druck →
compression ; Biegung → flexion ; Verdrehung → torsion ; Spule → bobine ;
Kondensator → condensateur ; Widerstand → résistance ; Schaltplan → schéma de
câblage ; Stromstärke → intensité ; Spannung → tension (électrique) /
contrainte (mécanique)
```

Le glossaire doit rester **court** (les longues listes diluent l'instruction) et
être complété au fil des articles (ex. `DC3-Stecker` → `connecteur DC3`,
`Schaltgetriebe` → `boîte de vitesses`).

### 4.7 Requête HTTP

`POST {endpoint}/api/generate`, corps :

```json
{
  "model": "mistral-small3.1:24b",
  "prompt": "<document protégé>",
  "system": "<prompt 4.6>",
  "stream": false,
  "options": {
    "num_ctx": 24576,
    "num_predict": 12000,
    "temperature": 0.2,
    "top_p": 0.9,
    "repeat_penalty": 1.05
  }
}
```

Réponse : `response`, `done_reason`, `eval_count`, `eval_duration`,
`prompt_eval_count`.

- **Toujours fixer `num_ctx`** : la valeur par défaut d'Ollama tronque les
  documents longs sans erreur.
- `num_predict` ≤ `num_ctx − tokens(prompt)` ; un article de 25 Ko ≈ 7,7 k
  tokens en entrée, ~8 k en sortie.
- Timeout HTTP ≥ 1 800 s (un 24B en Q4 met 50–170 s par article).

### 4.8 Découpage (si nécessaire)

Si `tokens(prompt) > 0.45 × num_ctx` : découper sur `^(?=## )`, puis sur
`\n\n` si une section reste trop longue, et concaténer dans l'ordre. Sur le
corpus actuel, aucun article ne dépasse (max ~7,7 k tokens pour 24 576 de
contexte) : le découpage est un filet de sécurité.

---

## 5. Critères d'acceptation

Rejouer un numéro complet sans toucher au PDF ni aux images :

```bash
python3 split_ftpedia.py --translate-only --engine ollama --name ftpedia-2026-3
```

Puis vérifier, pour chaque article, en comparant `<article>.md` (DE) et
`<article>.fr.md` (sortie) :

1. **structure identique** : nombre de titres, `![…]`, ```` ``` ````, `[^`,
   lignes `|`, items de liste ;
2. **aucune sentinelle résiduelle** (`@@`) ;
3. **nombres/unités/références de pièces** : tous les nombres du DE présents
   dans le FR après normalisation (séparateurs `.`/`,`/espace retirés) ;
4. **métadonnées** : `**Catégorie :**` / `**Auteur :**` localisés, nom d'auteur
   inchangé ;
5. **légendes de figures** (`caption=`) traduites, syntaxe du commentaire
   intacte ;
6. **aucun préambule** ni commentaire du modèle ;
7. comparaison qualitative au `.fr.md` DeepL existant sur 2–3 extraits.

Le script `~/Desktop/AI_OLLAMA/compare.py` implémente déjà 1, 3 et le calcul
chrF ; il peut servir de référence ou être adapté.

---

## 6. Pièges connus

- **VRAM** : `mistral-small3.1:24b` (15 GB) et `qwen3.8:27b` (17 GB) ne
  coexistent pas dans 24 Go. Ollama décharge/recharge (~10–90 s). Ne pas
  lancer deux traductions en parallèle.
- **Premier appel lent** : chargement du modèle (~90 s) ; ensuite
  `OLLAMA_KEEP_ALIVE=10m` le maintient. Un lot de plusieurs articles bénéficie
  de cet effet.
- **Tunnel** : `ssh -fN m66` (le `-N` fonctionne ici car il n'y a pas de
  `RemoteCommand`). Vérifier `curl -s 127.0.0.1:11434/api/version` avant de
  lancer un lot.
- **Accès à m66** : depuis vpn03, utiliser `root@192.168.10.104`. Le nom
  `m66.wn.iihe.ac.be` peut être réécrit par un snippet Puppet vers
  `m66.iihe.ac.be` (IPv6 publique) ; incident observé, commandes exécutées par
  erreur sur le gateway.
- **SELinux désactivé, firewalld inactif** sur m66 : ne jamais exposer
  `OLLAMA_HOST=0.0.0.0`, garder le tunnel.
- **Modèle de raisonnement** : `qwen3.8` consomme des tokens en « réflexion »
  et peut renvoyer une réponse vide avec `num_predict` faible — autre raison de
  préférer Mistral Small pour la traduction.
- **Notes de bas de page** : la typographie française insère une espace avant
  « : » (`[^1] :`), ce que pandoc ne reconnaît pas comme définition. Sans
  impact sur `split_ftpedia.py`, mais à savoir si un rendu HTML est ajouté.

---

## 7. Références (banc d'essai, hors projet)

Tout est dans `~/Desktop/AI_OLLAMA/` :

| Fichier | Rôle |
|---|---|
| `translate.py` | implémentation de référence : protection, prompt, retry, découpage |
| `compare.py` | chrF, structure, nombres, glossaire, rapport Markdown |
| `make_compare_html.py` | vue trois colonnes DE/DeepL/Mistral |
| `report.md` | résultats détaillés + 15 extraits côte à côte |
| `reference/de/`, `reference/deepl/` | copies des entrées utilisées |
| `out/` | les 5 traductions Mistral + `stats.jsonl` |

`translate.py` est volontairement autonome (stdlib + `urllib` uniquement) : il
peut être lu comme pseudo-code de l'intégration, à adapter au style de
`split_ftpedia.py` (`requests` y est déjà utilisé, cf. `_deepl_translate`).

---

## 8. Résumé pour l'IA

> Ajouter `--engine ollama` en **mode document** (et non comme 5e moteur de
> segments) : protéger code/maths/images/URLs/notes par sentinelles, envoyer le
> `.md` complet à `POST /api/generate` avec le prompt § 4.6 et
> `num_ctx=24576`, valider `done_reason` et la présence des sentinelles,
> reprendre avec rappel ciblé puis découpage, restaurer, réappliquer les
> conventions du projet (métadonnées, légendes `ftpedia-flow`, `translate_math_lines`).
> Aucune clé, aucun quota. Validation : `--translate-only --engine ollama`
> sur un numéro, structure et nombres identiques, zéro sentinelle résiduelle.
