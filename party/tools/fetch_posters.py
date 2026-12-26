"""Download a small poster for each movie in data/movies.json from Wikipedia into web/posters/<id>.jpg.

Run from party/: python3 tools/fetch_posters.py [--force]. Movies that already have a file are skipped.
The Wikipedia page for a movie is the first of PAGES[id], "<title> (<year> film)", "<title> (film)", "<title>"
that has a page image.
"""
import json, os, shutil, subprocess, sys, time, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(HERE, "web", "posters")
UA = {"User-Agent": "party-game-posters/1.0 (private family party game)"}
PAGES = {
    "aladdin": ["Aladdin (1992 Disney film)"],
    "james-bond": ["Dr. No (film)"],
    "star-trek": ["Star Trek II: The Wrath of Khan"],
    "harry-potter-and-the-sorcerers-stone": ["Harry Potter and the Philosopher's Stone (film)"],
}
WIDTH = 330          # a standard Wikimedia thumb size; other sizes get throttled


def get(url):
    for wait in (10, 30, 60, 120, 240):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read()
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            time.sleep(wait)
    raise SystemExit("Wikipedia keeps saying too many requests; try again later")


def thumb(title):
    p = {"action": "query", "format": "json", "prop": "pageimages", "piprop": "thumbnail", "pithumbsize": WIDTH,
         "pilicense": "any", "redirects": 1, "titles": title}
    pages = json.loads(get("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(p)))["query"].get("pages", {})
    for pg in pages.values():
        if "thumbnail" in pg:
            return pg["title"], pg["thumbnail"]["source"]
    return None


def shrink(path):
    """Make it a real JPEG, 300 px wide, with macOS sips if it is there (Wikipedia thumbs can be PNG)."""
    if shutil.which("sips"):
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "70", "--resampleWidth", "300",
                        path, "--out", path], check=True, capture_output=True)


def main():
    force = "--force" in sys.argv
    os.makedirs(OUT, exist_ok=True)
    movies = json.load(open(os.path.join(HERE, "data", "movies.json")))
    missing = []
    for m in movies:
        dest = os.path.join(OUT, m["id"] + ".jpg")
        if os.path.exists(dest) and not force:
            continue
        names = PAGES.get(m["id"], []) + ([f"{m['title']} ({m['year']} film)"] if m.get("year") else []) \
            + [f"{m['title']} (film)", m["title"]]
        hit = None
        for n in names:
            time.sleep(2)
            hit = thumb(n)
            if hit:
                break
        if not hit:
            missing.append(m["id"])
            continue
        time.sleep(4)
        data = get(hit[1])
        with open(dest, "wb") as f:
            f.write(data)
        shrink(dest)
        print(f"{m['id']}: {hit[0]} ({len(data) // 1024} KB)")
    print("missing:", missing or "none")


if __name__ == "__main__":
    main()
