"""Makes the lists of chargers in Germany and Belgium that the app reads"""
import csv
import gzip
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path

REGISTER_PAGE = 'https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/Ladesaeulenkarte/start.html'
REGISTER_FILE = re.compile(r'https://data\.bundesnetzagentur\.de/[^"]*Ladesaeulenregister[^"]*\.csv')
OPENSTREETMAP = 'https://overpass-api.de/api/interpreter'
BELGIUM = '[out:json][timeout:170];area["ISO3166-1"="BE"][admin_level=2]->.a;nwr["amenity"="charging_station"](area.a);out center tags;'

# the columns of the register, by their place
OPERATOR, STATUS, STREET, NUMBER, POSTCODE, TOWN, LATITUDE, LONGITUDE, FIRST_POINT = 1, 3, 8, 9, 11, 12, 15, 16, 23
POINT_COLUMNS, MOST_POINTS = 4, 6

# an operator with fewer chargers and no word of a company may be a private person, who isn't named
KNOWN_FROM = 3
COMPANY = re.compile(r'\b(gmbh|mbh|ag|kg|ohg|gbr|se|eg|e\.? ?v|ug|ltd|inc|b\.?v|n\.?v|co|werke?|stadt\w*|gemeinde\w*|landkreis|markt|hotel|autohaus|energie\w*|netz\w*)\b', re.I)

# different places on one spot are chargers without a known position, put in the middle of a town
MOST_STREETS_ON_SPOT = 2

# what a charger in OpenStreetMap gives if nobody noted it
USUAL_KW = {'chademo': 50.0, 'type2': 11.0}


def read(address, body=None):
    """
    Downloads something small

    Arguments
    ---------
        - address (str): where it is
        - body (bytes): what to send along. Default: None, for nothing

    Returns
    -------
        - bytes: the answer
    """
    for attempt in range(5):
        try:
            request = urllib.request.Request(address, data=body, headers={'User-Agent': 'bledwizer-maps'})
            with urllib.request.urlopen(request, timeout=200) as answer:
                return answer.read()
        except OSError as error:
            print(f'attempt {attempt + 1}: {error}', flush=True)
            time.sleep(30 * (attempt + 1))
    raise SystemExit(f'{address} could not be downloaded')


def number(text):
    """
    Reads a number with a decimal comma or point

    Arguments
    ---------
        - text (str): the text, such as '22,2 kW'

    Returns
    -------
        - float: the number, 0 if there is none
    """
    found = re.search(r'\d+(?:[.,]\d+)?', text or '')
    return float(found.group().replace(',', '.')) if found else 0.0


def points_of(row):
    """
    Reads the charge points of one row of the register

    Arguments
    ---------
        - row (list): the row

    Yields
    ------
        - tuple: the plug ('chademo' or 'type2'), its power in kW, and the id of the charge point
    """
    for index in range(MOST_POINTS):
        start = FIRST_POINT + index * POINT_COLUMNS
        kinds = [kind.strip().lower() for kind in row[start].split(';')]
        powers = [number(power) for power in row[start + 1].split(';')]
        for place, kind in enumerate(kinds):
            plug = 'chademo' if 'chademo' in kind else 'type2' if 'typ 2' in kind and 'combo' not in kind else None
            power = powers[min(place, len(powers) - 1)]
            if plug and power > 0:
                yield plug, power, re.sub(r'[*\s]', '', row[start + 2]).upper()
                break


def german_chargers(content):
    """
    Reads the register of the Bundesnetzagentur

    Arguments
    ---------
        - content (bytes): the file

    Returns
    -------
        - list: a [id, latitude, longitude, operator, address, plugs, ids of the CHAdeMO points] for every place
    """
    text = content.decode('utf-8-sig' if content.startswith(b'\xef\xbb\xbf') else 'cp1252')
    rows = [row for row in csv.reader(io.StringIO(text), delimiter=';') if len(row) > FIRST_POINT and row[0].isdigit() and row[STATUS] == 'In Betrieb']
    known = Counter(row[OPERATOR].strip() for row in rows)
    places, streets = {}, {}
    for row in rows:
        spot = (round(number(row[LATITUDE]), 5), round(number(row[LONGITUDE]), 5))
        points = list(points_of(row))
        if not all(spot) or not points:
            continue
        operator = ' '.join(row[OPERATOR].split())
        named = operator if known[row[OPERATOR].strip()] >= KNOWN_FROM or COMPANY.search(operator) else ''
        address = ', '.join(part for part in (f'{row[STREET]} {row[NUMBER]}'.strip(), f'{row[POSTCODE]} {row[TOWN]}'.strip()) if part)
        # several chargers of one operator at one address are one place
        place = places.setdefault((operator, address.lower()), [f'bnetza:{row[0]}', *spot, named, address, Counter(), []])
        streets.setdefault(spot, set()).add(re.sub(r'\s*\d.*', '', row[STREET]).lower())
        for plug, power, identity in points:
            place[5][plug, power] += 1
            if plug == 'chademo' and identity:
                place[6].append(identity)
    kept = [place for place in places.values() if len(streets.get((place[1], place[2]), ())) <= MOST_STREETS_ON_SPOT]
    return [[*place[:5], [[*plug, count] for plug, count in place[5].items()], place[6]] for place in kept]


def belgian_chargers(content):
    """
    Reads the chargers of OpenStreetMap

    Arguments
    ---------
        - content (bytes): the answer of the Overpass service

    Returns
    -------
        - list: as for Germany, without ids of the charge points
    """
    places = []
    for element in json.loads(content)['elements']:
        tags = element['tags']
        spot = element.get('center', element)
        if tags.get('access') in ('private', 'no'):
            continue
        plugs = []
        for plug, names in (('chademo', ('chademo',)), ('type2', ('type2', 'type2_cable'))):
            for name in names:
                count = tags.get(f'socket:{name}', 'no')
                if count == 'no' or count == '0':
                    continue
                power = number(tags.get(f'socket:{name}:output'))
                # some note it in watt
                power = power / 1000 if power > 1000 else power
                plugs.append([plug, power or USUAL_KW[plug], int(count) if count.isdigit() else 1])
        if plugs:
            address = ', '.join(part for part in (
                f'{tags.get("addr:street", "")} {tags.get("addr:housenumber", "")}'.strip(), f'{tags.get("addr:postcode", "")} {tags.get("addr:city", "")}'.strip(),
            ) if part)
            operator = tags.get('operator') or tags.get('network') or tags.get('brand') or tags.get('name') or ''
            identity = f'osm:{element["type"][0]}{element["id"]}'
            places.append([identity, round(spot['lat'], 5), round(spot['lon'], 5), operator, address, plugs, []])
    return places


def write(target, country, source, places, least):
    """
    Writes the list of a country

    Arguments
    ---------
        - target (Path): the folder
        - country (str): its code
        - source (str): who has to be named
        - places (list): the chargers
        - least (int): fewer places with CHAdeMO than this means that the source has changed
    """
    fast = sum(any(plug[0] == 'chademo' for plug in place[5]) for place in places)
    print(f'{country}: {len(places)} places, {fast} with CHAdeMO', flush=True)
    if fast < least:
        raise SystemExit(f'the chargers of {country} look incomplete')
    content = {'made': date.today().isoformat(), 'source': source, 'chargers': places}
    (target / f'chargers-{country}.json.gz').write_bytes(gzip.compress(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode(), 9, mtime=0))


def make_lists(target):
    """
    Makes the lists of both countries

    Arguments
    ---------
        - target (Path): the folder they go to
    """
    register = REGISTER_FILE.search(read(REGISTER_PAGE).decode('utf-8', 'replace'))
    if not register:
        raise SystemExit('the page of the Bundesnetzagentur has no register any more')
    write(target, 'de', 'Bundesnetzagentur, CC BY 4.0', german_chargers(read(register.group())), 1000)
    body = urllib.parse.urlencode({'data': BELGIUM}).encode()
    write(target, 'be', '© OpenStreetMap contributors, ODbL', belgian_chargers(read(OPENSTREETMAP, body)), 80)


if __name__ == '__main__':
    make_lists(Path(sys.argv[1]))
