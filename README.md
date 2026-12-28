# Bledwizer maps

Offline maps for a personal navigation app, renewed on the fifth of every month by `.github/workflows/maps.yml`.

Routes can only cross a border within one road network, so every choice of countries in `choices.json` is one joined map.

| File of a choice | What it is |
|---|---|
| `.pmtiles`, `.pois.pmtiles` | the map and its extra places |
| `.routing.tar.gz` | the road network for Valhalla |
| `.search.sqlite` | the search index, one per country |
| `.roads.bin` | which Dutch and Flemish traffic measurements belong to which road |

`regions.json` in the newest release lists them. `make_release.py` makes all of it, `join_maps.py` joins the countries.

`roads/sites.txt.gz` has the fixed order of the Dutch measuring sites. Don't change it: other programs count by it.

## Credits and licences

- Map data: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, available under the
  [Open Database License](https://opendatacommons.org/licenses/odbl/1-0/). The files here are made from it and are under the same licence.
- The maps per country are made by [OpenWebMap](https://github.com/JannikHerter/openwebmap), which also names the other sources in them.
- Dutch measuring sites: [NDW](https://opendata.ndw.nu) open data.
- Flemish measuring sites: Agentschap Wegen en Verkeer, Meten in Vlaanderen (Modellicentie Gratis Hergebruik v1.0).
- The code, with parts of OpenWebMap in `roads/source`, is under the AGPL 3.0, see `LICENSE`. The parts of OpenWebMap were changed to run on their own.
