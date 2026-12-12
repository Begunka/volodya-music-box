"""Диагностика: что базы отвечают про альбом. Ничего не меняет.

python bot/probe.py 780            — по номеру альбома
python bot/probe.py 780 "Shin Jung Hyun"   — плюс другое написание исполнителя

Печатает только найденные названия/имена/годы, без адресов запросов (в них токен).
"""
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import enrich as E  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def dg(path, **params):
    import os
    import time
    params["token"] = os.environ.get("DISCOGS_TOKEN", "")
    time.sleep(1.1)
    try:
        return E.get_json("https://api.discogs.com/" + path + "?" + urllib.parse.urlencode(params))
    except Exception as e:
        print("   ошибка Discogs:", str(e)[:60])
        return {}


def mb(path):
    import time
    time.sleep(1.1)
    try:
        return E.get_json("https://musicbrainz.org/ws/2/" + path)
    except Exception as e:
        print("   ошибка MB:", str(e)[:60])
        return {}


def editions():
    """Сухой прогон lookup_edition по альбомам без подтверждённого года."""
    import os
    E.DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN") or None
    al = json.loads((ROOT / "albums.json").read_text(encoding="utf-8"))
    todo = [a for a in al if not a.get("year_checked") and a.get("artist") and not a["title"].startswith("http")]
    for a in sorted(todo, key=lambda a: -a["id"]):
        print(f"\n№{a['id']} {a['artist']} — {a['title']} | пост {a.get('date')} треков {a.get('tracks')}")
        try:
            r = E.lookup_edition(a["artist"], a["title"], a.get("date"), a.get("tracks"))
        except Exception as e:
            r = None
            print("  ошибка", str(e)[:60])
        print("  =>", r and (r[1], r[2], r[3], r[4]))


def main():
    if sys.argv[1] == "all":
        return editions()
    aid = int(sys.argv[1])
    a = next(x for x in json.loads((ROOT / "albums.json").read_text(encoding="utf-8")) if x["id"] == aid)
    import os
    E.DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN") or None
    rels = [x[2:] for x in sys.argv[2:] if x.startswith("r:")]
    names = [a["artist"]] + [x for x in sys.argv[2:] if not x.startswith("r:")]
    for rid in rels:   # «r:123» — показать релиз Discogs и его мастер
        r = dg(f"releases/{rid}")
        print(f"релиз {rid}:", r.get("title"), r.get("year"), r.get("released"), r.get("genres"), r.get("styles"),
              "мастер", r.get("master_id"), "|", (r.get("notes") or "")[:400].replace("\n", " "))
        if r.get("master_id"):
            m = dg(f"masters/{r['master_id']}")
            print("  мастер:", m.get("title"), m.get("year"))
            v = dg(f"masters/{r['master_id']}/versions", per_page=20, sort="released")
            print("  версии:", [(x.get("title"), x.get("released"), x.get("format")) for x in v.get("versions", [])])
        return
    print(f"№{aid}: {a['artist']} — {a['title']} ({a.get('year')})")
    for v in E.spaced(E.first_artist(a["artist"])):
        d = mb("artist/?fmt=json&limit=10&query=" + urllib.parse.quote(f'artist:"{v}" OR alias:"{v}"'))
        print(f" слоги «{v}»:", [(x.get("name"), x.get("score"), [y.get("name") for y in x.get("aliases", [])][:4]) for x in d.get("artists", [])])
    print("MB варианты имени:", E.artist_variants(a["artist"]))
    for name in names:
        print(f"\n== {name}")
        for q in (f'artist:"{name}" OR alias:"{name}"', f"artist:({name})~ OR alias:({name})~"):
            d = mb("artist/?fmt=json&limit=5&query=" + urllib.parse.quote(q))
            print(f" MB [{q[:30]}…]:", [(x.get("name"), x.get("score"), [y.get("name") for y in x.get("aliases", [])][:5])
                                        for x in d.get("artists", [])[:5]])
        for params in ({"type": "artist", "q": name}, {"type": "release", "artist": name}, {"type": "release", "q": name}):
            d = dg("database/search", per_page=10, **params)
            print(f" DG {params}:", [(r.get("title"), r.get("year"), r.get("id")) for r in d.get("results", [])[:10]])
    import genres as G
    print("\nжанры по исполнителю:", G.discogs_artist(a["artist"]))
    disco = E.discography(a["artist"])
    print("дискография:", len(disco), "записей")
    for t, y in sorted(disco, key=lambda x: -E.title_match(a["title"], x[0]))[:15]:
        print(f"   {E.title_match(a['title'], t):.2f} {y} {t}")
    print("год по дискографии:", E.lookup_discography(a["artist"], a["title"]))
    d = dg("database/search", per_page=10, q=a["title"])
    print("\n DG по названию:", [(r.get("title"), r.get("year"), r.get("type")) for r in d.get("results", [])[:10]])


if __name__ == "__main__":
    main()
