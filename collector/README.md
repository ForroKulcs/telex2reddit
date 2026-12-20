# Telex gyűjtő — GitHub Actions csomag

Óránként lekéri a Telex RSS feedjeit, és három CSV-táblát tart karban
URL-alapú deduplikálással. Ha egy cikk címe frissül a feedben, a táblában is
frissül, így posztoláskor a legfrissebb cím használható. A posztolási
állapotot (Reddit-link stb.) a gyűjtő nem írja felül. Az URL-ek relatív
formában tárolódnak: a `telex_url`-ről le van vágva a `https://telex.hu/`
prefix, a `reddit_url`-ről a subreddit-prefix.

Egyetlen feedet kérdez le óránként: a fő feedet, `https://telex.hu/rss`
(paraméter nélkül, 50 cikk). Ebben minden benne van: magyar és angol
cikkek, közlemények is. Az angol cikkeket az `english/` URL-előtagról
ismeri fel; azok r/telex-re és r/hungariannews-re is bekerülnek, a
magyarok csak r/telex-re.

## Táblák (`data/`)

- `telex.hu.csv` — cikkek: `published_at, telex_url, title, first_seen_at,
  title_updated_at`. Mindig `published_at` szerint növekvő sorrendben van
  rendezve (azonos időpontnál URL szerint, így az újak a tábla aljára
  kerülnek; érvénytelen dátumú sor a tábla elejére kerül), és a
  subreddit-táblák sorai is ezt az URL-sorrendet követik. Angolnak az
  számít, amelynek az URL-je `english/`-sel kezdődik; külön oszlop nincs
  rá, az ilyen cikk r/telex-re és r/hungariannews-re is bekerül.
- `r_telex.csv` és `r_hungariannews.csv` — posztolási sor/állapot
  subredditenként: `telex_url, inserted_at, reddit_url, posted_at,
  post_error_count, last_error`. Üres `reddit_url` = még nincs posztolva.

A csomag a csomagoláskori állapottal van seedelve, a már posztolt cikkek
Reddit-linkjeivel együtt. Új cikk automatikusan bekerül a megfelelő
subreddit-táblákba is.

Retention: a 365 napnál régebben megjelent (`published_at`) cikkek
törlődnek mindhárom táblából, attól függetlenül, hogy posztolva lettek-e
Redditre. Kivétel az érvénytelen (hiányzó/értelmezhetetlen) vagy 2020
előtti `published_at`: az ilyen cikk a fő táblában marad kézi
ellenőrzésre, a futás naplójában `invalid_published_at` figyelmeztetéssel
szerepel, és nem kerül be a posztolási sorokba, tehát nem posztolódhat
Redditre. A Telex 2020 őszén indult, ennél régebbi dátum csak hibás
lehet. Ha a dátumot kézzel kijavítod a CSV-ben, a következő futás
automatikusan visszaállítja a cikket a posztolási sorba (ha még nem
régebbi 365 napnál).
