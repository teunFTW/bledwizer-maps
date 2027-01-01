# Bledwizer maps

Offline maps for a personal navigation app, renewed on the fifth of every month by `.github/workflows/maps.yml`.

Routes can only cross a border within one road network, so every choice of countries in `choices.json` is one joined map.

| File of a choice | What it is |
|---|---|
| `.pmtiles`, `.pois.pmtiles` | the map and its extra places |
| `.routing.tar.gz` | the road network for Valhalla |
| `.search.sqlite` | the search index, one per country |
| `.roads.bin` | which Dutch and Flemish traffic measurements belong to which road |
| `.relief.pmtiles` | heights, for hills on the map |

GitHub takes files up to 2 GiB. A larger file is cut into parts of 2,000,000,000 bytes, with `.0`, `.1` and so on behind its name.

`chargers-de.json.gz` and `chargers-be.json.gz` list the chargers with a CHAdeMO or Type 2 plug. They are in the release `chargers` and
`.github/workflows/chargers.yml` renews them every week, apart from the maps. The operators' list of Belgium needs the repository secret
`ECOMOVEMENT_TOKEN`; without it that list comes from OpenStreetMap alone.

`parking-nl.sqlite`, `parking-be.sqlite` and `parking-de.sqlite` have the car parks that are open to everyone, and for the Netherlands the paid
parking zones with their prices. They are in the release `parking`, renewed every week by `.github/workflows/parking.yml`.

`regions.json` in the newest release lists them. `make_release.py` makes all of it, `join_maps.py` joins the countries,
`cut_tiles.py` cuts the relief and `chargers.py` makes the charger lists and `parking.py` the parking lists.

`roads/sites.txt.gz` has the fixed order of the Dutch measuring sites. Don't change it: other programs count by it.

## Credits and licences

- Map data: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, available under the
  [Open Database License](https://opendatacommons.org/licenses/odbl/1-0/). The files here are made from it and are under the same licence.
- The maps per country are made by [OpenWebMap](https://github.com/JannikHerter/openwebmap), which also names the other sources in them.
- Relief: [Mapterhorn](https://mapterhorn.com/attribution), which names its sources.
- German chargers: Ladesäulenregister, Bundesnetzagentur, CC BY 4.0. Belgian chargers: Eco-Movement,
  CC BY 4.0, changed, and © OpenStreetMap contributors.
- Car parks: © OpenStreetMap contributors. Dutch paid zones, prices and garages also: RDW open parking data, CC0.
- Dutch measuring sites: [NDW](https://opendata.ndw.nu) open data.
- Flemish measuring sites: Agentschap Wegen en Verkeer, Meten in Vlaanderen (Modellicentie Gratis Hergebruik v1.0).
- The code, with parts of OpenWebMap in `roads/source`, is under the AGPL 3.0, see `LICENSE`. The parts of OpenWebMap were changed to run on their own.
