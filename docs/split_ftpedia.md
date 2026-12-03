# `split_ftpedia.py` — extraction d'un numéro ft:pedia

## Rôle

Découpe un PDF de la revue **ft:pedia** en articles, puis extrait pour chaque
article :

1. un **PDF autonome** (pages de l'article) ;
2. un **Markdown allemand** (texte, images, tableaux, listes, notes, formules) ;
3. les **images** dans `images/` (figures recollées) ;
4. optionnellement, une **traduction** `<article>.<lang>.md`.

Le script utilise la table des matières (signets de niveau 1) pour délimiter
les articles.

## Utilisation

```bash
# Le PDF du dossier (avertit s'il y en a plusieurs)
python3 split_ftpedia.py

# PDF explicite
python3 split_ftpedia.py --pdf ftpedia-2026-1.pdf

# Extraction + traduction française via DeepL (deux clés, bascule auto)
python3 split_ftpedia.py --pdf ftpedia-2026-1.pdf --translate \
    --engine deepl --deepl-key deeplkey.txt deeplkey1.txt

# Traduction différée : ne traduit que les .md existants
python3 split_ftpedia.py --translate-only --name ftpedia-2026-1 \
    --engine deepl --deepl-key deeplkey.txt deeplkey1.txt

# Autre langue cible
python3 split_ftpedia.py --pdf ftpedia-2026-1.pdf --translate --to en
```

## Options

| Option | Défaut | Description |
|---|---|---|
| `--pdf` | seul `*.pdf` du dossier | PDF source. |
| `--out` | `output` | Racine de sortie. |
| `--name` | nom du PDF | Nom du dossier du numéro (tirets conservés). |
| `--min-page` | `4` | Première page (1-based) considérée comme article (ignore couverture/édito/sommaire). |
| `--dpi` | `300` | Résolution de rendu des figures recollées. |
| `--math-engine` | `heuristic` | `auto`, `heuristic` ou `pix2tex`. |
| `--translate` | désactivé | Produit les traductions. |
| `--translate-only` | désactivé | Traduit les `.md` existants sans refaire PDF/images. |
| `--engine` | `azure` | `azure`, `deepl`, `argos`, `libre`. |
| `--from` | `de` | Langue source ; `auto` la détecte pour chaque document (allemand ou anglais). |
| `--to` | `fr` | Langue cible. |
| `--force-translate` | désactivé | Retraduit même si le fichier existe. |
| `--azure-params` | aucun | Fichier de paramètres Azure optionnel (`endpoint`, `location`, `to_lang`). |
| `--azure-key` | `azurekey.txt` | Clé Azure. |
| `--deepl-key` | `deeplkey.txt` | Un ou plusieurs fichiers de clé DeepL (bascule auto). |
| `--libre-url` | aucun | Endpoint LibreTranslate. |
| `--libre-key` | `librekey.txt` | Clé LibreTranslate (optionnelle). |
| `--ollama-url` | `http://127.0.0.1:11434` | Endpoint Ollama (local ou tunnel SSH). |
| `--ollama-model` | `mistral-small3.1:24b` | Modèle Ollama utilisé. |
| `--ollama-ctx` | `24576` | Contexte (prompt + réponse). |
| `--ollama-timeout` | `1800` | Délai HTTP maximal par requête (s). |
| `--ollama-num-predict` | `12000` | Nombre maximal de tokens générés. |
| `--ollama-block-chars` | `5000` | Taille approximative des blocs traduits. |
| `--no-fallback` | désactivé | Ne pas basculer sur DeepL si Ollama échoue. |

## Structure de sortie

```
output/<magazine>/
    pdf/
        <NN_slug>.pdf
    articles/<NN_slug>/
        <NN_slug>.md
        <NN_slug>.fr.md        # si traduction
        images/fig_XX.png
```

Les métadonnées des PDF d'articles sont renseignées :
`Title = "<catégorie>: <titre>"`, `Author`, `Subject = "ft:pedia"`.

## Traitement interne

### Découpage

- Articles = entrées de niveau 1 de la table des matières, à partir de
  `--min-page`. Les entrées partageant une page sont regroupées.
- Si le PDF **n'a aucun signet**, la table est reconstruite à partir de la page
  imprimée « Inhalt » (titres + points de suite + numéro de page, y compris les
  titres sur deux lignes).
- Chaque PDF d'article va de sa page de début à la page précédant l'article
  suivant.

### Ordre de lecture (2 colonnes)

- Les éléments qui traversent toute la largeur (titres, figures pleine largeur)
  servent de séparateurs.
- Dans chaque bande : colonne gauche de haut en bas, puis colonne droite.

### Paragraphes coupés

Un paragraphe est recollé avec le suivant lorsque :

- il ne se termine pas par une ponctuation de fin de phrase, **et**
- la suite commence par une minuscule, **ou** on change de page, **ou** on
  change de colonne, **ou** une illustration (figure/tableau) s'est intercalée,
  **ou** l'écart vertical entre les deux blocs est inférieur à 2 pt.

Le dernier critère traite le **texte qui suit le contour d'une illustration** :
l'extracteur découpe alors un même paragraphe en plusieurs blocs collés les uns
aux autres, souvent avec une majuscule (nom allemand) au début du bloc suivant.

Les marques de gras/italique coupées par ces ruptures sont fusionnées
(`**a** **b**` → `**a b**`).

### Césures et traits d'union

À un saut de ligne, un `-` final est traité comme :

- **césure** (trait supprimé) quand la suite est en minuscule : `funk-` +
  `tioniert` → `funktioniert` ;
- **trait d'union réel** (conservé) quand la suite est en majuscule
  (`Silberling-` + `Gehäuses`), quand le dernier segment contient un chiffre
  (`3D-`, `6-`, `2000-`), quand il s'agit d'une unité (`mm-`), d'un chemin ou
  d'une URL (`machine-` + `learnung-user/…`) ;
- **trait suspendu** (conservé avec une espace) devant une conjonction :
  `Rot-` + `und` → `Rot- und` ;
- **tiret espacé** (conservé avec espaces) quand le `-` est un jeton isolé :
  `100 -` + `400` → `100 - 400`.

### Figures

- Les tuiles d'image contiguës (même bord X, Y jointif) sont regroupées : une
  figure découpée en bandes est exportée d'un seul tenant.
- Rendu de la zone recollée à `--dpi`.

### Texte au contour d'une illustration (prototype)

Certaines pages composent le texte autour du **contour** d'un modèle (le texte
est dessiné par-dessus le fond blanc de l'image, avec un retrait qui suit la
silhouette). L'extracteur détecte ces pages et émet un bloc particulier.

- **Détection** : figure dont le bord gauche est sur la marge, située en haut de
  la zone de texte, et qui recouvre au moins 10 % d'un bloc de texte. Seules
  les figures à gauche et en haut sont traitées pour l'instant.
- **Texte** : tous les blocs de texte de la zone sont fusionnés en un seul
  paragraphe (les titres sont laissés dans le flux, en gras).
- **Profil** : pour chaque ligne, on interpole la position `x` des lignes
  source (regroupées par `y`, la plus à gauche l'emporte) ; le résultat est une
  liste de retraits en points, plus deux lignes pour la bande de légende, puis
  `0` pour revenir à pleine largeur.
- **Image** : le PDF stocke parfois toute la zone (texte compris) comme un
  raster. La figure est donc reconstruite depuis les XObjects, puis les
  rectangles des lignes de texte sont **blanchis** pour ne garder que le
  modèle.
- **Sortie** : une directive remplace l'image et sa légende :

  ```
  <!-- ftpedia-flow: image=images/fig_03.png width=365.8pt height=638.9pt
       indent=270.6pt,279.7pt,… caption="Abb. 3: …" -->
  ```

  suivie du paragraphe à composer.

### Tableaux

- Détectés sur les pages comportant de nombreuses lignes vectorielles.
- Reconstruction par mots + écarts horizontaux (gère les en-têtes fusionnés),
  rendus en tableaux Markdown.
- Légendes `Tab.`/`Tabelle` rattachées.

### Listes

- Puces (`\uf0b7`, `•`, `▪`…) → listes `-`.
- Listes numérotées `1.`/`1)` → listes ordonnées, avec contrainte de séquence
  (1, puis +1) pour éviter les faux positifs (`15)`…).

### Code

- Lignes entièrement dans une police monospace (`Courier`, `Consolas`,
  `DejaVuSansMono`, `LiberationMono`, `Menlo`, `Monaco`, etc.) → bloc de code
  (fenced code block).
- Les numéros de ligne isolés (`9`, `440`…) sont recollés au début de
  l'instruction suivante ; dans un listing numéroté, une ligne sans numéro est
  une continuation et rejoint la ligne précédente.
- Les commentaires `//` coupés par la largeur de colonne du PDF sont recollés
  sur une seule ligne (une continuation n'a pas de marqueur d'instruction).
- Spans monospace inline dans la prose → code inline (entre accents graves).

### Liens

- Annotations URI → liens Markdown `[texte](url)`.

### Notes de bas de page

- Zone de notes délimitée par un court filet horizontal ; texte en petite
  police ; appel en exposant → `[^n]` et définitions `[^n]: …`.

### Formules mathématiques

- Blocs en police **CambriaMath** (les numéros d'équation `(n)` en police texte
  sont ignorés pour la détection).
- Exposants/indices → `^{…}` / `_{…}`.
- Fractions reconstruites via les barres horizontales.
- Racines reconstruites via le **vinculum** (trait au-dessus du radicande).
- Numéros d'équation conservés en `\tag{n}`.
- Les **mots en clair** contenus dans une formule (souvent des noms de
  grandeurs allemands, p. ex. `Drehwinkel`, `Impulse pro Umdrehung`) sont
  traduits et placés dans `\text{…}` pour un rendu droit dans la langue cible.
  Les indices/exposants (`_{…}`, `^{…}`) et les groupes `\text`/`\mathrm`
  existants sont laissés intacts (identifiants, unités).
- Option `--math-engine pix2tex` : OCR LaTeX sur les zones détectées, avec
  repli sur la reconstruction géométrique si le résultat est douteux.

### Métadonnées d'article

- **Catégorie** : petite ligne non grasse du bloc de titre.
- **Auteur** : bloc court en sans-serif entre le titre et le chapô.
- Écrits en tête du Markdown (`**Kategorie:**`, `**Autor:**`) et dans les
  métadonnées PDF.
- Le titre est apparié de façon robuste entre table des matières et page
  imprimée (césures/espaces ignorés).

### Traduction

- Moteurs : `azure`, `deepl`, `argos` (hors-ligne), `libre`, `ollama`.
- `--from auto` détecte la langue source de chaque document (allemand ou
  anglais) par un jeu de mots fréquents ; sinon `--from` impose la langue.
- DeepL : plusieurs fichiers de clé possibles ; bascule automatique si une clé
  est épuisée (`456`), invalide (`401`/`403`) ; endpoint `api-free` si la clé
  finit par `:fx`.
- `ollama` : traduction **par blocs de ~5 000 caractères** (et non segment par
  segment). Le texte est protégé (code, maths, images, notes, code inline,
  directives `ftpedia-flow`) et les **cibles de liens** sont masquées par des
  jetons `@@U<n>@@` : la table `@@U<n>@@ → cible` est conservée dans l'ordre du
  document. Le modèle voit donc `[ancre](@@U12@@)` et ne recopie jamais une URL.
  Chaque bloc est envoyé à `POST /api/generate` (température 0) puis validé :
  - `done_reason` = `stop` ;
  - toutes les sentinelles `@@K<n>@@` du bloc présentes ;
  - jetons `@@U<n>@@` manquants signalés pour le rappel ;
  - structure identique (lignes de tableau, notes, titres, listes) ; le nombre
    de liens est réparé après assemblage.
  Après traduction, `repair_broken_links` reconstruit les liens dont Mistral a
  cassé la syntaxe (jeton isolé, parenthèses déplacées) et réinsère les liens
  perdus en fin de ligne, avec une ancre retraduite. `reinject` réécrit ensuite
  chaque cible depuis la table : les jetons encore présents sont appariés par
  identité (ordre libre), les autres cibles reçoivent les URL restantes dans
  l'ordre. Validation finale : nombre de liens et multiensemble des URL
  identiques à la source.
  En cas d'écart : rappel ciblé, puis découpage du bloc ; après échec, **bascule
  automatique sur DeepL** (`--no-fallback` pour la désactiver). Validation
  structurelle finale sur l'article entier ; aucune sortie corrompue n'est
  écrite. Métadonnées normalisées après traduction ; légendes `ftpedia-flow` et
  mots des formules traduits en chaînes courtes. Garder le glossaire **court**.
  Exemple : `ssh -fN m66` (tunnel) puis
  `python3 split_ftpedia.py --translate-only --name ftpedia-2023-3 --engine ollama`.
- La syntaxe Markdown est protégée : liens, gras/italique, tableaux, code,
  notes et formules ne sont pas altérés.
- Le nom d'auteur n'est jamais traduit.
- Les libellés deviennent spécifiques à la langue (`Auteur :`, `Catégorie :`).
- Quotas : Azure F0 = 2 M car./mois + 2 M car./heure ; DeepL Free =
  500 000 car./mois. Les erreurs de quota sont signalées proprement.

## Limites connues

- Les tableaux « composites » (captures d'écran dans les cellules) ne sont pas
  reconstruits comme tableaux : leurs images restent des figures séparées.
- Un grand tableau coupé par des sauts de page dans le PDF produit plusieurs
  tableaux Markdown successifs.
- La police mathématique du PDF LaTeX n'est pas encore fixée (Computer Modern
  par défaut, non-Microsoft).
- Les notes situées dans des cellules de tableau ne sont pas traitées finement.
- Après modification du script, les `.md` régénérés doivent être retraduits
  pour les articles concernés.
