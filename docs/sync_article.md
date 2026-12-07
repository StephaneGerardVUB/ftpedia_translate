# `sync_article.py` — versionnement des corrections françaises

## Rôle

Copie un article français corrigé depuis `output/` vers le dépôt
`~/git/ftpedia-fr`, avec ses images et un marqueur de protection.

## Utilisation

```bash
python3 sync_article.py 2011-1 01
python3 sync_article.py 2011-1 01_Motorsteuerungen_Teil_1 --compile
```

## Effets

1. Copie `<article>.fr.tex` dans
   `~/git/ftpedia-fr/articles/<numéro>/<article>/`.
2. Lit les `\includegraphics{…}` et copie uniquement les images référencées.
3. Crée `<article>.fr.tex.manual` dans le dépôt **et** dans `output/`.
4. Exécute `git add` sur le `.tex`, le marqueur et les images.
5. Avec `--compile`, compile le PDF dans le dépôt (non versionné).

## Options

| Option | Description |
|---|---|
| `--repo` | Dépôt cible (défaut : `~/git/ftpedia-fr`). |
| `--source` | Racine des sorties (défaut : `output`). |
| `--template` | Dossier `ftpedia_template` pour la compilation. |
| `--compile` | Compile le PDF après copie. |
| `--no-stage` | Ne lance pas `git add`. |

## Images

Les images modifiées ou nouvelles sont copiées si elles sont référencées par
le `.fr.tex`. Le script signale les images manquantes et les collisions de
noms. Les images sont versionnées via Git LFS.
