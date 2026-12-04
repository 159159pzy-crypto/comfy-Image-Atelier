"""Local prompt completion. Built-in data, user dictionaries and usage stay independent."""
from __future__ import annotations

import gzip
import hashlib
import heapq
import json
import os
import re
import sqlite3
import tempfile
import threading
import unicodedata
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import cached_property, lru_cache
from itertools import islice
from pathlib import Path


ASSETS = Path(__file__).with_name("prompt_editor_assets")
WORD_START = re.compile(r"(?<=[\W_])(?=[^\W_])")
HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# Local display checks apply to complete dictionary labels, including aliases.
NEUTRAL_PHRASES = re.compile(
    r"(?<![a-z0-9])(?:dick_grayson|moby[_-]dick|naked[_-]mole[_-]rat|censored_text)(?![a-z0-9])"
)
EXCLUDED_EN = re.compile(
    r"(?<![a-z0-9])(?:"
    r"r-?18g?|adult.only|explicit|questionable|sex(?:ual(?:ized|ly|ity)?|y|ing|toy|work(?:er)?s?)?|"
    r"aftersex|groupsex|intercourse|coitus|copulation|hentai|porn(?:o|ographic|ography|star)?|erotic(?:a)?|"
    r"fetish(?:ism)?|bdsm|bondage|shibari|kinbaku|dominatrix|sadomasochism|masochism|"
    r"nude|nudes|nudity|naked|nakedness|undress(?:ing|ed)?|exhibitionis[mt]|voyeur(?:ism)?|"
    r"uncensored|censor(?:ed|ing|ship)?|mosaic.censoring|dakimakura|ecchi|lewd|slut(?:ty)?|"
    r"orgasm(?:ing)?|masturbat(?:e|es|ing|ion)|orgy|fellatio|cunnilingus|anilingus|handjob|footjob|blowjob|"
    r"paizuri|fingering|penetrat(?:e|ing|ion)|ejaculat(?:e|ing|ion)|"
    r"cum(?:ming|shot|dump|drip|swallowing)?|semen|sperm|creampie|bukkake|ahegao|"
    r"penis(?:es)?|vagina(?:s|l)?|vulva|clitoris|genital(?:s|ia)?|testicles?|anus|anal|erect(?:ion)?|"
    r"nipples?|areolae?|breasts?|boobs?|tits?|pussy|cocks?|ass(?:es|hole)?|butt(?:s|ocks)?|"
    r"pantie?s|panty(?:shot|less)?|underwear|lingerie|upskirt|underboob|sideboob|cleavage|topless|bottomless|"
    r"loli(?:con)?|shota(?:con)?|lolicon|pedophil(?:e|ia)|incest|rape|raping|bestiality|zoophilia|"
    r"futanari|futa|tentacle.sex|hypno.sex|gangbang|pegging|dildo|vibrator|condom|"
    r"scat|urination|defecation|guro|gore|gory|dismember(?:ed|ment)|decapitat(?:ed|ion)|disembowel(?:ed|ment)|"
    r"cameltoe|camel.toe|spread.pussy|busty|nipslip|nip.slip|downblouse|no.bra|no.panties|pantyshot|"
    r"boob(?:a|ies|job|tube)?|tit(?:ty|ties|fuck)?|buttplug|cockring|cumshot|cumdrip|cumflation|"
    r"deepthroat(?:ing)?|throatfuck|facefuck|anal(?:ingus|ing)?|rimjob|humping|dryhump|tribadis[mt]|"
    r"sexplay|sexslave|sexwear|sexually|sexploitation|sext(?:ing)?|group.sex|sexed|sexless|sextoy|"
    r"striptease|stripper|playboy|playmate|prostitut(?:e|ion)|whore|camgirl|dominatrix|sexbot|"
    r"pantsu|shimapan|nopan|hadaka|sukebe|oppai|bakunyu+|paizur[ui]|ero(?:ge|guro|manga|hon|ticism)?|"
    r"nakadashi|buk+kake|fuk+ake|boku.no.pico|euphoria.\(eroge\)|pederast|shounen.ai.sex|"
    r"hardcore|softcore|hardon|boner|dick(?:girl|s)?|scrotum|foreskin|phalli[cs]|phallus|"
    r"crotch(?:less)?|pubic|labia|scissoring|clit|vaginal|groin|piss(?:ing)?|urinat(?:e|ing)|"
    r"orgasmic|boobjob|assjob|thighjob|titjob|breastfeeding|licking.breast|beastiality|"
    r"doujinshi.cover.\(adult\)|disembowelled|eviscerat(?:ed|ion)|entrails|viscera|amputee.fetish"
    r")(?![a-z0-9])", re.I,
)
EXCLUDED_ZH = re.compile(
    "色情|色情片|性行[为為]|性[爱愛]|性交|性虐|性器|性暗示|性侵|性欲|性慾|情欲|淫|"
    "成人向|成人影片|成人遊戲|成人游戏|黄[漫片]|黃[漫片]|色情狂|露骨|裸体|裸[体體身露女男]|全裸|半裸|"
    "乳房|乳头|乳頭|乳晕|乳暈|巨乳|爆乳|露乳|胸部特写|胸部特寫|露胸|露臀|内裤|內褲|丁字裤|丁字褲|"
    "生殖器|阴[茎莖道蒂囊部唇毛]|陰[茎莖道蒂囊部唇毛]|睾丸|肛[门門交]|勃起|插入[阴陰]|口交|手交|足交|"
    "自慰|高潮|射精|精液|精斑|颜射|顔射|顏射|潮吹|中出|强奸|強姦|乱伦|亂倫|兽交|獸交|"
    "恋童|戀童|萝莉控|蘿莉控|正太控|触手侵犯|性玩具|避孕套|内射|內射|调教|調教|无码|無碼|"
    "断肢|斷肢|肢解|开膛|開膛|猎奇血腥|獵奇血腥|露出癖|私处|私處|挑逗|性奋|性奮|情趣|"
    "屄|屌|肉棒|鸡巴|雞巴|屎尿|下[体體]特[写寫]|暴露狂|搔首弄姿|颜面骑乘|顏面騎乘|"
    "奶子|大奶|胸交|颜面射|顏面射|乳沟|乳溝|乳摇|乳搖|爆乳|貧乳|贫乳|欧派|歐派|春宫|春宮|"
    "走光|裙底|掀裙|胯下特写|胯下特寫|性感姿势|性感姿勢|色情游戏|限制級|限制级|绅士游戏|紳士遊戲"
)


def normalized(value: str) -> str:
    return "_".join(unicodedata.normalize("NFKC", value).casefold().strip().split())


@lru_cache(maxsize=8192)
def suitable(value: str) -> bool:
    # A neutral phrase can be part of a longer label. Check its modifiers too.
    label = NEUTRAL_PHRASES.sub(" ", normalized(value))
    return "nsfw" not in label and not (EXCLUDED_EN.search(label) or EXCLUDED_ZH.search(label))


def starts(text: str, chinese: bool = False):
    """TagComplete word prefixes, plus substring lookup inside Chinese translations."""
    if text:
        yield 0
    yield from (m.start() for m in WORD_START.finditer(text))
    if chinese:
        yield from (m.start() for m in HAN.finditer(text, 1))


@dataclass(frozen=True, slots=True)
class Tag:
    name: str
    zh: str
    category: int
    count: int
    aliases: tuple[str, ...] = ()
    anima_only: bool = False

    def for_display(self):
        if not self.name or not suitable(self.name) or not suitable(self.zh):
            return None
        aliases = tuple(dict.fromkeys(
            a for a in self.aliases if a and a != self.name and suitable(a)
        ))
        return self if aliases == self.aliases else replace(self, aliases=aliases)

    def keys(self, refined=()):
        keys = set()
        for label, is_zh in [(self.name, False), (self.zh, True), *((a, False) for a in self.aliases)]:
            text = normalized(label)
            for start in starts(text, is_zh):
                depth = 6 if text[start:start+3] in refined else 3
                for length in range(1, min(depth, len(text) - start) + 1):
                    keys.add(text[start:start + length])
        return keys

    def match(self, query: str, aliases: bool):
        fields = [("tag", self.name), ("zh", self.zh)]
        if aliases:
            fields.extend(("alias", value) for value in self.aliases)
        for kind, label in fields:
            value = normalized(label)
            if any(value.startswith(query, pos) for pos in starts(value, kind == "zh")):
                return kind, label
        return None


def push_id(bucket: bytearray, delta: int):
    while delta >= 128:
        bucket.append((delta & 127) | 128)
        delta >>= 7
    bucket.append(delta)


def unpack_ids(blob: bytes):
    previous = value = shift = 0
    for byte in blob:
        value |= (byte & 127) << shift
        if byte < 128:
            previous += value
            yield previous
            value = shift = 0
        else:
            shift += 7


def display_tag_from_row(row) -> Tag | None:
    name, zh, category, count, aliases, anima_only = row
    return Tag(name, zh, category, count, tuple(json.loads(aliases)), bool(anima_only)).for_display()


COLUMNS = "name,zh,category,count,aliases,anima_only"
# The model card prefers Gelbooru spellings. This confirmed pair is documented in
# huggingface.co/circlestone-labs/Anima/discussions/136. Apply only on insertion.
ANIMA_NAMES = {"shirow_masamune": "shirou_masamune"}

# The source favors compact translations such as 蓝瞳. Accept the equivalent
# everyday Chinese spelling while retaining each dictionary's actual display text.
EYE_COLOR = re.compile(r"(.+?)(?:色)?(?:的)?(?:眼睛?|瞳(?:孔|色)?)")
EYE_COLOR_NAMES = {
    "蓝": "blue", "藍": "blue", "水": "aqua", "水蓝": "aqua", "水藍": "aqua",
    "棕": "brown", "褐": "brown", "棕褐": "brown", "咖啡": "brown", "黑": "black",
    "红": "red", "紅": "red", "绿": "green", "綠": "green", "灰": "grey", "白": "white",
    "黄": "yellow", "黃": "yellow", "紫": "purple", "粉": "pink", "粉红": "pink",
    "粉紅": "pink", "橙": "orange", "多": "multicolored", "多彩": "multicolored",
}


def insertion(tag: Tag, model: str) -> str:
    if model == "krea2":
        return tag.name.replace("_", " ")
    if model != "anima":
        return tag.name
    label = ANIMA_NAMES.get(tag.name, tag.name).lower()
    if not re.fullmatch(r"score_[1-9](?:_up)?", label):
        label = label.replace("_", " ")
    label = re.sub(r"([\\()])", r"\\\1", label)
    return "@" + label.lstrip("@") if tag.category == 1 else label


class PromptEditorDictionary:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir) / "prompt-editor"
        self._lock = threading.RLock()
        self._index: Path | None = None
        self._custom_revision = None
        self._custom: dict[str, Tag] = {}
        self._custom_buckets: dict[str, list[Tag]] = {}

    @cached_property
    def manifest(self):
        return json.loads((ASSETS / "manifest.json").read_text("utf-8"))

    def _index_path(self):
        if self._index is not None and self._index.is_file():
            return self._index
        digest = self.manifest["sqlite_sha256"]
        cache = self.root / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        path = cache / (digest + ".sqlite")
        valid = False
        if path.is_file() and path.stat().st_size == self.manifest["sqlite_bytes"]:
            with path.open("rb") as existing:
                valid = hashlib.file_digest(existing, "sha256").hexdigest() == digest
        if not valid:
            with tempfile.NamedTemporaryFile(dir=cache, delete=False) as temp:
                temp_path = Path(temp.name)
            try:
                h = hashlib.sha256()
                with gzip.open(ASSETS / "tags.sqlite.gz", "rb") as src, temp_path.open("wb") as out:
                    while chunk := src.read(1024 * 1024):
                        out.write(chunk)
                        h.update(chunk)
                if h.hexdigest() != digest:
                    raise ValueError("内置提示词字典校验失败")
                try:
                    os.replace(temp_path, path)
                except PermissionError:
                    # Another instance may have published and opened the identical
                    # verified cache during decompression (Windows sharing rules).
                    with path.open("rb") as other:
                        if hashlib.file_digest(other, "sha256").hexdigest() != digest:
                            raise
            finally:
                temp_path.unlink(missing_ok=True)
        self._index = path
        return path

    def _open(self):
        return sqlite3.connect(self._index_path().resolve().as_uri() + "?mode=ro&immutable=1", uri=True)

    def _catalog_revision(self):
        catalog = self.root / "dictionaries.json"
        if (self.root / ".reset-pending").exists():
            return None
        try:
            stat = catalog.stat()
        except FileNotFoundError:
            return None
        return stat.st_mtime_ns, stat.st_size, stat.st_ino

    def _read_custom(self, db):
        listing = json.loads((self.root / "dictionaries.json").read_text("utf-8-sig"))
        if listing.get("schema_version") != 1:
            raise ValueError("自定义字典清单版本无效")
        collection, zh_order, translations = {}, {}, []
        for order, item in enumerate(listing["dictionaries"]):
            path = (self.root / item["file"]).resolve()
            if path.parent != (self.root / "custom").resolve() or path.suffix.lower() != ".json":
                raise ValueError("自定义字典路径无效")
            for row in json.loads(path.read_text("utf-8-sig")):
                name, zh = normalized(row["tag"]), row.get("zh") or ""
                if not name:
                    continue
                if item["kind"] == "translations":
                    if zh and suitable(name) and suitable(zh):
                        translations.append((order, name, zh))
                    continue
                tag = collection.get(name) or self._builtin_tag(db, name, default=Tag(name, "", 0, 0))
                if tag is None:
                    continue
                aliases = [normalized(a) for a in (row.get("aliases") or ())]
                merged = Tag(name, zh or tag.zh, int(row.get("category", tag.category)),
                             max(0, int(row.get("count", tag.count))),
                             (*tag.aliases, *aliases), tag.anima_only).for_display()
                if merged is None:
                    continue
                collection[name] = merged
                if zh:
                    zh_order[name] = order
        # Resolve translations against the complete vocabulary, including tag files
        # imported later. An explicit newer translation always takes priority.
        reverse = None
        for order, name, zh in translations:
            tag = collection.get(name) or self._builtin_tag(db, name)
            if tag:
                targets = (tag,)
            else:
                if reverse is None:
                    reverse = {}
                    for a, canonical in db.execute("SELECT a.alias,t.name FROM aliases a JOIN tags t ON t.id=a.tag_id"):
                        reverse.setdefault(normalized(a), set()).add(canonical)
                    for custom in collection.values():
                        for a in custom.aliases:
                            reverse.setdefault(normalized(a), set()).add(custom.name)
                targets = (collection.get(canonical) or self._builtin_tag(db, canonical)
                           for canonical in reverse.get(name, ()))
            for target in targets:
                if target and order >= zh_order.get(target.name, -1):
                    collection[target.name] = replace(target, zh=zh)
                    zh_order[target.name] = order
        return collection

    def _reload_custom(self, db):
        revision = self._catalog_revision()
        if revision == self._custom_revision:
            return
        try:
            collection = self._read_custom(db) if revision else {}
        except FileNotFoundError:
            # Remove/reset can publish a replacement list then unlink the old file
            # while an existing read is iterating the prior, immutable snapshot.
            latest = self._catalog_revision()
            if latest == revision:
                raise
            revision = latest
            collection = self._read_custom(db) if revision else {}
        buckets = {}
        for tag in sorted(collection.values(), key=lambda t: (-t.count, t.name)):
            for key in tag.keys():
                buckets.setdefault(key, []).append(tag)
        self._custom, self._custom_buckets = collection, buckets
        self._custom_revision = revision

    @staticmethod
    def _builtin_tag(db, name, default=None):
        row = db.execute(f"SELECT {COLUMNS} FROM tags WHERE name=?", (name,)).fetchone()
        # Only a missing tag can start a new custom entry. An existing hidden tag
        # stays hidden when a dictionary supplies a translation or alias for it.
        return display_tag_from_row(row) if row else default

    @staticmethod
    def _stream(db, key):
        row = db.execute("SELECT ids FROM buckets WHERE prefix=?", (key,)).fetchone()
        if not row:
            return
        ids = unpack_ids(row[0])
        while batch := tuple(islice(ids, 64)):
            marks = ",".join("?" for _ in batch)
            rows = db.execute(f"SELECT {COLUMNS} FROM tags WHERE id IN ({marks}) ORDER BY id", batch)
            for row in rows:
                if tag := display_tag_from_row(row):
                    yield tag

    def _uses(self, negative):
        path = self.root / "usage.sqlite"
        if not path.is_file():
            return []
        with closing(sqlite3.connect(path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='usage'").fetchone():
                return []
            return db.execute(
                "SELECT name,sum(uses) n FROM usage WHERE negative=? AND day>=? GROUP BY name "
                "HAVING n>=3 ORDER BY n DESC, max(day) DESC,name", (bool(negative), _cutoff())
            ).fetchall()

    def search(self, query: str, model: str = "anima", *, limit: int = 5, aliases: bool = True,
               show_chinese: bool = True, negative: bool = False, artist: bool = False):
        query = normalized(query)
        if query.startswith("@"):
            artist, query = True, query[1:]
        if not query or len(query) > 256:
            return []
        limit = max(1, min(30, int(limit)))
        with self._lock, closing(self._open()) as db:
            self._reload_custom(db)
            custom = self._custom
            def eligible(tag):
                return tag and (not artist or tag.category == 1) and (model == "anima" or not tag.anima_only)

            found = {}
            eye_match = EYE_COLOR.fullmatch(query)
            color = EYE_COLOR_NAMES.get(eye_match[1]) if eye_match else None
            alternate = color + "_eyes" if color else None
            # A confirmed match can outrank even the most popular base match. Read
            # these separately so we can stop scanning the popularity-ordered index early.
            for name, uses in self._uses(negative):
                tag = custom.get(name) or self._builtin_tag(db, name)
                if eligible(tag) and (hit := tag.match(query, aliases) or (("zh", query) if name == alternate else None)):
                    found[name] = (tag, hit, uses)
                    if len(found) == 10:
                        break
            if alternate and alternate not in found:
                tag = custom.get(alternate) or self._builtin_tag(db, alternate)
                if eligible(tag):
                    found[alternate] = (tag, ("zh", query), 0)
            key = query[:3]
            builtin_key = key
            if len(query) > 3 and db.execute("SELECT 1 FROM refined WHERE prefix=?", (key,)).fetchone():
                builtin_key = query[:6]
            builtin = (t for t in self._stream(db, builtin_key) if t.name not in custom)
            streams = (builtin, self._custom_buckets.get(key, ()))
            plain = 0
            for tag in heapq.merge(*streams, key=lambda t: (-t.count, t.name)):
                if tag.name not in found and eligible(tag) and (hit := tag.match(query, aliases)):
                    found[tag.name] = (tag, hit, 0)
                    plain += 1
                    if plain == limit:
                        break
            # log1p(count) + log1p(uses) has this exact ordering without rounding.
            ordered = sorted(found.values(), key=lambda r: (-(r[0].count+1)*(r[2]+1), -r[0].count, r[0].name))
            return [
                {"name": tag.name, "insert_text": insertion(tag, model), "zh": tag.zh if show_chinese else "",
                 "category": tag.category, "count": tag.count, "count_exact": str(tag.count),
                 "alias": match if kind == "alias" else "",
                 "matched": match if kind != "zh" or show_chinese else "", "match_type": kind}
                for tag, (kind, match), _ in ordered[:limit]
            ]

    def accept(self, name: str, negative: bool = False) -> bool:
        name = normalized(name)
        if not name or len(name) > 512:
            return False
        with self._lock, closing(self._open()) as db:
            self._reload_custom(db)
            if name not in self._custom and not self._builtin_tag(db, name):
                return False
            with closing(sqlite3.connect(self.root / "usage.sqlite", timeout=10)) as usage, usage:
                usage.execute("CREATE TABLE IF NOT EXISTS usage "
                              "(name TEXT,negative INTEGER,day TEXT,uses INTEGER NOT NULL,"
                              "PRIMARY KEY(name,negative,day)) WITHOUT ROWID")
                usage.execute("DELETE FROM usage WHERE day < ?", (_cutoff(),))
                usage.execute("INSERT INTO usage VALUES (?,?,?,1) ON CONFLICT(name,negative,day) "
                              "DO UPDATE SET uses=uses+1", (name, bool(negative), date.today().isoformat()))
        return True


def _cutoff():
    return (date.today() - timedelta(days=29)).isoformat()
