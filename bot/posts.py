"""Привязка альбомов к постам канала по публичной ленте t.me/s/volodyamusicbox.

Бот привязывает пост, когда видит его (вебхук, scan_channel). Здесь — добор для тех
альбомов, у которых post_url нет: читаем публичную веб-ленту канала (без токена,
ничего не пересылаем), разбираем тексты постов и ищем совпадения.

  1) parse_post + ключ «исполнитель|название» (как у бота);
  2) мягко: и исполнитель, и название (без мусора вроде Remastered) встречаются
     в тексте поста — только если такой пост ровно один и он ни к чему не привязан.

python bot/posts.py            — только отчёт
python bot/posts.py --apply    — записать найденное в albums.json и пересобрать data.json
python bot/posts.py --export result.json [--apply]
    — вместо веб-ленты взять экспорт истории канала из Telegram Desktop
      (Экспорт истории → формат JSON, медиа не нужны). Веб-лента у канала
      может быть закрыта (t.me/s/… перенаправляет на t.me/…, если запрещено копирование).
"""
import html
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from parser import parse_post, is_track_post, album_key, clean_title, norm, flatten_export_text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CHANNEL = "volodyamusicbox"
URL = f"https://t.me/s/{CHANNEL}"


class Feed(HTMLParser):
    """Достаёт из страницы ленты посты: номер, текст (с переводами строк), ссылки."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts, self.cur, self.depth, self.link = [], None, 0, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "div" and a.get("data-post", "").startswith(CHANNEL + "/"):
            self.cur = {"id": int(a["data-post"].split("/")[1]), "text": [], "links": {}, "audio": False}
            self.posts.append(self.cur)
            self.depth = 0
            return
        if self.cur is None:
            return
        if "tgme_widget_message_document_audio" in cls or "tgme_widget_message_voice" in cls:
            self.cur["audio"] = True
        if tag == "div" and "tgme_widget_message_text" in cls:
            self.depth = 1
            return
        if self.depth:
            if tag == "div":
                self.depth += 1
            elif tag == "br":
                self.cur["text"].append("\n")
            elif tag == "a" and a.get("href"):
                self.link = [a["href"], []]

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "a" and self.link:
            href, parts = self.link
            self.cur["links"]["".join(parts).strip()] = href
            self.link = None
        elif tag == "div":
            self.depth -= 1

    def handle_data(self, data):
        if self.depth:
            self.cur["text"].append(data)
            if self.link:
                self.link[1].append(data)


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (archive-linker)"})
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
                if "?before=" not in url:
                    print(f"  лента: {r.status} {r.geturl()} {len(body)} байт, data-post: {body.count('data-post=')}")
                return body
        except Exception as e:
            print(f"  {url}: {e}, повтор")
            time.sleep(5 * (i + 1))
    raise RuntimeError("лента не отвечает")


def read_channel():
    """Все текстовые посты канала, от новых к старым (по 20 на страницу)."""
    posts, before = {}, None
    while True:
        f = Feed()
        f.feed(get(URL + (f"?before={before}" if before else "")))
        page = [p for p in f.posts if p["id"] not in posts]
        if not page:
            break
        for p in page:
            p["text"] = html.unescape("".join(p["text"])).strip()
            posts[p["id"]] = p
        before = min(p["id"] for p in page)
        if len(posts) % 400 < 20:
            print(f"  прочитано {len(posts)} постов, дошёл до №{before}")
        if before <= 1:
            break
        time.sleep(0.7)
    return posts


def read_export(path):
    """Посты из экспорта Telegram Desktop (result.json)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    posts = {}
    for m in data.get("messages", []):
        if m.get("type") != "message":
            continue
        text, links = flatten_export_text(m.get("text", ""))
        audio = m.get("media_type") in ("audio_file", "voice_message")
        posts[m["id"]] = {"id": m["id"], "text": text.strip(), "links": links, "audio": audio}
    return posts


def soft(s):
    return norm(clean_title(s or ""))


def main():
    apply = "--apply" in sys.argv
    albums = json.loads((ROOT / "albums.json").read_text(encoding="utf-8"))
    if "--export" in sys.argv:
        posts = read_export(sys.argv[sys.argv.index("--export") + 1])
    else:
        posts = read_channel()
        if not posts:
            sys.exit("Веб-лента канала закрыта. Нужен экспорт истории: python bot/posts.py --export result.json")
    print(f"Постов с текстом: {sum(1 for p in posts.values() if p['text'])}, всего {len(posts)}")

    used = {int(a["post_url"].rsplit("/", 1)[1]) for a in albums if a.get("post_url")}
    missing = [a for a in albums if not a.get("post_url")]
    by_key = {}
    for a in missing:
        by_key.setdefault(album_key(a.get("artist"), a["title"]), a)
        if a.get("title_full"):
            by_key.setdefault(album_key(a.get("artist"), a["title_full"]), a)

    found = {}          # album id -> (post id, как нашли)
    free = [p for pid, p in sorted(posts.items()) if pid not in used and p["text"]
            and not p["audio"] and not is_track_post(p["text"])]
    # 1) точный ключ
    for p in free:
        parsed = parse_post(p["text"], p["links"])
        if not parsed:
            continue
        a = by_key.get(album_key(parsed.get("artist"), parsed.get("title")))
        if a and a["id"] not in found:
            found[a["id"]] = (p["id"], "ключ")
    taken = {pid for pid, _ in found.values()}
    # 2) мягко: исполнитель и название в тексте, единственный такой пост
    for a in missing:
        if a["id"] in found:
            continue
        ar, ti = soft(a.get("artist")), soft(a["title"])
        if len(ti) < 3 or len(ar) < 2:
            continue
        hits = [p for p in free if p["id"] not in taken
                and ti in norm(p["text"]) and ar in norm(p["text"])]
        if len(hits) == 1:
            found[a["id"]] = (hits[0]["id"], "текст")
            taken.add(hits[0]["id"])

    left = [a for a in missing if a["id"] not in found]
    print(f"\nБыло с постом: {len(albums) - len(missing)} из {len(albums)}")
    print(f"Найдено сейчас: {len(found)} (по ключу {sum(1 for v in found.values() if v[1] == 'ключ')},"
          f" по тексту {sum(1 for v in found.values() if v[1] == 'текст')})")
    print(f"Поста нет: {len(left)}")
    for a in missing:
        if a["id"] in found:
            pid, how = found[a["id"]]
            print(f"  + {a['id']}: {a.get('artist')} — {a['title']} → /{pid} ({how})")
    print("\nБез поста:")
    for a in left:
        print(f"  - {a['id']}: {a.get('artist')} — {a['title']}")

    if apply and found:
        for a in albums:
            if a["id"] in found:
                a["post_url"] = f"https://t.me/{CHANNEL}/{found[a['id']][0]}"
        tmp = ROOT / "albums.tmp"
        tmp.write_text(json.dumps(albums, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(ROOT / "albums.json")
        from bot import export_site_data   # noqa: E402
        export_site_data(albums)
        print("Записано в albums.json и data.json")


if __name__ == "__main__":
    main()
