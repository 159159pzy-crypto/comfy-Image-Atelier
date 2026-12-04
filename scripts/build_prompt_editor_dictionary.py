"""Build the shipped offline index from pinned upstream inputs. Requires Python 3.11+.

Run python scripts/build_prompt_editor_dictionary.py [--cache PATH] [--output PATH].
Only the builder fetches sources. Cached, hash-verified inputs can be used offline.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from anima_webui.prompt_editor import ANIMA_NAMES, ASSETS, Tag, push_id  # noqa: E402


FF = "ffdkj/ffdkj-Danbooru_Tag-Chinese-English-Translation-Table"
TC = "DominikDoom/a1111-sd-webui-tagcomplete"
FF_REV = "b6f9dd330a514511ba46c01b82897e6a4ab23ed3"
TC_REV = "2706e306f65fb1d3f4a150e6eb57b874ab8ee240"
SOURCES = [
    dict(name="ffdkj Danbooru 中英文对照表", repo=FF, revision=FF_REV, source_file="tag.sqlite",
         sha256="df1246b24bae9df7f664bdd76de6c26303013fcc381cba0f10da43ee663ea3eb",
         license_file="LICENSE-ffdkj.txt", license_blob="87f04113fd83a6e3027c4c056561cf8c48aa36c2",
         url=f"https://github.com/{FF}/releases/tag/v2026-12-01"),
    dict(name="A1111 TagComplete Danbooru", repo=TC, revision=TC_REV, source_file="tags/danbooru.csv",
         sha256="f936684fa0b041e9a55d35f2052588e28d95eef8672be6829241f8b1a7214732",
         license_file="LICENSE-TagComplete.txt", license_blob="72a5479833a0bc73e8b2e4b39467e7ccfc8bdc0c",
         url=f"https://github.com/{TC}/blob/{TC_REV}/tags/danbooru.csv"),
]


def sha256(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def fetch(source, cache, *, license=False):
    filename = "LICENSE" if license else source["source_file"]
    target = cache / (source["revision"] + "-" + Path(filename).name)
    if not target.exists():
        url = f"https://raw.githubusercontent.com/{source['repo']}/{source['revision']}/{filename}"
        with urllib.request.urlopen(url, timeout=120) as response, tempfile.NamedTemporaryFile(
            dir=cache, delete=False
        ) as fp:
            staged = Path(fp.name)
            try:
                shutil.copyfileobj(response, fp)
            except BaseException:
                fp.close()
                staged.unlink(missing_ok=True)
                raise
        os.replace(staged, target)
    if license:
        body = target.read_bytes()
        # Git's blob id binds the complete license text as published at this commit.
        digest = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
        expected = source["license_blob"]
    else:
        digest, expected = sha256(target), source["sha256"]
    if digest != expected:
        raise ValueError(f"{target} digest mismatch: {digest} != {expected}")
    return target


def controls():
    quality = {"masterpiece": "杰作", "best_quality": "最佳质量", "good_quality": "良好质量",
               "normal_quality": "普通质量", "low_quality": "低质量", "worst_quality": "最差质量",
               "newest": "最新时期", "recent": "近期", "mid": "中期", "early": "早期", "old": "早年",
               "safe": "全年龄"}
    for i in range(1, 10):
        quality[f"score_{i}"] = f"评分 {i}"
    # The published model's anime training data runs through September 2025.
    for year in range(1900, 2026):
        quality[f"year_{year}"] = f"{year} 年"
    return [Tag(name, zh, 5, 0, anima_only=True) for name, zh in quality.items()]


def build(cache, output):
    cache.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    ff_path, tc_path = [fetch(s, cache) for s in SOURCES]
    with closing(sqlite3.connect(ff_path.resolve().as_uri() + "?mode=ro", uri=True)) as ff:
        rows = ff.execute("SELECT name,cn_name,category,post_count FROM tags")
        tags = {r[0]: Tag(*r) for r in rows if r[0].strip()}
    ff_count, tc_count = len(tags), 0
    with tc_path.open(encoding="utf-8-sig", newline="") as fp:
        for name, cat, count, aliases in csv.reader(fp, strict=True):
            tc_count += 1
            if not name.strip():
                continue
            old = tags.get(name, Tag(name, "", int(cat), int(count)))
            unique_aliases = dict.fromkeys(a for a in aliases.split(",") if a.strip() and a != name)
            tags[name] = Tag(name, old.zh, old.category, old.count, tuple(unique_aliases))
    union_count = len(tags)
    for name, spelling in ANIMA_NAMES.items():
        t = tags.get(name)
        if t and spelling != name and spelling not in t.aliases:
            tags[name] = Tag(name, t.zh, t.category, t.count, (*t.aliases, spelling))
    for t in controls():
        tags.setdefault(t.name, t)

    packed = {}
    last_id = {}
    prefix_counts = {}
    with tempfile.TemporaryDirectory(dir=output) as directory:
        staging = Path(directory)
        index = staging / "tags.sqlite"
        with closing(sqlite3.connect(index)) as db:
            db.executescript("""
                PRAGMA page_size=4096;
                PRAGMA journal_mode=OFF;
                CREATE TABLE tags(id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE,zh TEXT NOT NULL,
                                  category INTEGER NOT NULL,count INTEGER NOT NULL,aliases TEXT NOT NULL,
                                  anima_only INTEGER NOT NULL);
                CREATE TABLE aliases(alias TEXT,tag_id INTEGER,PRIMARY KEY(alias,tag_id)) WITHOUT ROWID;
                CREATE TABLE buckets(prefix TEXT PRIMARY KEY,ids BLOB NOT NULL) WITHOUT ROWID;
                CREATE TABLE refined(prefix TEXT PRIMARY KEY) WITHOUT ROWID;
            """)
            ordered = sorted(tags.values(), key=lambda t: (-t.count, t.name))
            entry_count = len(ordered)
            for tag_id, t in enumerate(ordered, start=1):
                db.execute("INSERT INTO tags VALUES (?,?,?,?,?,?,?)",
                           (tag_id, t.name, t.zh, t.category, t.count,
                            json.dumps(t.aliases, ensure_ascii=False, separators=(",", ":")), int(t.anima_only)))
                db.executemany("INSERT INTO aliases VALUES (?,?)", ((a, tag_id) for a in t.aliases))
                for key in t.keys():
                    push_id(packed.setdefault(key, bytearray()), tag_id - last_id.get(key, 0))
                    last_id[key] = tag_id
                    if len(key) == 3:
                        prefix_counts[key] = prefix_counts.get(key, 0) + 1
            # Refine only crowded buckets. Long rare prefixes then avoid scanning
            # thousands of unrelated entries without indexing every prefix length.
            refined = {key for key, count in prefix_counts.items() if count > 450}
            db.executemany("INSERT INTO refined VALUES (?)", ((key,) for key in sorted(refined)))
            for tag_id, t in enumerate(ordered, start=1):
                for key in t.keys(refined):
                    if len(key) > 3:
                        push_id(packed.setdefault(key, bytearray()), tag_id - last_id.get(key, 0))
                        last_id[key] = tag_id
            db.executemany("INSERT INTO buckets VALUES (?,?)", sorted(packed.items()))
            db.commit()
            db.execute("VACUUM")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Invalid dictionary index")
        gz = staging / "tags.sqlite.gz"
        with index.open("rb") as raw, gz.open("wb") as out:
            with gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=6, mtime=0) as compressed:
                shutil.copyfileobj(raw, compressed, 1024*1024)
        sources = []
        for src in SOURCES:
            shutil.copyfile(fetch(src, cache, license=True), staging / src["license_file"])
            fields = {k: src[k] for k in ("name","revision","url","source_file","sha256","license_file")}
            sources.append({**fields, "license": "MIT"})
        manifest = {"schema_version": 1, "version": "2026-12-01+tagcomplete.2706e306.2",
                    "entry_count": entry_count, "ffdkj_count": ff_count, "tagcomplete_count": tc_count,
                    "source_union_count": union_count, "source_added_count": union_count - ff_count,
                    "sources": sources, "sqlite_bytes": index.stat().st_size, "sqlite_sha256": sha256(index),
                    "compressed_bytes": gz.stat().st_size, "compressed_sha256": sha256(gz)}
        payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        (staging / "manifest.json").write_text(payload, "utf-8", newline="\n")
        for filename in [s["license_file"] for s in sources] + ["tags.sqlite.gz", "manifest.json"]:
            os.replace(staging / filename, output / filename)
        print(f"{entry_count:,} entries, {manifest['compressed_bytes']:,} compressed bytes")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir()) / "atelier-prompt-editor-sources")
    cli.add_argument("--output", type=Path, default=ASSETS)
    args = cli.parse_args()
    build(args.cache, args.output)
