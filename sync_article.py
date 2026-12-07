#!/usr/bin/env python3
"""Copy a manually corrected French article into the ftpedia-fr repository.

The repository keeps only the French LaTeX source, its `.manual` marker and
the images referenced by that LaTeX file.  The script never modifies the
source article under `output/`.

Example:
    python3 sync_article.py 2011-1 01
    python3 sync_article.py 2011-1 01_Motorsteuerungen_Teil_1 --compile
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

INCLUDE_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
DEFAULT_REPO = Path("~/git/ftpedia-fr").expanduser()
DEFAULT_SOURCE = Path("output")
DEFAULT_TEMPLATE = Path("ftpedia_template")


def resolve_article(source_root: Path, issue: str, article: str) -> Path:
    base = source_root / f"ftpedia-{issue}" / "articles"
    if not base.is_dir():
        raise SystemExit(f"Dossier introuvable : {base}")
    matches = [p for p in sorted(base.iterdir())
               if p.is_dir() and (p.name == article
                                  or p.name.startswith(article + "_"))]
    if not matches:
        raise SystemExit(f"Aucun article ne correspond à {article!r} dans {base}")
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches)
        raise SystemExit(f"Plusieurs articles correspondent à {article!r} : {names}")
    return matches[0]


def find_tex(article_dir: Path) -> Path:
    matches = sorted(article_dir.glob("*.fr.tex"))
    if len(matches) != 1:
        raise SystemExit(f"Il faut exactement un .fr.tex dans {article_dir}, "
                         f"trouvé : {len(matches)}")
    return matches[0]


def image_destination(article_dir: Path, include: str) -> tuple[Path, Path]:
    """Return (source image, destination path relative to the article dir)."""
    raw = include.replace("\\", "/")
    source = article_dir / raw
    if not source.is_file() and (article_dir / "images" / Path(raw).name).is_file():
        source = article_dir / "images" / Path(raw).name
    if not source.is_file():
        raise FileNotFoundError(include)

    if raw.startswith("images/"):
        rel = Path(raw)
    elif source.parent == article_dir / "images":
        rel = Path("images") / source.name
    else:
        rel = Path(raw)
    return source, rel


def compile_repo_tex(tex_path: Path, template: Path) -> bool:
    env = os.environ.copy()
    env["TEXINPUTS"] = str(template.resolve()) + ":" + env.get("TEXINPUTS", "")
    ok = True
    for _ in range(2):
        result = subprocess.run(
            ["xelatex", "-interaction=nonstopmode", "-halt-on-error",
             tex_path.name],
            cwd=tex_path.parent, env=env, capture_output=True, text=True)
        if result.returncode != 0:
            ok = False
            tail = "\n".join(result.stdout.splitlines()[-25:])
            print(f"  ÉCHEC compilation :\n{tail}", file=sys.stderr)
            break
    if ok:
        print(f"  PDF : {tex_path.with_suffix('')}.pdf")
        for ext in (".aux", ".log", ".out"):
            try:
                tex_path.with_suffix(ext).unlink()
            except OSError:
                pass
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("issue", help="numéro, par exemple 2011-1")
    parser.add_argument("article", help="préfixe ou nom complet du dossier d'article")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO,
                        help=f"dépôt cible (défaut : {DEFAULT_REPO})")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                        help="racine des sorties (défaut : output)")
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE,
                        help="dossier ftpedia_template pour la compilation")
    parser.add_argument("--compile", action="store_true",
                        help="compiler le PDF dans le dépôt après copie")
    parser.add_argument("--no-stage", action="store_true",
                        help="ne pas exécuter git add")
    args = parser.parse_args(argv)

    source_article = resolve_article(args.source, args.issue, args.article)
    tex = find_tex(source_article)
    repo = args.repo.expanduser().resolve()
    if not repo.is_dir():
        raise SystemExit(f"Dépôt introuvable : {repo}")

    dest_dir = repo / "articles" / args.issue / source_article.name
    dest_dir.mkdir(parents=True, exist_ok=True)

    dest_tex = dest_dir / tex.name
    shutil.copy2(tex, dest_tex)
    print(f"  LaTeX : {dest_tex.relative_to(repo)}")

    includes = INCLUDE_RE.findall(tex.read_text(encoding="utf-8"))
    copied: dict[Path, Path] = {}
    missing: list[str] = []
    for include in includes:
        try:
            src, rel = image_destination(source_article, include)
        except FileNotFoundError:
            missing.append(include)
            continue
        dst = dest_dir / rel
        if dst in copied:
            if copied[dst] != src:
                print(f"  ATTENTION : collision de nom pour {rel}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied[dst] = src
    print(f"  Images : {len(copied)} copiée(s)")
    if missing:
        print("  IMAGES MANQUANTES : " + ", ".join(sorted(set(missing))),
              file=sys.stderr)

    marker = Path(str(dest_tex) + ".manual")
    marker.touch()
    source_marker = Path(str(tex) + ".manual")
    source_marker.touch()
    print(f"  Marqueur : {marker.name} (dépôt + source)")

    if not args.no_stage:
        paths = [dest_tex, marker, *copied.keys()]
        subprocess.run(["git", "-C", str(repo), "add",
                        *[str(p.relative_to(repo)) for p in paths]],
                       check=True)
        print("  git add : OK")

    ok = True
    if args.compile:
        ok = compile_repo_tex(dest_tex, args.template)
    return 0 if ok and not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
