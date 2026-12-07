# ft:pedia — état du projet (handoff)

Ce fichier permet de reprendre le travail dans une nouvelle session opencode,
dans le même répertoire.

## Environnement

- Fedora Linux 43, Python 3.14.
- Python : `PyMuPDF` (fitz), `requests`, `Pillow`.
- TeX : XeLaTeX/LuaLaTeX, `fontspec`, `polyglossia`, `tabularx`, `longtable`,
  `ulem`, `caption`, `fancyhdr`, `listings`.
- Polices installées : **Arial, Times New Roman, Courier New** (paquet
  `msttcore-fonts-installer`) ; césure allemande via `texlive-hyphen-german`.
- Clés API (ne pas committer) :
  - `azurekey.txt` : Azure Translator — renvoie actuellement **401/401001**
    (clé invalide/expirée), donc inutilisable.
  - `deeplkey.txt` + `deeplkey1.txt` : DeepL Free. La 1re clé peut être
    épuisée ; le script bascule automatiquement sur la suivante.

## Fichiers

- `split_ftpedia.py` : PDF → PDF par article + `.md` allemand + images,
  traduction optionnelle `.fr.md`.
- `md2latex.py` : `.md` → `.tex` + PDF via `ftpedia_template/ftpedia.cls`.
- `ftpedia_template/ftpedia.cls` : classe LaTeX (maquette ft:pedia).
- `ftpedia_template/example.tex` / `.pdf` : exemple.
- `ftpedia-2025-1.pdf` … `ftpedia-2026-3.pdf` : 7 numéros sources.
- `output/<magazine>/` : résultats par numéro.
- `docs/` : documentation Markdown (`README.md`, `split_ftpedia.md`,
  `md2latex.md`, `ftpedia-cls.md`).

## Structure de sortie

```
output/<magazine>/
    pdf/                     # 1 PDF par article
    articles/<NN_titre>/
        <NN_titre>.md        # allemand
        <NN_titre>.fr.md     # français (si traduit)
        images/fig_XX.png
        <NN_titre>.tex       # généré par md2latex.py
        <NN_titre>.pdf       # PDF LaTeX compilé
```

## split_ftpedia.py — fonctionnalités

- Découpage via les signets de niveau 1 (`--min-page 4` par défaut) ; si le
  PDF n'a aucun signet, la page imprimée « Inhalt » est analysée.
- Ordre de lecture 2 colonnes ; recollage des paragraphes coupés par saut de
  page, changement de colonne, illustration ou écart vertical < 2 pt (texte
  qui suit le contour d'une image) ; fusion des gras/italiques coupés.
- Images : recollage des tuiles contiguës, rendu à `--dpi` (300 par défaut).
- Tableaux texte → tableaux Markdown.
- Listes à puces et numérotées (`-`, `1.`).
- Code (police Courier) → blocs ``` ; code inline en backticks ; commentaires
  `//` coupés par la colonne recollés.
- Gras / italique / gras-italique inline.
- Liens URI → `[texte](url)`.
- Notes de bas de page → `[^n]` + définitions `[^n]:`.
- Maths (CambriaMath) → LaTeX `$$ … $$` (fractions, racines via vinculum,
  exposants, `\tag{n}`), détection tolérante aux blocs mixtes. Les mots en
  clair des formules sont traduits et placés dans `\text{…}`.
- Métadonnées catégorie/auteur (lignes `**Kategorie:**`, `**Autor:**`).
- Titre : appariement robuste TOC/PDF (`title_key`).
- Traduction : `--translate --engine {azure,deepl,argos,libre,ollama}` ;
  DeepL multi-clés ; protection de la syntaxe Markdown ; quota géré ;
  `--from auto` détecte la langue source de chaque document (de/en).
- Moteur `ollama` (Mistral Small 3.1 24B local, mode **blocs**) :
  `ssh -fN m66` puis `--engine ollama` ; traduction par blocs de ~5 000
  caractères (`--ollama-block-chars`), température 0 ; sentinelles `@@K<n>@@`
  pour code/maths/images/notes/directives et `@@U<n>@@` pour les **cibles de
  liens** (table ordonnée, le modèle ne recopie jamais d'URL). Chaque bloc est
  contrôlé (sentinelles, jetons URL, structure : lignes de tableau/titres) ;
  rappel ciblé puis découpage. Après assemblage, les liens cassés ou perdus sont
  reconstruits avec une ancre retraduite, puis `reinject` réécrit les cibles
  depuis la table (appariement par jeton, sinon par position) et vérifie que le
  multiensemble des URL est identique à la source. Après échec, **bascule
  automatique sur DeepL** (`--no-fallback` pour la désactiver).
  Testé sur `2023-2/14` (174 liens) et `2025-4/05` (314 liens) : URL
  identiques, aucun jeton résiduel, y compris avec des liens dupliqués et des
  URL à parenthèses.
  Métadonnées normalisées après traduction ; légendes `ftpedia-flow` et mots
  des formules en chaînes courtes. Garder le glossaire **court**. Une coupure
  SSH est reprise (5 essais).
  Historique : `2023-1` 13/16 par Mistral, `2022-4` 7/12, `2022-3` 10/14 —
  les articles récalcitrants (tableaux, liens dupliqués) sont désormais
  détectés et retraduits automatiquement, sans corruption silencieuse.
  `2022-2` (16 articles) a été traité avec ce mode blocs + bascule ; parité
  complète sur les 16 articles.
- `--translate-only` : traduire les `.md` existants sans refaire PDF/images.

Commandes utiles :

```bash
# extraire un numéro (allemand seul)
python3 split_ftpedia.py --pdf ftpedia-2026-1.pdf

# extraire + traduire en français (DeepL, 2 clés)
python3 split_ftpedia.py --pdf ftpedia-2026-1.pdf --translate \
    --engine deepl --deepl-key deeplkey.txt deeplkey1.txt

# traduire plus tard les .md existants
python3 split_ftpedia.py --translate-only --name ftpedia-2026-1 \
    --engine deepl --deepl-key deeplkey.txt deeplkey1.txt

# tests du masquage/réinjection des URL (sans réseau)
python3 -m unittest tests.test_ollama_urls -v
```

## md2latex.py — fonctionnalités

- Convertit les `.md` allemands et `.fr.md` (langue de classe automatique).
- Compile avec XeLaTeX (2 passes) et écrit le PDF à côté du `.tex`.
- Gère : métadonnées, chapô, sections, paragraphes (échappement LaTeX),
  gras/italique/code inline, liens (`\ftpediahref` bleu souligné), listes,
  code (`lstlisting`), tableaux (`tabularx`, `longtable` si >25 lignes),
  maths `\[…\]` et `\(…\)` (inline), notes (`\footnote`), images (largeur relative au DPI),
  légendes `\caption*`, figures/tableaux pleine largeur (bascule multicols).
- Symboles Unicode des formules (grecques, ∆, ×, ≈, →, °…) convertis en
  commandes LaTeX : les polices mathématiques CM n'ont pas ces glyphes.

Commandes :

```bash
python3 md2latex.py --magazine ftpedia-2026-1 --limit 2
python3 md2latex.py --md output/ftpedia-2025-2/articles/03_*/*.md
python3 md2latex.py --magazine ftpedia-2025-2 --limit 3 --no-fr
```

## Template ftpedia.cls — points clés

- A4, 2 colonnes, marges 25 mm, colonne 12 mm.
- Arial (titres) / Times New Roman (corps) / Courier New (code).
- En-tête : pages impaires = logo à gauche, catégorie à droite ; pages paires
  = « Heft n/YYYY » (ou « Numéro » en français) à gauche, logo à droite.
- Logo : `f` rouge, `t` bleu, `:pedia` gris clair (RGB 165,165,165), sans
  espace avant `:` en français (espacement inter-caractères désactivé).
- Pied de page : filet horizontal + numéro à gauche si pair, à droite si impair.
- Légendes de figures centrées ; légendes de tableaux à gauche.
- Liens hypertextes bleus et soulignés.
- Langue : `\documentclass{ftpedia}` (allemand), `[french]`, `[english]`.

## État actuel

- 63 numéros extraits (PDF par article, `.md`, `.fr.md`, images) :
  2011-1 (6), 2011-2 (6), 2011-3 (5), 2011-4 (7), 2012-1 (3), 2012-2 (6),
  2012-3 (7), 2012-4 (7), 2013-1 (6), 2013-2 (8), 2013-3 (8), 2013-4 (6),
  2014-1 (10), 2014-2 (14), 2014-3 (15), 2014-4 (12),
  2015-1 (15), 2015-2 (10), 2015-3 (14), 2015-4 (10), 2016-1 (16), 2016-2 (19),
  2016-3 (13), 2016-4 (14),
  2017-1 (20), 2017-2 (13), 2017-3 (10), 2017-4 (7), 2018-1 (21), 2018-2 (8),
  2018-3 (9), 2018-4 (12), 2019-1 (17), 2019-2 (10), 2019-3 (7), 2019-4 (9),
  2020-1 (13), 2020-2 (14), 2020-3 (12), 2020-4 (17), 2021-1 (22), 2021-2 (18),
  2021-3 (11), 2021-4 (13), 2022-1 (17), 2022-2 (16), 2022-3 (14), 2022-4 (12),
  2023-1 (16), 2023-2 (17), 2023-3 (13), 2023-4 (10), 2024-1 (13), 2024-2 (13),
  2024-3 (9), 2024-4 (12), 2025-1 (9), 2025-2 (9), 2025-3 (6), 2025-4 (18),
  2026-1 (11), 2026-2 (10), 2026-3 (6).
- **Conversion LaTeX/PDF complète** : les 63 numéros sont convertis en
  `.tex` + PDF (DE + FR), soit **1462 documents** (731 articles × 2 langues),
  tous présents dans `output/<numéro>/articles/`.
- **Corpus complet** : toutes les parutions disponibles de **2011-1 à 2026-3**
  sont extraites, traduites en français et converties en PDF.
- **Corrections manuelles** : les `.fr.tex` corrigés à la main sont protégés
  par un fichier `<article>.fr.tex.manual` et versionnés, avec leurs images
  référencées, dans le dépôt séparé `~/git/ftpedia-fr` (Git LFS pour les
  images). Script d'ajout : `sync_article.py`.
- Vérification finale des 7 numéros 2025-1 → 2026-3 (138 documents) :
  **0 glyphe manquant, 0 erreur LaTeX**. Corrections apportées au passage :
  formules `l1…l4` du robot à câbles (2025-1/03), factorisation et récurrence
  (2025-4/10), et nouvelles correspondances de glyphes dans `md2latex.py`
  (`ℕ ℤ ℚ ℝ ℂ`, `Ω`, `⌀`, `‖`, puce Symbol, clin d'œil extrait en jamo
  coréens).
- `2020-3` : 12 articles extraits + traduits (DeepL, tunnel Ollama indisponible
  pendant le run), puis convertis (24 documents). Vérification : 0 glyphe
  manquant, 0 erreur. Ajout des chiffres cerclés `①…⑳` dans `md2latex.py`.
  Les articles `10` et `12` utilisaient **Consolas** pour leurs listings : la
  détection de code accepte désormais les polices monospace autres que Courier,
  recolle les numéros de ligne et les continuations ; les deux articles ont été
  réextraits, retraduits (Ollama pour `10`, DeepL pour `12`) et recompilés.
- `2020-2` : 14 articles, 28 documents. 12 articles traduits avec Ollama en mode
  document strict (`--no-fallback`) ; `11` et `13` ont dû être retraduits avec
  DeepL après plusieurs échecs de Mistral sur les tableaux (lignes fusionnées,
  hallucinations, phrases parasites). Les tableaux de `01`, `11` et `13` ont été
  reconstruits manuellement d'après les PDF. Les tableaux à 1 ou 2 colonnes sont
  désormais composés en `tabularx` pleine largeur pour éviter les débordements.
  Glyphes ajoutés : `ℎ` et `⋯`.
- `2020-1` : 13 articles, 26 documents, **100 % Ollama** (`--no-fallback`).
  Pour éviter les coupures du tunnel SSH, la traduction a été exécutée
  directement sur m66 (projet copié, `fitz` remplacé par un stub), puis les
  `.fr.md` ont été rapatriés. Mistral a halluciné 6 ancres de liens dans `04` et
  `08` ; elles ont été remplacées par le numéro de pièce extrait de l'URL
  ft-datenbank. Vérification : 0 glyphe manquant, 0 erreur, URL/images/tableaux
  identiques à la source.
- `2011-1` : 6 articles, 12 documents, **100 % Ollama**. `5` avec Mistral,
  `1` avec **qwen3.8:27b** (`05`). Listes `x …` converties, table des données
  du modèle `05` reconstruite. Vérification : 0 glyphe manquant, 0 erreur.
- `2011-2` : 6 articles, 12 documents, **100 % Ollama**. `5` avec Mistral,
  `1` avec **qwen3.8:27b** (`06`). Listes `x …` converties, tables LED de
  `03` reconstruites (E24), table des rayons de `06` remise en forme, parasite
  de `04` supprimé. Vérification : 0 glyphe manquant, 0 erreur.
- `2011-3` : 5 articles, 10 documents, **100 % Ollama**. `4` avec Mistral,
  `1` avec **qwen3.8:27b** (`05`). Titres réels restaurés, listes `x …`
  converties, `•` → `·` dans `04`, liens de `03` réparés. Vérification :
  0 glyphe manquant, 0 erreur.
- `2011-4` : 7 articles, 14 documents, **100 % Ollama**. `4` avec Mistral,
  `3` avec **qwen3.8:27b** (`05`, `06`, `07`). Titres réels restaurés, listes
  `x …` converties, phrase « 1. Januar » recollée, notes de `05` réparées.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2012-1` : 3 articles, 6 documents, **100 % Ollama**, tous traduits avec
  Mistral. Titres réels restaurés, listes `x …` converties, symboles
  mathématiques de `02` (`φ`, `π`, `·`, `α`, `≈`) nettoyés. Vérification :
  0 glyphe manquant, 0 erreur.
- `2012-2` : 6 articles, 12 documents, **100 % Ollama**, tous traduits avec
  Mistral. Titres réels restaurés, listes `x …` converties, formules HP-GL de
  `06` reconstruites (`\tag{1}` à `\tag{12}`), tableau et libellés nettoyés.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2012-3` : 7 articles, 14 documents, **100 % Ollama**. `6` avec Mistral,
  `1` avec **qwen3.8:27b** (`07`). Titres réels restaurés, listes `x …`
  converties, tableau I²C nettoyé, `ȍ` remplacé par `Ω`. Vérification :
  0 glyphe manquant, 0 erreur.
- `2012-4` : 7 articles, 14 documents, **100 % Ollama**. `5` avec Mistral,
  `2` avec **qwen3.8:27b** (`06`, `07`). Titres réels restaurés, tableaux de
  `05` (seuils d'entrée) et `06` (display SAA1064) reconstruits, formules du
  vilebrequin et de la Dampfmaschine réécrites. Vérification : 0 glyphe
  manquant, 0 erreur.
- `2013-1` : 6 articles, 12 documents, **100 % Ollama**, tous traduits avec
  Mistral. Titres réels restaurés, listes `x …` converties. L'article `05`
  *Einmessen eines digitalen Messgeräts* a été reconstruit (18 équations de
  régression, systèmes matriciels, tableau de mesures) ; une hallucination de
  matrice dans la version FR a été corrigée. Vérification : 0 glyphe manquant,
  0 erreur.
- `2013-2` : 8 articles, 16 documents, **100 % Ollama**. `6` avec Mistral,
  `2` avec **qwen3.8:27b** (`05`, `08`). Les titres réels des articles ont été
  restaurés (le split avait pris les rubriques pour des titres), les listes
  `x …` converties en puces, les tableaux de `08` reconstruits et les formules
  du Nunchuk (`06`) réécrites. Vérification : 0 glyphe manquant, 0 erreur.
- `2013-3` : 8 articles, 16 documents, **100 % Ollama**. `7` avec Mistral,
  `1` avec **qwen3.8:27b** (`04`). L'article `02` *Kenndaten der ft-Motoren*,
  très endommagé par l'extraction, a été entièrement reconstruit : 50 équations
  (`\tag{1}` à `\tag{50}`), 12 tableaux et tous les calculs d'exemple.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2013-4` : 6 articles, 12 documents, **100 % Ollama**. `5` avec Mistral,
  `1` avec **qwen3.8:27b** (`04`). Tables de registres du SRF08 recollées
  (tableaux 3, 4 et 5) et lignes de continuation fusionnées. Vérification :
  0 glyphe manquant, 0 erreur.
- `2014-1` : 10 articles, 20 documents, **100 % Ollama**. `8` avec Mistral,
  `2` avec **qwen3.8:27b** (`05`, `08`). Caractères NUL retirés de `05`,
  parasite « Voici la traduction… » supprimé de `07`. Vérification :
  0 glyphe manquant, 0 erreur.
- `2014-2` : 14 articles, 28 documents, **100 % Ollama**. `12` avec Mistral,
  `2` avec **qwen3.8:27b** (`10`, `12`). Table des interruptions de `12`
  reconstruite (11 lignes), ligatures `ﬁ/ﬂ/ﬀ/ﬃ` normalisées dans `14`, et
  signe dollar littéral échappé dans `10`. Vérification : 0 glyphe manquant,
  0 erreur.
- `2014-3` : 15 articles, 30 documents, **100 % Ollama**. `14` avec Mistral,
  `1` avec **qwen3.8:27b** (`03`). Table de calibration (`08`), formules
  binaires (`09`) et calculs de LED (`12`) reconstruits avant traduction.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2014-4` : 12 articles, 24 documents, **100 % Ollama**. `8` avec Mistral,
  `4` avec **qwen3.8:27b** (`03`, `09`, `11`, `12`). Formules reconstruites
  avant traduction : `05` (Willis), `06` (horlogerie, loi d'Ohm), `11`
  (géométrie de la Pixy). Notes de bas de page de `11` réparées. Vérification :
  0 glyphe manquant, 0 erreur.
- `2015-1` : 15 articles, 30 documents, **100 % Ollama**, tous traduits avec
  Mistral. Formules reconstruites avant traduction : `04` (Consul : géométrie,
  cosinus, condition de linéarité), `05` (Willis), `06` (intérêts composés,
  exponentielle, machine perpétuelle), `09` (loi d'Ohm et résistances de
  charge/décharge). Vérification : 0 glyphe manquant, 0 erreur.
- `2015-2` : 10 articles, 20 documents, **100 % Ollama**. `9` avec Mistral,
  `1` avec **qwen3.8:27b** (`08`). Formules du convoyeur vibrant (`04`) et
  tableau de 21 mesures du capteur de pression (`08`) reconstruits avant
  traduction. Vérification : 0 glyphe manquant, 0 erreur.
- `2015-3` : 14 articles, 28 documents, **100 % Ollama**, tous traduits avec
  Mistral. Formules de `05` (équation de continuité) et `07` (planimètre :
  Strahlensatz, rayons, surfaces, intégration) reconstruites manuellement en
  DE et FR avant traduction. Vérification : 0 glyphe manquant, 0 erreur.
- `2015-4` : 10 articles, 20 documents, **100 % Ollama**. `6` avec Mistral,
  `4` avec **qwen3.8:27b** (`01`, `05`, `06`, `07`). Les puces `∂` extraites
  ont été converties en listes Markdown avant reprise, et le tableau de `05`
  conservé tel quel. Vérification : 0 glyphe manquant, 0 erreur.
- `2016-1` : 16 articles, 32 documents, **100 % Ollama**. `14` avec Mistral,
  `2` avec **qwen3.8:27b** (`02`, `12`). L'article `12` (formules physiques
  fortement brouillées par l'extraction) a été reconstruit manuellement :
  vitesse moyenne, limite, énergie de rotation, moment d'inertie, frottement.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2016-2` : 19 articles, 38 documents, **100 % Ollama**. `16` avec Mistral,
  `3` avec **qwen3.8:27b** (`07`, `18`, `19`). Glyphes `i`, parenthèses et
  crochets extraits ajoutés. Vérification : 0 glyphe manquant, 0 erreur.
- `2016-3` : 13 articles, 26 documents, **100 % Ollama**. `8` avec Mistral,
  `5` avec **qwen3.8:27b** (`05`, `08`, `11`, `12`, `13`). Glyphes `S` et
  `∠` ajoutés. Vérification : 0 glyphe manquant, 0 erreur.
- `2016-4` : 14 articles, 28 documents, **100 % Ollama**. `10` avec Mistral,
  `4` avec **qwen3.8:27b** (`04`, `09`, `12`, `14`). Glyphes `Q`, `C`, `0`
  ajoutés. Vérification : 0 glyphe manquant, 0 erreur, URL/images cohérents.
- `2017-1` : 20 articles, 40 documents, **100 % Ollama**. `17` avec Mistral,
  `03`/`19` avec **qwen3.8:27b**, `08` (tableaux de modèles) avec qwen et
  traduction des tableaux par groupes de lignes. Vérification : 0 glyphe
  manquant, 0 erreur, URL/images/tableaux cohérents.
- `2017-2` : 13 articles, 26 documents, **100 % Ollama**. `11` avec Mistral,
  `2` avec **qwen3.8:27b** (`09`, `11`). Nombreux glyphes syriaques/tamouls
  supplémentaires assimilés à des lettres (`H`, `M`, `T`, `c`, `e`, `f`, `k`,
  `l`, `o`, `q`, `t`, `u`, `z`, `μ`, etc.). Nettoyage d'une ancre hallucinée
  dans `05`. Vérification : 0 glyphe manquant, 0 erreur.
- `2017-3` : 10 articles, 20 documents, **100 % Ollama**. `7` avec Mistral,
  `3` avec **qwen3.8:27b** (`03`, `07`, `08`). Formules de `06`
  (accélérateur : `v`, `eV`, masse de l'électron, `E=mc²`) et loi d'Ohm dans
  `08` reconstruites. Vérification : 0 glyphe manquant, 0 erreur.
- `2017-4` : 7 articles, 14 documents, **100 % Ollama**. `6` avec Mistral,
  `07` (V.I.P., gros tableaux) avec **qwen3.8:27b**. Formules de `02`
  (énergie d'érosion, temps d'usinage) reconstruites ; glyphes `L`, `I`
  et exposant `ᵉ` ajoutés. Vérification : 0 glyphe manquant, 0 erreur.
- `2018-1` : 21 articles, 42 documents, **100 % Ollama**. `16` articles avec
  Mistral, `5` avec **qwen3.8:27b** (`02`, `09`, `13`, `15`, `21`). Formules
  `03` (module × nombre de dents) et `11` (nombre maximal de LEDs)
  reconstruites. Vérification : 0 glyphe manquant, 0 erreur, URL/images/tableaux
  identiques à la source.
- `2018-2` : 8 articles, 16 documents, **100 % Ollama**. `04` traduit avec
  **qwen3.8:27b** après échec de Mistral. Formules reconstruites : `F_w`
  (Savonius), distance de l'échelle optique, coordonnées polaires et rampes
  d'accélération. Nombreux glyphes syriaques/tamouls assimilés à des lettres
  (`p`, `r`, `x`, `y`, `φ`, `a`, `v`, etc.). Vérification : 0 glyphe manquant,
  0 erreur.
- `2018-3` : 9 articles, 18 documents, **100 % Ollama**. `06` traduit avec
  **qwen3.8:27b** après échec de Mistral (listes parasites). Vérification :
  0 glyphe manquant, 0 erreur, URL/images/tableaux identiques.
- `2018-4` : 12 articles, 24 documents, **100 % Ollama**. `09` traduit avec
  **qwen3.8:27b** après échec de Mistral. Formules de `05` (couple) et `10`
  (`g = 2s/t²`) reconstruites d'après les PDF ; glyphes syriaques nettoyés.
  Flèches `⇓`/`⇑` ajoutées à `md2latex.py`. Vérification : 0 glyphe manquant,
  0 erreur.
- `2019-1` : 17 articles, 34 documents, **100 % Ollama**. `09` (très riche en
  listings startIDE) a été traduit avec **qwen3.8:27b** après échec de Mistral
  en mode document. `13` : table reconstruite. Formules de `07` (grossissement),
  `12` (Si7021) et `13` (formule barométrique, vitesse du son) reconstruites
  d'après les pages PDF, avec nettoyage des glyphes tamouls/syriaques.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2019-2` : 10 articles, 20 documents, **100 % Ollama**. L'article `07`
  (tableau de régulation à 5 colonnes) échouait en mode document ; prose
  traduite avec le tableau masqué, puis tableau reconstruit et traduit
  manuellement. Vérification : 0 glyphe manquant, 0 erreur, URL/images
  identiques à la source.
- `2019-3` : 7 articles, 14 documents, **100 % Ollama**. L'article `05`
  (tableaux de pignons) a échoué en mode document ; prose traduite avec les
  tableaux masqués, puis tableaux reconstruits et traduits par glossaire.
  Formules de `04` corrigées (glyphes syriaques/orya mal extraits : `F`, `m`,
  `s`, `n`, `π`, `10^{-3}`). Nettoyage d'une ancre hallucinée dans `01`.
  Vérification : 0 glyphe manquant, 0 erreur.
- `2019-4` : 9 articles, 18 documents, **100 % Ollama**. La traduction a aussi
  tourné directement sur m66. L'article `02` (17 tableaux de pièces) a échoué en
  mode document : la prose a été traduite avec les tableaux remplacés par des
  jetons, puis les tableaux ont été fusionnés (lignes de continuation) et
  traduits par un glossaire technique. Nettoyage de liens hallucinés dans `06`.
  Vérification : 0 glyphe manquant, 0 erreur, images/URL conservées.
- **Prototype B1** (texte au contour d'une illustration) implémenté :
  détection dans `split_ftpedia.py`, directive `ftpedia-flow`, environnement
  `ftpediaflow` dans la classe. Validé sur `2024-3/02` (page 6), en allemand
  et en français (assemblage manuel de la traduction existante). Les `.fr.md`
  existants **n'ont pas été régénérés** : le quota DeepL est épuisé.

## Limites connues

- Texte au contour : seules les illustrations alignées à gauche **et en haut**
  de la page sont traitées ;
  les titres de section sont fusionnés en gras dans le paragraphe ; le texte
  peut être très étroit en bas du modèle. Les `.fr.md` devront être régénérés
  (extraction + `--translate-only`) quand le quota DeepL sera revenu.
- Tableaux « composites » (captures dans les cellules) : les images restent des
  figures séparées (la conversion en image unique a été annulée volontairement).
- Un grand tableau découpé en plusieurs tableaux Markdown (sauts de page)
  produit plusieurs tableaux LaTeX successifs.
- Maths en Computer Modern (police libre) ; choix d'une police math définitive
  reporté (pas de police Microsoft).
- Notes de bas de page dans les cellules de tableaux non traitées finement.
- Si les `.md` sont régénérés après modification de `split_ftpedia.py`, il faut
  retraduire les articles concernés (coût API).

## Prochaines étapes possibles

1. Choisir une police math libre (ex. TeX Gyre Termes Math via `unicode-math`).
2. Vérifier visuellement un échantillon de PDF par numéro (mise en page,
   images, tableaux) et corriger les cas résiduels.
3. Améliorer les tableaux composites et la fusion des tableaux coupés.
4. Mettre en place le versionnement des `.md`/`.tex`/PDF générés (reporté).

## Astuce : limite « Too many images in request »

Le fournisseur du modèle limite le nombre d'images par requête (30). Chaque
image affichée via `read` reste dans l'historique de la session. Pour éviter
l'erreur :

- privilégier les vérifications **textuelles** (`pdftotext`, `pdffonts`,
  extraction de texte, tailles/dimensions, `grep`) plutôt que d'ouvrir des PNG ;
- n'ouvrir une image que si c'est indispensable, et peu à la fois ;
- démarrer une **nouvelle session** avant d'atteindre la limite (le travail est
  sur disque ; repartir de ce fichier).
