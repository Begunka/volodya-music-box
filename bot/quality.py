"""Качество данных архива: жанры, стили и год первого выхода. Без сети.

  • norm_tags(genres, styles) — одна нормализация для data.json: синонимы стилей
    (Bossa Nova → Bossanova) и стиль, совпадающий с названием жанра (Hip Hop / Hip Hop),
    убирается — иначе в панели жанров два «Хип-хопа».
  • год первого выхода — голосование источников по доказательствам из dates.json
    (Википедия en/ru, Wikidata, MusicBrainz, Discogs), как дни рождения в dates.py:
      1) год английской Википедии, если его подтверждает ещё кто-то (ru, Wikidata, MB,
         Discogs или сам архив);
      2) иначе год, который называют два семейства (wiki / mb / dg), — но только если он
         РАНЬШЕ года в архиве: более поздний год без en чаще всего год переиздания;
      3) иначе год архива как есть (минимум Discogs/MusicBrainz/поста при добавлении).
    years_fix.json в корне — ручные поправки {"номер": "1967"}, сильнее всего.
  • python bot/quality.py --report — что голосование поменяет и где источники спорят.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATES = ROOT / "dates.json"
YEARS_FIX = ROOT / "years_fix.json"
GENRES_FIX = ROOT / "genres_fix.json"
RULES = 1   # поменять правила — увеличить, чтобы бот пересобрал архив

# ---------- жанры ----------

STYLE_SYNONYMS = {"Bossa Nova": "Bossanova", "Hip-Hop": "Hip Hop", "Hiphop": "Hip Hop",
                  "Rock'n'Roll": "Rock & Roll", "Rock And Roll": "Rock & Roll",
                  "Synthpop": "Synth-pop", "Drum and Bass": "Drum n Bass", "Drum & Bass": "Drum n Bass"}


def norm_tags(genres, styles):
    genres = list(dict.fromkeys(genres or []))
    out = []
    for s in styles or []:
        s = STYLE_SYNONYMS.get(s, s)
        if s not in genres and s not in out:
            out.append(s)
    return genres, out


# ---------- год ----------

def _load(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def years_seen(rec):
    """{источник: самый ранний год} из доказательств dates.json (mbp — неполная дата MB — не в счёт)."""
    out = {}
    for src, vals in ((rec or {}).get("seen") or {}).items():
        if src in ("mbp", "post"):
            continue
        vals = vals if isinstance(vals, list) else [vals]
        ys = [int(str(v)[:4]) for v in vals if str(v)[:4].isdigit()]
        key = "en" if src == "enp" else src          # enp — английская статья знает только месяц
        if ys and key in FAMILY:
            out[key] = min(min(ys), out.get(key, 9999))
    return out


FAMILY = {"en": "wiki", "ru": "wiki", "wd": "wiki", "mb": "mb", "dg": "dg"}


def vote(a, rec):
    """(год, почему) или (None, …), если менять нечего. Только по уже собранным доказательствам."""
    cur = int(a["year"]) if str(a.get("year") or "").isdigit() else None
    ys = years_seen(rec)
    if "en" in ys:
        y = ys["en"]
        others = [s for s, v in ys.items() if s != "en" and v == y]
        if others or cur == y:
            return y, "en+" + "+".join(others or ["архив"])
    fams = {}
    for s, v in ys.items():
        fams.setdefault(v, set()).add(FAMILY[s])
    two = sorted(y for y, f in fams.items() if len(f) >= 2)
    if two and cur and two[0] < cur:
        return two[0], "+".join(s for s, v in ys.items() if v == two[0])
    return None, ""


def year_for(a, dates=None, fix=None):
    """Год для архива: ручная поправка → голосование → как есть. Возвращает (год-строка, источник)."""
    fix = _load(YEARS_FIX) if fix is None else fix
    f = fix.get(str(a["id"]))
    if f:
        return str(f), "manual"
    if a.get("year_src") == "manual":
        return a.get("year"), "manual"
    dates = _load(DATES) if dates is None else dates
    y, why = vote(a, dates.get(str(a["id"])))
    return (str(y), "vote") if y else (a.get("year"), a.get("year_src"))


def apply_fixes(albums, log=print):
    """Ручные поправки и голосование — прямо в albums.json (источник правды). True, если что-то поменялось.
    Год меняется только вместе с year_src, поэтому recheck() его не трогает (year_checked = True)."""
    dates, yfix, gfix = _load(DATES), _load(YEARS_FIX), _load(GENRES_FIX)
    changed = False
    for a in albums:
        y, src = year_for(a, dates, yfix)
        if y and str(y) != str(a.get("year")):
            old = a.get("year")
            if old and str(old).isdigit() and int(old) > int(y) and not a.get("reissue_year"):
                a["reissue_year"] = str(old)   # прежний год, скорее всего, от переиздания
            if a.get("reissue_year") and int(a["reissue_year"]) <= int(y):
                a.pop("reissue_year")
            a["year"], a["year_src"], a["year_checked"] = str(y), src, True
            a.pop("year_suspect", None)
            log(f"Год: №{a['id']} {a.get('artist')} — {a['title']}: {old} → {y} ({src})")
            changed = True
        g = gfix.get(str(a["id"]))
        if g and (a.get("genres") != g.get("genres", []) or a.get("styles") != g.get("styles", [])):
            a["genres"], a["styles"], a["genre_src"] = g.get("genres", []), g.get("styles", []), "manual"
            log(f"Жанры: №{a['id']} {a.get('artist')} — {a['title']}: {a['genres']} / {a['styles']}")
            changed = True
    return changed


def signature():
    import hashlib
    h = hashlib.sha1(str(RULES).encode())
    for p in (YEARS_FIX, GENRES_FIX):
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


# ---------- отчёт ----------

def report():
    albums = _load(ROOT / "albums.json")
    dates, yfix = _load(DATES), _load(YEARS_FIX)
    change, dispute, same, nodata = [], [], 0, 0
    for a in albums:
        rec = dates.get(str(a["id"]))
        ys = years_seen(rec)
        y, src = year_for(a, dates, yfix)
        line = f"№{a['id']} {a.get('artist')} — {a['title']}: архив {a.get('year')}"
        if str(y) != str(a.get("year")):
            change.append(f"{line} → {y} ({src}; {ys})")
        elif not ys:
            nodata += 1
        elif any(v != int(a["year"]) for v in ys.values()) and src != "manual":
            dispute.append(f"{line}; источники {ys}")
        else:
            same += 1
    print(f"Год совпадает с источниками: {same}, данных нет: {nodata}, "
          f"поменяется: {len(change)}, спорных: {len(dispute)}")
    print("\nПоменяется:")
    print("\n".join("  " + x for x in change) or "  —")
    print("\nСпорные (год оставлен, решить вручную через years_fix.json):")
    print("\n".join("  " + x for x in dispute) or "  —")
    tags = {}
    for a in albums:
        g, s = norm_tags(a.get("genres"), a.get("styles"))
        if s != (a.get("styles") or []):
            tags[a["id"]] = (a.get("styles"), s)
    print(f"\nСтили, которые поправит нормализация при экспорте: {len(tags)}")
    for k, (b, c) in tags.items():
        print(f"  №{k}: {b} → {c}")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    else:
        print(__doc__)
