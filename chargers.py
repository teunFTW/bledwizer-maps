"""Makes the lists of chargers that the app reads: chargers.py <target folder> <de or be>"""
import csv
import gzip
import io
import json
import math
import os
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

# the operators' own list of Belgium, in pages. It allows a request every 10 seconds and 30 an hour
ECO_MOVEMENT = 'https://nap-be.eco-movement.com/datex2/v1/locations?limit=1000&offset={}'
PAGE_SITES, PAGE_WAIT, MOST_PAGES = 1000, 10.5, 28
PLUGS = {'chademo': 'chademo', 'iec62196T2': 'type2'}
PRICE_FIELDS = {'priceGroupIndex', 'priceType', 'value', 'taxIncluded', 'taxRate'}

# a place of OpenStreetMap this close to one of the operators is the same place
SAME_PLACE_M = 100
METERS_PER_DEGREE = 111_195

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


def read(address, body=None, token=None):
    """
    Downloads something small

    Arguments
    ---------
        - address (str): where it is
        - body (bytes): what to send along. Default: None, for nothing
        - token (str): the key of the service. Default: None, for no key

    Returns
    -------
        - bytes: the answer
    """
    for attempt in range(5):
        try:
            headers = {'User-Agent': 'bledwizer-maps', **({'Authorization': f'Bearer {token}'} if token else {})}
            request = urllib.request.Request(address, data=body, headers=headers)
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


def price_of(point):
    """
    Reads what a charge point costs without a subscription

    Arguments
    ---------
        - point (dict): the charge point

    Returns
    -------
        - tuple: the lowest and highest price per kWh, per minute and per session in euros with VAT, None where there is none. None without a clear price
    """
    found = set()
    rates = [rate for product in point.get('energyProduct', []) for rate in product.get('aegiElectricEnergy', {}).get('energyRate', [])]
    for rate in rates:
        if rate.get('ratePolicy', {}).get('value') != 'adHoc':
            continue
        if rate.get('applicableCurrency') != ['EUR']:
            return None
        prices = rate.get('energyPrice', [])
        # a group that only counts at times, such as a fee after an hour
        limited = {price.get('priceGroupIndex', 0) for price in prices if set(price) - PRICE_FIELDS}
        amounts = {'pricePerKWh': [], 'pricePerMinute': [], 'flatRate': []}
        for price in prices:
            kind = price.get('priceType', {}).get('value')
            if kind not in amounts or price.get('priceGroupIndex', 0) in limited:
                continue
            tax = price.get('taxRate') if price.get('taxIncluded') is False else 0
            if tax is None or (price.get('taxIncluded') is False and not tax):
                return None
            amounts[kind].append(round(price['value'] * (1 + tax / 100), 4 if kind == 'pricePerMinute' else 2))
        energy = amounts['pricePerKWh']
        if energy:
            highest = max(energy) if max(energy) > min(energy) else None
            found.add((min(energy), highest, *(next((amount for amount in amounts[kind] if amount), None) for kind in ('pricePerMinute', 'flatRate'))))
    return found.pop() if len(found) == 1 else None


def operators_chargers(pages):
    """
    Reads the list of the operators in Belgium

    Arguments
    ---------
        - pages (iterable): the content of its pages

    Returns
    -------
        - list: as for Germany, with the price behind a plug where it is known
    """
    places = {}
    for page in pages:
        tables = json.loads(page)['aegiEnergyInfrastructureTablePublication']['energyInfrastructureTable']
        for site in (site for table in tables for site in table['energyInfrastructureSite']):
            entrance = site['entrance'][0]['locAreaLocation']
            spot = entrance['coordinatesForDisplay']
            where = entrance.get('locLocationExtensionG', {}).get('FacilityLocation', {}).get('address', {})
            if where.get('countryCode', 'BE') != 'BE' or not spot['latitude']:
                continue
            plugs, identities = Counter(), []
            for point in (refill['aegiElectricChargingPoint'] for station in site['energyInfrastructureStation'] for refill in station.get('refillPoint', [])):
                price = price_of(point)
                counted = set()
                for connector in point.get('connector', []):
                    plug = PLUGS.get(connector['connectorType']['value'])
                    power = round((connector.get('maxPowerAtSocket') or max(point.get('availableChargingPower', [0]), default=0)) / 1000, 1)
                    # two of the same plugs on one charge point charge one car
                    if not plug or not power or (plug, power) in counted:
                        continue
                    counted.add((plug, power))
                    plugs[plug, power, price] += 1
                    if plug == 'chademo':
                        # the service that tells whether it is free knows it by this name
                        identities += [other['identifier'] for other in connector.get('externalIdentifier', [])][:1]
            if not plugs:
                continue
            street = next((line['text']['values'][0]['value'] for line in where.get('addressLine', [])), '')
            city = next((name['value'] for name in where.get('city', {}).get('values', [])), '')
            postcode = re.sub(r'^0(\d{4})$', r'\1', where.get('postcode', ''))
            address = ', '.join(part for part in (' '.join(street.split()), ' '.join(f'{postcode} {city}'.split())) if part)
            company = site.get('operator') or site.get('energyDistributor') or {}
            name = next((name['value'].strip() for name in company.get('afacAnOrganisation', {}).get('name', {}).get('values', [])), '')
            identity = f'ecomovement:{site["idG"]}'
            places[identity] = [
                identity, round(spot['latitude'], 5), round(spot['longitude'], 5), name, address,
                [[plug, power, count, *([list(price)] if price else [])] for (plug, power, price), count in plugs.items()], identities,
            ]
    return list(places.values())


def pages_of_operators(token):
    """
    Downloads the list of the operators in Belgium

    Arguments
    ---------
        - token (str): the key Eco-Movement gave

    Yields
    ------
        - bytes: a page
    """
    for number in range(MOST_PAGES):
        page = read(ECO_MOVEMENT.format(number * PAGE_SITES), token=token)
        yield page
        if sum(len(table['energyInfrastructureSite']) for table in json.loads(page)['aegiEnergyInfrastructureTablePublication']['energyInfrastructureTable']) < PAGE_SITES:
            return
        time.sleep(PAGE_WAIT)
    raise SystemExit('the list of Belgium has more pages than may be asked in an hour')


def together(operators, others):
    """
    Adds the places that only OpenStreetMap knows

    Arguments
    ---------
        - operators (list): the chargers in the operators' list
        - others (list): those of OpenStreetMap

    Returns
    -------
        - list: all of them, every place once
    """
    size = 0.01
    squares = {}
    for place in operators:
        squares.setdefault((int(place[1] / size), int(place[2] / size)), []).append(place)


    def is_known(place):
        """
        Tells whether the operators have a charger at a place

        Arguments
        ---------
            - place (list): the charger of OpenStreetMap

        Returns
        -------
            - bool: whether they do
        """
        row, column = int(place[1] / size), int(place[2] / size)
        narrow = math.cos(math.radians(place[1]))
        return any(
            math.hypot(near[1] - place[1], (near[2] - place[2]) * narrow) * METERS_PER_DEGREE < SAME_PLACE_M
            for x in range(row - 1, row + 2) for y in range(column - 1, column + 2) for near in squares.get((x, y), [])
        )


    return operators + [place for place in others if not is_known(place)]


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


def make_german(target):
    """
    Makes the list of Germany

    Arguments
    ---------
        - target (Path): the folder it goes to
    """
    register = REGISTER_FILE.search(read(REGISTER_PAGE).decode('utf-8', 'replace'))
    if not register:
        raise SystemExit('the page of the Bundesnetzagentur has no register any more')
    write(target, 'de', 'Bundesnetzagentur, CC BY 4.0', german_chargers(read(register.group())), 1000)


def make_belgian(target):
    """
    Makes the list of Belgium. Without a key for the operators' list it comes from OpenStreetMap alone

    Arguments
    ---------
        - target (Path): the folder it goes to
    """
    others = belgian_chargers(read(OPENSTREETMAP, urllib.parse.urlencode({'data': BELGIUM}).encode()))
    token = os.environ.get('ECOMOVEMENT_TOKEN', '').strip()
    if not token:
        print('no ECOMOVEMENT_TOKEN, so only OpenStreetMap', flush=True)
        return write(target, 'be', '© OpenStreetMap contributors, ODbL', others, 80)
    chargers = together(operators_chargers(pages_of_operators(token)), others)
    write(target, 'be', 'Eco-Movement, CC BY 4.0, changed; © OpenStreetMap contributors, ODbL', chargers, 250)


if __name__ == '__main__':
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    {'de': make_german, 'be': make_belgian}[sys.argv[2]](folder)
