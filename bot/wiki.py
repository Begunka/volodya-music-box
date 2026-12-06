"""Справка к альбомам: вступление статьи из Википедии и состав из Discogs.

Запуск: python bot/wiki.py [--minutes 45] [--only 12,34]
Идёт по альбомам, у которых справки ещё нет, пока не кончится время.
Результат — wiki/pack-N.json (по 50 альбомов в файле, как обложки),
мини-приложение подгружает нужный файл, только когда открываешь альбом.
wiki/state.json помнит, что уже проверено, чтобы не спрашивать базы заново.
"""
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from enrich import get_json, norm, similar, first_artist, artist_variants, first_found  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WIKI = ROOT / "wiki"
STATE = WIKI / "state.json"
PACK = 50
RETRY_DAYS = 30          # не нашлось — спросим ещё раз через месяц: статьи появляются
TEXT_MAX = 1100
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "").strip()

_last = {}


def pace(host, gap):
    """Не чаще одного запроса в gap секунд к одному сайту (правила MusicBrainz и Discogs)."""
    wait = _last.get(host, 0) + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.time()


def mb(url):
    pace("mb", 1.1)
    return get_json("https://musicbrainz.org/ws/2/" + url)


def dg(url):
    pace("dg", 1.1)
    sep = "&" if "?" in url else "?"
    return get_json("https://api.discogs.com/" + url + sep + "token=" + DISCOGS_TOKEN)


def wp(lang, **params):
    pace("wp", 0.2)
    params.update(format="json", formatversion=2)
    return get_json(f"https://{lang}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params))


# ---------- Википедия ----------

def strip_album(t):
    return re.sub(r"\s*\((?:[^()]*\s)?(?:album|альбом)[^()]*\)\s*$", "", t, flags=re.I)


def via_musicbrainz(artist, title):
    """Самый точный путь: MusicBrainz знает, какая страница Википедии про этот альбом."""
    q = f'releasegroup:"{title}" AND artist:"{first_artist(artist)}"'
    data = mb("release-group/?fmt=json&limit=5&query=" + urllib.parse.quote(q))
    for rg in data.get("release-groups", []):
        credit = " ".join(c.get("name", "") for c in rg.get("artist-credit", []))
        if similar(rg.get("title"), title) < 0.85 or max(similar(credit, artist), similar(credit, first_artist(artist))) < 0.6:
            continue
        rels = mb(f"release-group/{rg['id']}?fmt=json&inc=url-rels").get("relations", [])
        for r in rels:
            res = (r.get("url") or {}).get("resource", "")
            if r.get("type") == "wikidata":
                qid = res.rstrip("/").rsplit("/", 1)[-1]
                pace("wp", 0.2)
                ent = get_json("https://www.wikidata.org/w/api.php?format=json&action=wbgetentities&props=sitelinks&ids=" + qid)
                links = ent.get("entities", {}).get(qid, {}).get("sitelinks", {})
                out = {lang: links[lang + "wiki"]["title"] for lang in ("ru", "en") if lang + "wiki" in links}
                if out:
                    return out
            m = re.match(r"https?://(ru|en)\.wikipedia\.org/wiki/(.+)", res)
            if r.get("type") == "wikipedia" and m:
                return {m.group(1): urllib.parse.unquote(m.group(2)).replace("_", " ")}
        return None
    return None


def via_search(lang, artist, title):
    """Запасной путь: поиск по Википедии, с проверкой, что статья про тот самый альбом."""
    word = "альбом" if lang == "ru" else "album"
    res = wp(lang, action="query", list="search", srsearch=f'"{title}" {first_artist(artist)} {word}', srlimit=5)
    a = norm(first_artist(artist))
    for hit in res.get("query", {}).get("search", []):
        if similar(strip_album(hit["title"]), title) < 0.85:
            continue
        snip = norm(re.sub(r"<[^>]+>", "", hit.get("snippet", "")))
        if word in snip and (a in snip or a in norm(hit["title"])):
            return hit["title"]
    return None


def langlink(lang, page, to):
    r = wp(lang, action="query", prop="langlinks", titles=page, lllang=to, redirects=1)
    pages = r.get("query", {}).get("pages", [])
    ll = pages and pages[0].get("langlinks")
    return ll[0]["title"] if ll else None


def intro(lang, page):
    r = wp(lang, action="query", prop="extracts", exintro=1, explaintext=1, redirects=1, titles=page)
    pages = r.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        return None, page
    return (pages[0].get("extract") or "").strip(), pages[0]["title"]


def shorten(text):
    text = re.sub(r"\s*\([^()]*(?:англ|произносится|listen|pronounced)[^()]*\)", "", text)
    text = re.sub(r"\s*\[[^\]]*[ˈˌː][^\]]*\]", "", text)   # транскрипции МФА
    text = re.sub(r"\(([^():]*):\s*[;,]\s*", "(", text)                # «(Язык:; перевод)» → «(перевод)»
    text = re.sub(r"\(\s*[;,]\s*", "(", text).replace(" ()", "").replace("()", "")
    out = ""
    for para in [p.strip() for p in text.split("\n") if p.strip()]:
        if len(out) + len(para) <= TEXT_MAX:
            out += ("\n" if out else "") + para
            continue
        if not out:   # первый абзац сам длинный — режем по предложению
            cut = para[:TEXT_MAX]
            dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            out = cut[:dot + 1] if dot > 200 else cut.rsplit(" ", 1)[0] + "…"
        break
    return out


# wiki/fix.json — ручные поправки: {"номер": "en:Название статьи"} или {"номер": "none"} (статьи нет)
FIX = load_fix = None


def wiki_for(artist, title, aid=None):
    global FIX
    if FIX is None:
        try:
            FIX = json.loads((WIKI / "fix.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            FIX = {}
    fix = FIX.get(str(aid))
    if fix == "none":
        return None
    if fix:
        lang, page = fix.split(":", 1)
        pages = {lang: page}
        if lang == "en":
            ru = langlink("en", page, "ru")
            if ru:
                pages["ru"] = ru
        for lg in ("ru", "en"):
            if lg in pages:
                text, real = intro(lg, pages[lg])
                if text and len(text) > 80:
                    return {"lang": lg, "text": shorten(text),
                            "url": f"https://{lg}.wikipedia.org/wiki/" + urllib.parse.quote(real.replace(" ", "_"))}
        return None
    pages = first_found(via_musicbrainz, artist, title) or {}
    if not pages:
        t = first_found(lambda a, t: via_search("ru", a, t), artist, title)
        if t:
            pages["ru"] = t
        else:
            t = first_found(lambda a, t: via_search("en", a, t), artist, title)
            if t:
                pages["en"] = t
    if "en" in pages and "ru" not in pages:
        ru = langlink("en", pages["en"], "ru")
        if ru:
            pages["ru"] = ru
    for lang in ("ru", "en"):
        if lang in pages:
            text, real = intro(lang, pages[lang])
            if text and len(text) > 80:
                return {"lang": lang, "text": shorten(text),
                        "url": f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(real.replace(" ", "_"))}
    return None


# ---------- статья об исполнителе (когда об альбоме статьи нет) ----------

def artist_pages(artist):
    """{'ru': …, 'en': …} — статьи об исполнителе через MusicBrainz → Wikidata. Только точное совпадение имени."""
    name = first_artist(artist)
    data = mb("artist/?fmt=json&limit=3&query=" + urllib.parse.quote(f'artist:"{name}"'))
    for ar in data.get("artists", []):
        if similar(ar.get("name"), name) < 0.9 and not any(similar(x.get("name"), name) >= 0.9 for x in ar.get("aliases", [])):
            continue
        for r in mb(f"artist/{ar['id']}?fmt=json&inc=url-rels").get("relations", []):
            if r.get("type") == "wikidata":
                qid = (r.get("url") or {}).get("resource", "").rstrip("/").rsplit("/", 1)[-1]
                pace("wp", 0.2)
                ent = get_json("https://www.wikidata.org/w/api.php?format=json&action=wbgetentities&props=sitelinks&ids=" + qid)
                links = ent.get("entities", {}).get(qid, {}).get("sitelinks", {})
                return {lang: links[lang + "wiki"]["title"] for lang in ("ru", "en") if lang + "wiki" in links}
        return {}
    return {}


def artist_wiki(artist, cache):
    key = norm(first_artist(artist))
    if key in cache:
        return cache[key]
    res = None
    pages = artist_pages(artist)
    for lang in ("ru", "en"):
        if lang in pages:
            text, real = intro(lang, pages[lang])
            if text and len(text) > 80:
                res = {"lang": lang, "text": shorten(text), "about": "artist",
                       "url": f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(real.replace(" ", "_"))}
                break
    cache[key] = res
    return res


# ---------- состав из Discogs ----------

SKIP_ROLES = re.compile(r"lacquer|master|design|photo|artwork|art direction|liner|layout|lettering|copyright|phonograph|"
                        r"management|coordinat|executive|a&r|legal|booklet|cover|illustrat|typograph|graphic|transfer|"
                        r"remaster|restor|licens|manufactur|distribut|publish|translat|notes|compiled|pressed|edited by|"
                        r"other|sleeve|painting|logo|concept|tape op|supervis|contractor|written|composed|lyrics|music by|songwriter|"
                        r"words by|adapted|libretto|text by|technician|^\s*crew|booking|lighting|creative director|public relations|"
                        r"promotion|research|product manager|make-up|hair|tour manager|stage manager|advisor|plated|"
                        r"drawing|luthier|post production|transcription|road|catering|security|merchandis|art by|styling|project manager|editor|cgi|equipment|film director|assemblage|costume|wardrobe|sculpt|waxwork", re.I)
PROD_ROLES = re.compile(r"produc|engineer|recorded|mixed|mixing|arranged|conduct|orchestrat", re.I)
RU_ROLE = [("Musician", "музыкант"), ("Guest", "гость"), ("Backing Band", "аккомпанирующий состав"), ("Band", "группа"),
           ("Soloist", "солист"), ("Ensemble", "ансамбль"), ("Speech", "речь"), ("Narrator", "рассказчик"),
           ("Sounds", "звуки"), ("Noises", "шумы"), ("Synth", "синтезатор"), ("Sequenced By", "секвенсор"),
           ("Remix", "ремикс"), ("Loops", "лупы"), ("Samples", "сэмплы"), ("Computer", "компьютер"),
           ("Objects", "предметы"), ("Field Recording", "полевые записи"), ("Audio Generator", "генератор"),
           ("Music Director", "музыкальный руководитель"), ("Musical Assistance", "помощь"),
           ("Recorder", "блокфлейта"), ("Alto Recorder", "альтовая блокфлейта"), ("Tabla", "табла"), ("Harmonium", "фисгармония"),
           ("Cowbell", "коровий колокольчик"), ("Timbales", "тимбалес"), ("English Horn", "английский рожок"), ("Horn", "валторна"),
           ("Balalaika", "балалайка"), ("Cornet", "корнет"), ("Lute", "лютня"), ("Kalimba", "калимба"), ("Bouzouki", "бузуки"),
           ("Shaker", "шейкер"), ("Dulcimer", "цимбалы"), ("Cymbal", "тарелки"), ("Goblet Drum", "дарбука"), ("Drum", "барабан"),
           ("Tambura", "тампура"), ("Crumhorn", "крумхорн"), ("Fiddle", "скрипка"), ("Oud", "уд"), ("Wind", "духовые"),
           ("Mandola", "мандола"), ("Shakuhachi", "сякухати"), ("Hurdy Gurdy", "колёсная лира"), ("Bagpipes", "волынка"),
           ("Vielle", "виела"), ("Bombarde", "бомбарда"), ("Shawm", "шалмей"), ("Cittern", "цистра"), ("Melodica", "мелодика"),
           ("Singing Bowls", "поющие чаши"), ("Biwa", "бива"), ("Sho", "сё"), ("Concertina", "концертина"), ("Dulcitone", "дульситон"),
           ("Spinet", "спинет"), ("Santoor", "сантур"), ("Violone", "виолоне"), ("Pedalboard", "педалборд"),
           ("Finger Snaps", "щелчки пальцами"), ("Rebab", "ребаб"), ("Wood Block", "вуд-блок"), ("Maracas", "маракасы"),
           ("Theorbo", "теорба"), ("Tenor Viol", "теноровая виола"), ("Chimes", "колокольчики"), ("Claves", "клавесы"),
           ("Triangle", "треугольник"), ("Bass Drum", "большой барабан"), ("Post Production", "постпродакшн"), ("Whistling", "свист"), ("Ocarina", "окарина"),
           ("Zither", "цитра"), ("Didgeridoo", "диджериду"), ("Shamisen", "сямисэн"), ("Sarod", "сарод"),
           ("Ondes Martenot", "волны Мартено"), ("Cor Anglais", "английский рожок"), ("Quena", "кена"), ("Charango", "чаранго"),
           ("Gamelan", "гамелан"), ("Tom Tom", "том-том"), ("Siren", "сирена"), ("Solo Vocal", "вокал"), ("Read By", "чтец"),
           ("Sequencer", "секвенсор"), ("Viol", "виола"),
           ("Slide Guitar", "слайд-гитара"), ("Steel Guitar", "стил-гитара"), ("12-String", "12-струнная гитара"),
           ("Drum Machine", "драм-машина"), ("Drum Programming", "программирование ударных"), ("Brass", "духовые"),
           ("Horns", "духовые"), ("Woodwind", "деревянные духовые"), ("Reeds", "язычковые"), ("Gong", "гонг"),
           ("Celesta", "челеста"), ("Timpani", "литавры"), ("Bells", "колокола"), ("Handclaps", "хлопки"),
           ("Ukulele", "укулеле"), ("Theremin", "терменвокс"), ("Moog", "муг"), ("Clavinet", "клавинет"),
           ("Turntables", "вертушки"), ("Scratches", "скретчи"), ("Rap", "рэп"), ("Concertmaster", "концертмейстер"),
           ("Leader", "руководитель"), ("Directed By", "руководитель"), ("Sound Effects", "эффекты"), ("Mellophone", "меллофон"),
           ("Lead Vocals", "вокал"), ("Backing Vocals", "бэк-вокал"), ("Vocals", "вокал"), ("Voice", "голос"),
           ("Electric Guitar", "электрогитара"), ("Acoustic Guitar", "акустическая гитара"), ("Bass Guitar", "бас-гитара"),
           ("Double Bass", "контрабас"), ("Bass", "бас"), ("Lead Guitar", "соло-гитара"), ("Rhythm Guitar", "ритм-гитара"),
           ("Guitar", "гитара"), ("Drums", "ударные"), ("Percussion", "перкуссия"), ("Keyboards", "клавишные"),
           ("Grand Piano", "рояль"), ("Electric Piano", "электропиано"), ("Piano", "фортепиано"), ("Organ", "орган"),
           ("Synthesizer", "синтезатор"), ("Mellotron", "меллотрон"), ("Electronics", "электроника"),
           ("Programmed By", "программирование"), ("Sampler", "сэмплер"), ("Tenor Saxophone", "тенор-саксофон"),
           ("Alto Saxophone", "альт-саксофон"), ("Baritone Saxophone", "баритон-саксофон"), ("Soprano Saxophone", "сопрано-саксофон"),
           ("Saxophone", "саксофон"), ("Trumpet", "труба"), ("Flugelhorn", "флюгельгорн"), ("Trombone", "тромбон"),
           ("French Horn", "валторна"), ("Tuba", "туба"), ("Clarinet", "кларнет"), ("Bass Clarinet", "бас-кларнет"),
           ("Flute", "флейта"), ("Oboe", "гобой"), ("Bassoon", "фагот"), ("Harmonica", "губная гармошка"),
           ("Violin", "скрипка"), ("Viola", "альт"), ("Cello", "виолончель"), ("Strings", "струнные"), ("Harp", "арфа"),
           ("Banjo", "банджо"), ("Mandolin", "мандолина"), ("Sitar", "ситар"), ("Vibraphone", "вибрафон"),
           ("Marimba", "маримба"), ("Xylophone", "ксилофон"), ("Glockenspiel", "колокольчики"), ("Congas", "конги"),
           ("Bongos", "бонго"), ("Tambourine", "бубен"), ("Accordion", "аккордеон"), ("Harpsichord", "клавесин"),
           ("Choir", "хор"), ("Chorus", "хор"), ("Effects", "эффекты"), ("Tape", "плёнка"), ("Written-By", "автор"),
           ("Written By", "автор"), ("Composed By", "композитор"), ("Lyrics By", "слова"), ("Music By", "музыка"),
           ("Producer", "продюсер"), ("Co-producer", "сопродюсер"), ("Recorded By", "запись"), ("Engineer", "звукорежиссёр"),
           ("Mixed By", "сведение"), ("Arranged By", "аранжировка"), ("Conductor", "дирижёр"), ("Orchestra", "оркестр"),
           ("Featuring", "при участии"), ("Performer", "исполнитель"), ("Instruments", "инструменты"), ("Whistle", "свист")]


EXACT_ONLY = {"Sho", "Oud", "Wind", "Drum", "Horn", "Band", "Guest", "Synth"}   # «Sho» не должно ловить «Shouts»


def ru_role(role):
    role = re.sub(r"\s*\[[^\]]*\]", "", role).strip()
    for en, ru in RU_ROLE:
        if role.lower() == en.lower():
            return ru
    for en, ru in RU_ROLE:
        if en not in EXACT_ONLY and en.lower() in role.lower():
            return ru
    return role.lower()


def clean_name(c):
    return re.sub(r"\s*\(\d+\)$", "", (c.get("anv") or c.get("name") or "").rstrip("*")).strip()


def original_release(master_id, year):
    """Самое раннее издание мастера в год первого выхода — состав оригинала, а не ремастера с бонусами.
    Нет такого — основное издание мастера."""
    if year:
        vs = dg(f"masters/{master_id}/versions?" + urllib.parse.urlencode(
            {"sort": "released", "sort_order": "asc", "per_page": 25}))
        for v in vs.get("versions", []):
            if str(v.get("released") or "")[:4] == str(year) and "Unofficial" not in str(v.get("format") or ""):
                return v["id"]
    return dg(f"masters/{master_id}").get("main_release")


def discogs_release(artist, title, year=None):
    for kind in ("master", "release"):
        data = dg("database/search?" + urllib.parse.urlencode(
            {"type": kind, "artist": first_artist(artist), "release_title": title, "per_page": 8}))
        best = None
        for r in data.get("results", []):
            r_artist, _, r_title = (r.get("title") or "").partition(" - ")
            score = similar(r_title, title) + max(similar(r_artist, artist), similar(r_artist, first_artist(artist)))
            if similar(r_title, title) >= 0.85 and score >= 1.5 and (not best or score > best[0]):
                best = (score, r["id"])
        if best:
            if kind == "master":
                return original_release(best[1], year)
            return best[1]
    return None


def canon_name(c):
    """Имя в базе Discogs без номера тёзки: «John Smith (3)» → «John Smith»."""
    return re.sub(r"\s*\(\d+\)$", "", (c.get("name") or "").rstrip("*")).strip()


def crew_from_release(rel, rid, year=None, tracks=None):
    """Состав релиза: [[имя как на релизе (ANV), роли, discogs id], ...].
    Люди сводятся по id: у одного человека на релизе бывают разные написания."""
    people = {}
    entries = list(rel.get("extraartists", []))
    for t in rel.get("tracklist", []):
        entries += t.get("extraartists", [])
    for c in entries:
        name, role = clean_name(c), c.get("role") or ""
        parts = [x for x in re.split(r",(?![^\[]*\])", role) if x.strip() and not SKIP_ROLES.search(x)]
        if not name or not parts:
            continue
        pid = c.get("id") or 0
        p = people.setdefault(pid or "n:" + name, {"name": name, "id": pid, "roles": []})
        for part in parts:
            r = "бэк-вокал" if re.search(r"vocals?\s*\[backing", part, re.I) else ru_role(part)
            if r and r not in p["roles"]:
                p["roles"].append(r)
    if not people:
        return None
    # сначала музыканты (у кого больше инструментов — выше), потом продюсеры и звукорежиссёры
    prod_ru = ("продюсер", "сопродюсер", "запись", "звукорежиссёр", "сведение", "аранжировка", "дирижёр")

    def key(p):
        play = [r for r in p["roles"] if r not in prod_ru and not PROD_ROLES.search(r)]
        return (not play, -len(play))
    items = sorted(people.values(), key=key)
    crew = [[p["name"], ", ".join(p["roles"][:4])] + ([p["id"]] if p["id"] else []) for p in items[:30]]
    names = {c["id"]: canon_name(c) for c in entries if c.get("id")}
    out = {"crew": crew, "src": f"https://www.discogs.com/release/{rid}", "_names": names}
    mark_release(out, rel, year, tracks)
    return out


def credits_for(artist, title, year=None, tracks=None):
    if not DISCOGS_TOKEN:
        return None
    rid = first_found(lambda a, t: discogs_release(a, t, year), artist, title)
    if not rid:
        return None
    return crew_from_release(dg(f"releases/{rid}"), rid, year, tracks)


def mark_release(info, rel, year, tracks):
    """Год и число треков релиза, с которого взят состав. late — это явно переиздание:
    вышел позже первого выхода больше чем на год или в нём заметно больше треков (бонусы)."""
    ry = rel.get("year") or 0
    rn = sum(1 for t in rel.get("tracklist", []) if t.get("type_", "track") == "track")
    info["ry"], info["rn"] = ry, rn
    late = bool(year and ry and int(ry) > int(year) + 1) or bool(tracks and rn > int(tracks) + 3)
    if late:
        info["late"] = 1
    else:
        info.pop("late", None)


def retranslate(packs):
    """Роли, оставшиеся по-английски (словарь пополнили позже), — перевести; служебные — убрать. Без сети."""
    n = 0
    for p in packs.values():
        for info in p.values():
            crew = []
            for row in info.get("crew", []):
                parts = [x.strip() for x in row[1].split(",")]
                new = []
                for x in parts:
                    if re.search(r"[a-z]", x):
                        if SKIP_ROLES.search(x):
                            continue
                        x = ru_role(x)
                    if x not in new:
                        new.append(x)
                if new != parts:
                    n += 1
                if new:
                    crew.append([row[0], ", ".join(new)] + row[2:])
            if "crew" in info:
                info["crew"] = crew
    return n


# ---------- поиск релиза для состава: каскад ----------
# Точный поиск по названию часто промахивается: «Fugu, Vol. 1» в архиве и «Fugu 1» в Discogs,
# «(Remastered Edition)», другая письменность. Поэтому:
#   1) запись Discogs, которую уже нашёл dates.py (dates.json → ids.dg) — без поисковых запросов;
#   2) поиск мастеров/релизов по нескольким формам названия с мягким сравнением (как в dates.py);
#   3) дискография исполнителя в Discogs;
# и у найденного мастера — первое издание с кредитами (раннее в год выхода, иначе основное).

def simple_title(t):
    """«Fugu, Vol. 1 (Remastered Edition)» → «fugu 1»: без пометок изданий, Vol./Part/No. и знаков."""
    from parser import clean_title
    t = clean_title(t or "").lower()
    t = re.sub(r"\s*[\(\[][^\)\]]*\b(live|demo|ost|soundtrack|original)\b[^\)\]]*[\)\]]", "", t)
    t = re.sub(r"\b(vol(ume)?|pt|part|no|number|chapter|ч(асть)?)\b\.?", " ", t)
    return norm(t)


def title_score(a, theirs):
    from enrich import title_match
    ours = [a["title"]] + ([a["title_full"]] if a.get("title_full") else [])
    sc = max(title_match(o, theirs or "") for o in ours)
    # «Fugu 1» = «Fugu, Vol. 1», «666» = «6 6 6»: сравнение упрощённых форм без пробелов
    flat = lambda x: simple_title(x).replace(" ", "")
    if flat(theirs) and flat(theirs) in {flat(o) for o in ours}:
        sc = max(sc, 0.97)
    if norm(theirs or "") in {norm(o) for o in ours}:
        sc = max(sc, 1.05)       # точное совпадение выше любых частичных
    # «X / Y», «Подзаголовок: Название», «Подзаголовок, Название», «Moondog In Europe» при нашем «In Europe»
    # — ниже точного: «Moon Safari / The Virgin Suicides» не должен обойти сам «Moon Safari»
    parts = [x for x in re.split(r"\s*/\s*|\s*:\s+|,\s+", theirs or "") if x.strip()]
    if len(parts) > 1:
        sc = max([sc] + [0.9 * max(title_match(o, x) for o in ours) for x in parts])
    for name in [first_artist(a.get("artist") or "")]:
        if name and norm(theirs or "").startswith(norm(name) + " "):
            sc = max(sc, 0.95 * title_match(a["title"], norm(theirs)[len(norm(name)) + 1:]))
    return sc


def artist_score(a, theirs):
    from dates import names
    from enrich import latin
    from difflib import SequenceMatcher
    theirs = re.sub(r"\s*\(\d+\)|\*", "", theirs or "")
    ours = names(a.get("artist")) + artist_variants(a.get("artist") or "")[:2]
    # «Аквариум» и «Aquarium»: сравниваем и в транслите
    return max(max(similar(x, y), SequenceMatcher(None, latin(x), latin(y)).ratio())
               for x in names(theirs) for y in ours)


def popularity(r):
    """Сколько людей держат запись в коллекции: у основного мастера альбома их на порядки больше,
    чем у случайного одноимённого издания или бокс-сета."""
    import math
    c = r.get("community") or (r.get("stats") or {}).get("community") or {}
    return math.log10((c.get("have") or c.get("in_collection") or 0) + 1)


def pick(results, a, title_of, artist_of, n=1):
    """Лучшие кандидаты: название ≥ 0.85, исполнитель ≥ 0.6; выше — точнее название, ближе год, популярнее."""
    out = []
    y = int(a["year"]) if str(a.get("year") or "").isdigit() else None
    for r in results:
        t, ar = title_score(a, title_of(r)), artist_score(a, artist_of(r))
        if t < 0.85 or ar < 0.6:
            continue
        ry = int(r.get("year") or 0) or None
        sc = t + ar - (min(abs(ry - y), 10) * 0.03 if y and ry else 0.05) + 0.06 * popularity(r)
        out.append((sc, r))
    out.sort(key=lambda x: -x[0])
    rs = [r for _, r in out[:n]]
    return rs if n > 1 else (rs[0] if rs else None)


def search_release(a):
    """До трёх кандидатов [('m'|'r', id), …] поиском по нескольким формам названия."""
    titles = list(dict.fromkeys(x for x in (a["title"], simple_title(a["title"]), a.get("title_full"),
                                            re.sub(r"[^\w]+", " ", a["title"]).strip()) if x))
    split = lambda r: (r.get("title") or "").partition(" - ")
    out = []
    for kind in ("master", "release"):
        for t in titles[:3]:
            data = dg("database/search?" + urllib.parse.urlencode(
                {"type": kind, "artist": first_artist(a["artist"]), "release_title": t, "per_page": 25}))
            out += [(kind[0], r["id"]) for r in pick(data.get("results", []), a, lambda r: split(r)[2], lambda r: split(r)[0], 3)]
            if out:
                return list(dict.fromkeys(out))[:3]
    # свободный поиск: «исполнитель название» одной строкой
    data = dg("database/search?" + urllib.parse.urlencode({"q": f"{first_artist(a['artist'])} {simple_title(a['title'])}", "per_page": 25}))
    rs = pick([x for x in data.get("results", []) if x.get("type") in ("master", "release")], a,
              lambda r: split(r)[2], lambda r: split(r)[0], 3)
    return [(r["type"][0], r["id"]) for r in rs]


_artist_rel = {}


def artist_release(a):
    """Альбом в дискографии исполнителя на Discogs (основная роль): ('m'|'r', id) или None."""
    from genres import is_various
    if is_various(a.get("artist")):
        return None
    for name in dict.fromkeys([first_artist(a["artist"])] + artist_variants(a["artist"])[:2]):
        key = norm(name)
        if key not in _artist_rel:
            data = dg("database/search?" + urllib.parse.urlencode({"type": "artist", "q": name, "per_page": 5}))
            ids = [r["id"] for r in data.get("results", [])
                   if similar(re.sub(r"\s*\(\d+\)", "", r.get("title", "")), name) >= 0.9][:2]
            rels = []
            for aid in ids:
                for page in (1, 2, 3):
                    d = dg(f"artists/{aid}/releases?" + urllib.parse.urlencode({"sort": "year", "per_page": 100, "page": page}))
                    rels += [r for r in d.get("releases", []) if r.get("role") == "Main"]
                    if page >= (d.get("pagination") or {}).get("pages", 1):
                        break
            _artist_rel[key] = rels
        rs = pick(_artist_rel[key], a, lambda r: r.get("title"), lambda r: r.get("artist"), 3)
        if rs:
            return [("m" if r.get("type") == "master" else "r", r["id"]) for r in rs]
    return []


def release_with_credits(kind, did, year, tracks):
    """(id релиза, состав) с непустым составом (после фильтра ролей: одни авторы песен — не состав).
    Порядок: основное издание мастера, если оно того же года; ранние издания года выхода;
    основное в любом случае; остальные. До 8 релизов."""
    def crew_of(rid):
        rel = dg(f"releases/{rid}")
        c = crew_from_release(rel, rid, year, tracks)
        n = len(rel.get("extraartists") or []) + sum(len(t.get("extraartists") or []) for t in rel.get("tracklist", []))
        TRACE.append(f"r{rid}:{rel.get('year')}:{n}кр:{len(c['crew']) if c else 0}")
        return c if c and c["crew"] else None
    if kind == "r":
        rel = dg(f"releases/{did}")
        c = crew_from_release(rel, did, year, tracks)
        TRACE.append(f"r{did}:{rel.get('year')}:{rel.get('title')}:m{rel.get('master_id')}")
        if (c and len(c["crew"]) >= 4) or not rel.get("master_id"):
            return did, c
        kind, did = "m", rel["master_id"]
    m = dg(f"masters/{did}")
    main, my = m.get("main_release"), str(m.get("year") or "")
    TRACE.append(f"m{did}:{my}:{m.get('title')}:main{main}")
    vs = dg(f"masters/{did}/versions?" + urllib.parse.urlencode({"sort": "released", "sort_order": "asc", "per_page": 100}))
    versions = [v for v in vs.get("versions", []) if "Unofficial" not in str(v.get("format") or "")]
    same = [v["id"] for v in versions if year and str(v.get("released") or "")[:4] == str(year)]
    order = ([main] if main and year and my == str(year) else []) + same[:4] + ([main] if main else []) + [v["id"] for v in versions][:4]
    # первое издание, где в составе хотя бы 4 человека; иначе самое полное из проверенных
    # (у основного издания Sgt. Pepper в кредитах почти одна обложка)
    best = (None, None)
    for rid in list(dict.fromkeys(order))[:8]:
        c = crew_of(rid)
        if c and len(c["crew"]) >= 4:
            return rid, c
        if c and (not best[1] or len(c["crew"]) > len(best[1]["crew"])):
            best = (rid, c)
    # у ранних изданий классики музыканты часто не указаны вовсе (Sgt. Pepper — один продюсер),
    # полные кредиты — у ремастеров и юбилейных изданий: до 4 таких, от новых (покажется «по переизданию»)
    seen = set(order)
    if best[1] and len(best[1]["crew"]) >= 4:
        return best
    # у классики изданий тысячи — первая сотня по дате вся старая; новые берём отдельным запросом
    late_vs = dg(f"masters/{did}/versions?" + urllib.parse.urlencode({"sort": "released", "sort_order": "desc", "per_page": 100}))
    re_ed = [v["id"] for v in late_vs.get("versions", []) if v["id"] not in seen
             and "Unofficial" not in str(v.get("format") or "")
             and re.search(r"remaster|anniversary|deluxe|expanded|reissue", str(v.get("format") or "") + " " + str(v.get("title") or ""), re.I)]
    for rid in re_ed[:4]:
        c = crew_of(rid)
        if c and (not best[1] or len(c["crew"]) > len(best[1]["crew"])):
            best = (rid, c)
            if len(c["crew"]) >= 4:
                break
    return best


TRACE = []   # что проверено для последнего альбома — в лог, если состав не нашёлся


def find_crew(a, dates):
    """Состав для альбома каскадом. Возвращает (crew-словарь или None, откуда)."""
    year, tracks = a.get("year"), a.get("tracks")
    tried = []
    TRACE.clear()
    known = (((dates.get(str(a["id"])) or {}).get("ids") or {}).get("dg") or "")
    steps = []
    if known:
        steps.append(("dates", lambda: [(known[0], int(known[1:]))]))
    steps += [("поиск", lambda: search_release(a)), ("дискография", lambda: artist_release(a))]
    for name, fn in steps:
        try:
            cands = fn() or []
        except Exception as e:
            print(f"  {name}: {e}")
            continue
        for found in cands:
            if found in tried:
                continue
            tried.append(found)
            try:
                rid, c = release_with_credits(found[0], found[1], year, tracks)
            except Exception as e:      # устаревший номер в dates.json (404) и т.п. — к следующему кандидату
                print(f"  {name}: {e}")
                continue
            if c:
                return c, name
    return None, ("нет кредитов" if tried else "не найден")


# ---------- люди в нескольких альбомах ----------
# wiki/people.json: {"discogs id": ["Имя", [[номер альбома, "роль"], ...]]} — только те,
# кто есть в составе хотя бы двух альбомов архива. Карточка подчёркивает их имена.
PEOPLE = WIKI / "people.json"
NAMES = WIKI / "names.json"      # discogs id → имя в базе (для заголовка в окне «где ещё»)


def has_ids(info):
    return all(len(r) > 2 for r in info.get("crew", []))


def backfill_ids(packs, deadline, names, albums):
    """Старые составы: без discogs id или без отметки релиза (ry). Перечитываем тот же релиз (номер в src);
    если это позднее издание — берём самое раннее издание того же мастера в год первого выхода."""
    by_id = {a["id"]: a for a in albums}
    n = 0
    for k in sorted(packs):
        for aid, info in packs[k].items():
            a = by_id.get(int(aid)) or {}
            y = str(a.get("year") or "")
            # год альбома поправили (голосование, years_fix) — релиз теперь поздний, а пометки нет: перевыбрать
            stale = y.isdigit() and int(info.get("ry") or 0) > int(y) + 1 and not info.get("late")
            # ry ставится вместе с id; у людей без страницы в Discogs id нет вовсе — их не перечитываем
            if not info.get("crew") or ("ry" in info and not stale):
                continue
            m = re.search(r"/release/(\d+)", info.get("src", ""))
            if not m:
                continue
            if time.time() > deadline:
                return n
            year, tracks = a.get("year"), a.get("tracks")
            try:
                rid = m.group(1)
                rel = dg(f"releases/{rid}")
                if year and int(rel.get("year") or 0) > int(year) + 1 and rel.get("master_id"):
                    better = original_release(rel["master_id"], year)
                    if better and str(better) != rid:
                        rid, rel = str(better), dg(f"releases/{better}")
                c = crew_from_release(rel, rid, year, tracks)
            except Exception as e:
                print(f"  состав {aid}: {e}")
                continue
            if c:
                names.update({str(i): v for i, v in c.pop("_names").items()})
                info.pop("late", None)
                info.update(c)
                n += 1
    return n


def build_people(packs, albums, names):
    known = {a["id"] for a in albums}
    seen = {}
    for p in packs.values():
        for aid, info in p.items():
            if int(aid) not in known:
                continue
            for row in info.get("crew", []):
                if len(row) > 2:
                    seen.setdefault(str(row[2]), {})[int(aid)] = (row[0], row[1])
    out = {}
    for pid, alb in seen.items():
        if len(alb) < 2:
            continue
        first = min(alb, key=lambda a: a)
        out[pid] = [names.get(pid) or alb[first][0], [[a, alb[a][1]] for a in sorted(alb)]]
    PEOPLE.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len(out)


# ---------- перевод английских текстов ----------
# wiki/tr.json: {id: {"src": хэш английского текста, "ru": перевод, "auto": 1 если машинный}}
# Ручные переводы лежат там же; если статья в Википедии изменится, хэш не совпадёт и
# текст переведётся заново.
TR = WIKI / "tr.json"
MM_DAILY = 4500     # MyMemory без ключа даёт ~5000 знаков в сутки


def src_hash(text):
    import hashlib
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def mymemory(text):
    """Машинный перевод через бесплатный MyMemory: кусками до 450 знаков по предложениям."""
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?…])\s+|\n", text):
        if len(cur) + len(sent) + 1 > 450 and cur:
            parts.append(cur)
            cur = ""
        cur = (cur + " " + sent).strip()
    if cur:
        parts.append(cur)
    out = []
    for part in parts:
        pace("mm", 1.0)
        r = get_json("https://api.mymemory.translated.net/get?" + urllib.parse.urlencode({"q": part, "langpair": "en|ru"}))
        t = (r.get("responseData") or {}).get("translatedText") or ""
        if r.get("responseStatus") not in (200, "200") or "MYMEMORY WARNING" in t.upper() or not t:
            raise RuntimeError("MyMemory: лимит или ошибка")
        out.append(t)
    return " ".join(out)


def translate_all(packs_all):
    tr = load(TR, {})
    spent = 0
    for k, p in packs_all.items():
        for aid, info in p.items():
            if info.get("lang") != "en" or not info.get("text"):
                info.pop("ru", None)
                continue
            h = src_hash(info["text"])
            t = tr.get(aid)
            if not t or t.get("src") != h:
                if spent + len(info["text"]) > MM_DAILY:
                    continue
                try:
                    t = tr[aid] = {"src": h, "ru": mymemory(info["text"]), "auto": 1}
                    spent += len(info["text"])
                    print(f"  автоперевод: {aid}")
                except Exception as e:
                    print(" ", e)
                    spent = MM_DAILY
                    continue
            info["ru"] = t["ru"]
            if t.get("auto"):
                info["auto"] = 1
            else:
                info.pop("auto", None)
    TR.write_text(json.dumps(tr, ensure_ascii=False, indent=0), encoding="utf-8")


# ---------- проход по архиву ----------

def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def main():
    args = sys.argv[1:]
    minutes = float(args[args.index("--minutes") + 1]) if "--minutes" in args else 45
    only = {int(x) for x in args[args.index("--only") + 1].split(",")} if "--only" in args else None
    deadline = time.time() + minutes * 60
    WIKI.mkdir(exist_ok=True)
    albums = load(ROOT / "albums.json", [])
    state = load(STATE, {})
    packs = {}

    def pack(k):
        if k not in packs:
            packs[k] = load(WIKI / f"pack-{k}.json", {})
        return packs[k]

    now = time.time()

    def due(a):
        if only:
            return a["id"] in only
        st = state.get(str(a["id"]))
        # «не нашлось» (там время проверки) перепроверяем раз в месяц
        return st is None or (isinstance(st, (int, float)) and now - st > RETRY_DAYS * 86400)

    names = load(NAMES, {})
    todo = [a for a in albums if a.get("artist") and not a["title"].startswith("http") and due(a)]
    print(f"К проверке: {len(todo)}")
    done = found = 0
    for a in todo:
        if time.time() > deadline:
            print("Время вышло, продолжу в следующий раз")
            break
        artist, title = a["artist"], a["title"]
        try:
            w = wiki_for(artist, title, a["id"])
            c = credits_for(artist, title, a.get("year"), a.get("tracks"))
        except Exception as e:     # сеть: не запоминаем, попробуем в следующий раз
            print(f"  ошибка ({e}): {artist} — {title}")
            continue
        info = {}
        old = pack(a["id"] // PACK).get(str(a["id"])) or {}
        if w:
            info.update(w)
        elif old.get("about") == "artist":
            # статьи об альбоме всё ещё нет — оставляем найденную статью об исполнителе
            info.update({k: old[k] for k in ("lang", "text", "url", "about", "ru", "auto") if k in old})
        if c:
            names.update({str(i): v for i, v in c.pop("_names").items()})
            info.update(c)
        elif old.get("crew"):
            # строгий поиск не нашёл, а каскад раньше нашёл — не теряем
            info.update({k: old[k] for k in ("crew", "src", "ry", "rn", "late") if k in old})
        p = pack(a["id"] // PACK)
        if info:
            p[str(a["id"])] = info
            state[str(a["id"])] = "ok" if w or c else int(time.time())
            found += 1
        else:
            p.pop(str(a["id"]), None)
            state[str(a["id"])] = int(time.time())
        done += 1
        print(f"{'+' if info else '-'} {'W' + w['lang'] if w else '  '} {'C' + str(len(c['crew'])) if c else '  '}  {artist} — {title}")
        if done % 20 == 0:
            save(packs, state)
    # состава нет — ищем каскадом (раз в 30 дней на альбом; раньше состав искался только вместе со статьёй)
    if DISCOGS_TOKEN:
        dates = load(ROOT / "dates.json", {})
        cn, why = 0, {}
        todo_c = [a for a in albums if a.get("artist") and not a["title"].startswith("http")
                  and (not only or a["id"] in only)
                  and len((pack(a["id"] // PACK).get(str(a["id"])) or {}).get("crew") or []) < 4
                  and (only or not isinstance(state.get("c3:" + str(a["id"])), (int, float))
                       or now - state["c3:" + str(a["id"])] > RETRY_DAYS * 86400)]
        # сначала те, чью запись в Discogs уже знает dates.py — это дёшево
        todo_c.sort(key=lambda a: not ((dates.get(str(a["id"])) or {}).get("ids") or {}).get("dg"))
        print(f"Без состава к проверке: {len(todo_c)}")
        for a in todo_c:
            if time.time() > deadline:
                break
            try:
                c, how = find_crew(a, dates)
            except Exception as e:
                print(f"  состав ({e}): {a['artist']} — {a['title']}")
                continue
            state["c3:" + str(a["id"])] = int(time.time())
            why[how] = why.get(how, 0) + 1
            print(f"{'+' if c else '-'} состав [{how}] {a['artist']} — {a['title']}" + ("" if c else "  " + " ".join(TRACE)[:400]))
            info = pack(a["id"] // PACK).setdefault(str(a["id"]), {})
            if c and len(c["crew"]) > len(info.get("crew") or []):
                names.update({str(i): v for i, v in c.pop("_names").items()})
                info.pop("late", None)
                info.update(c)
                cn += 1
            elif not info:
                pack(a["id"] // PACK).pop(str(a["id"]), None)
        print(f"Состав найден: {cn}; итоги поиска: {why}")
    # статьи об альбоме нет — статья об исполнителе (раз в 30 дней на альбом, кэш по исполнителю)
    acache, an = {}, 0
    for a in albums:
        if time.time() > deadline:
            break
        if not a.get("artist") or a["title"].startswith("http") or (only and a["id"] not in only):
            continue
        info = pack(a["id"] // PACK).get(str(a["id"])) or {}
        st = state.get("a" + str(a["id"]))
        if info.get("text") or (isinstance(st, (int, float)) and now - st < RETRY_DAYS * 86400):
            continue
        if not isinstance(state.get(str(a["id"])), (str, int, float)):
            continue   # сам альбом ещё не проверяли
        try:
            w = artist_wiki(a["artist"], acache)
        except Exception as e:
            print(f"  об исполнителе ({e}): {a['artist']}")
            continue
        state["a" + str(a["id"])] = int(time.time())
        if w:
            info.update(w)
            pack(a["id"] // PACK)[str(a["id"])] = info
            an += 1
    print(f"Справка об исполнителе добавлена: {an}")
    # переводы и подсветка людей работают по всем пакам
    for f in WIKI.glob("pack-*.json"):
        pack(int(f.stem.split("-")[1]))
    if DISCOGS_TOKEN:
        print(f"Составы с discogs id дополнены: {backfill_ids(packs, deadline, names, albums)}")
    save(packs, state)
    NAMES.write_text(json.dumps(names, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    # переводы: применяем ко всем пакам (и докидываем машинный перевод новым английским текстам)
    for f in WIKI.glob("pack-*.json"):
        pack(int(f.stem.split("-")[1]))
    translate_all(packs)
    print(f"Роли переведены заново: {retranslate(packs)}")
    save(packs, state)
    left = sum(1 for p in packs.values() for i in p.values() if i.get("crew") and "ry" not in i)
    late = sum(1 for p in packs.values() for i in p.values() if i.get("late"))
    print(f"Состав с переиздания (late): {late}")
    print(f"Людей больше чем в одном альбоме: {build_people(packs, albums, names)}; составов без отметки релиза: {left}")
    print(f"Готово: проверено {done}, со справкой {found}. Всего со справкой: {sum(1 for k, v in state.items() if v == 'ok' and k.isdigit())}")


def save(packs, state):
    for k, p in packs.items():
        (WIKI / f"pack-{k}.json").write_text(json.dumps(p, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    STATE.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
