"""Makes the lists of car parks and paid parking zones that the app reads: parking.py <target folder> <nl, be or de>"""
import json
import math
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from chargers import METERS_PER_DEGREE, OPENSTREETMAP, read

# a whole country is too much for one question
REGIONS = {
    'nl': ('NL-DR', 'NL-FL', 'NL-FR', 'NL-GE', 'NL-GR', 'NL-LI', 'NL-NB', 'NL-NH', 'NL-OV', 'NL-UT', 'NL-ZE', 'NL-ZH'),
    'be': ('BE-BRU', 'BE-VLG', 'BE-WAL'),
    'de': (
        'DE-BW', 'DE-BY', 'DE-BE', 'DE-BB', 'DE-HB', 'DE-HH', 'DE-HE', 'DE-MV', 'DE-NI', 'DE-NW', 'DE-RP', 'DE-SL', 'DE-SN', 'DE-ST', 'DE-SH', 'DE-TH',
    ),
}
QUESTION = (
    '[out:json][timeout:170][maxsize:1073741824];area["ISO3166-2"="{}"]->.a;'
    'nwr["amenity"="parking"]["access"!~"^(private|customers|no|permit|residents|resident|employees|delivery|charging|agricultural|forestry|military|staff|members|students)$"]'
    '["parking"!~"^(street_side|lane|on_kerb|half_on_kerb|shoulder|carports|garage_boxes|sheds)$"]["hgv"!="designated"]["motorcar"!="no"](area.a);out center tags;'
)
REGION_WAIT = 5
LEAST_SPACES = 4
LEAST_PLACES = {'nl': 10_000, 'be': 5_000, 'de': 60_000}

# the tables of the RDW, by what they hold
RDW = 'https://opendata.rdw.nl/resource/{}.json?%24limit=500000'
TABLES = {
    'shapes': 'nsk3-v9n7', 'rules': 'qtex-qwd8', 'times': 'ixf8-gtwq', 'amounts': '534e-5vdg', 'names': 'adw6-9hsg', 'entrances': 'c653-u9z2',
    'spots': 'k3dr-ge3w', 'sizes': 'b3us-f26s', 'keys': 'mz4f-59fw',
}
LIVE_INDEX = 'https://npropendata.rdw.nl/parkingdata/v2/'
PAID, DISC = 'BETAALDP', 'BLAUWEZ'
USAGES = {'Garage parkeren': 'garage', 'P+R': 'ride', 'Terreinparkeren': 'open', 'Carpoolparkeren': 'carpool'}
KINDS = {'GARAGEP': 'garage', 'PARKRIDE': 'ride', 'TERREINP': 'open', 'CARPOOL': 'carpool'}
DAYS = ('MAANDAG', 'DINSDAG', 'WOENSDAG', 'DONDERDAG', 'VRIJDAG', 'ZATERDAG', 'ZONDAG')
LEAST_ZONES = 1_200

# a garage's price from longer ago says nothing any more
OLDEST_YEARS = 6
ALWAYS = 999_999
WEEK = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')

# the same car park may have its point this far away in the other source
SAME_PARK_M = 150
SAME_NAME_M = 300

# places and zones are kept in squares of this many degrees, so the app reads only those around it
SQUARE = 0.05
ROWS = 10_000
COMMON_WORDS = {'parkeergarage', 'garage', 'parkeerterrein', 'terrein', 'parking', 'parkeren', 'parkeerplaats', 'de', 'het', 'p', 'r', 'station', 'pr'}


def distance(one, other):
    """
    Measures the distance between two spots

    Arguments
    ---------
        - one (tuple): latitude and longitude
        - other (tuple): latitude and longitude

    Returns
    -------
        - float: the distance in meters
    """
    return math.hypot(one[0] - other[0], (one[1] - other[1]) * math.cos(math.radians(one[0]))) * METERS_PER_DEGREE


def square(latitude, longitude):
    """
    Gives the square of a spot

    Arguments
    ---------
        - latitude (float): the latitude
        - longitude (float): the longitude

    Returns
    -------
        - int: its number
    """
    return math.floor(latitude / SQUARE) * ROWS + math.floor(longitude / SQUARE)


def mapped_parks(content):
    """
    Reads the car parks of OpenStreetMap

    Arguments
    ---------
        - content (bytes): the answer of the Overpass service

    Yields
    ------
        - dict: a car park
    """
    answer = json.loads(content)
    if 'error' in answer.get('remark', ''):
        raise SystemExit(f'OpenStreetMap: {answer["remark"]}')
    for element in answer['elements']:
        tags, spot = element['tags'], element.get('center', element)
        spaces = tags.get('capacity', '')
        spaces = int(spaces) if spaces.isdigit() else None
        if spaces is not None and spaces < LEAST_SPACES:
            continue
        shape = tags.get('parking')
        ride = tags.get('park_ride', 'no') != 'no' or re.match(r'P ?\+ ?R\b', tags.get('name', ''))
        fee = tags.get('fee')
        yield {
            'id': f'osm:{element["type"][0]}{element["id"]}', 'at': (round(spot['lat'], 5), round(spot['lon'], 5)), 'name': tags.get('name', ''),
            'kind': 'ride' if ride else 'garage' if shape in ('multi-storey', 'underground') else 'open',
            'spaces': spaces, 'paid': None if fee is None else fee != 'no', 'longest': tags.get('maxstay', '') if fee == 'no' or fee is None else '',
            'live': None, 'fare': None,
        }


def is_valid(row, start, end, today):
    """
    Tells whether a row of the RDW counts today

    Arguments
    ---------
        - row (dict): the row
        - start (str): the name of its first day
        - end (str): the name of its last day
        - today (str): the day, as 20270131

    Returns
    -------
        - bool: whether it does
    """
    return (row.get(start) or '0').replace('-', '')[:8] <= today < (row.get(end) or '29991231').replace('-', '')[:8]


def minutes(clock):
    """
    Reads a time of the RDW

    Arguments
    ---------
        - clock (str): such as '930' for half past nine

    Returns
    -------
        - int: the minutes since midnight
    """
    return int(clock) // 100 * 60 + int(clock) % 100


def fares(tables, today):
    """
    Makes the prices per rule

    Arguments
    ---------
        - tables (dict): the tables of the RDW
        - today (str): the day, as 20270131

    Returns
    -------
        - dict: for every rule a list of [days, from, until, longest stay, parts, year], with the days as bits from Monday and the times in minutes.
          A part is [from, until, amount, step]: what every step of so many minutes costs in that part of the stay. The year is when the price began
    """
    parts, years = defaultdict(set), defaultdict(int)
    for row in tables['amounts']:
        if is_valid(row, 'startdatefarepart', 'enddatefarepart', today):
            fare, amount, step = (row['areamanagerid'], row['farecalculationcode']), float(row['amountfarepart']), int(row['stepsizefarepart'])
            parts[fare].add((int(row['startdurationfarepart']), int(row['enddurationfarepart']), round(amount, 5), max(step, 1)))
            years[fare] = max(years[fare], int(row['startdatefarepart'][:4]))
    windows = defaultdict(lambda: defaultdict(int))
    for row in tables['times']:
        day = row.get('daytimeframe')
        if day not in DAYS or not is_valid(row, 'startdatetimeframe', 'enddatetimeframe', today):
            continue
        fare = row['areamanagerid'], row.get('farecalculationcode')
        window = (
            minutes(row['starttimetimeframe']), minutes(row['endtimetimeframe']), int(float(row.get('maxdurationright') or 0)),
            tuple(sorted(parts.get(fare, ()))), years.get(fare, 0),
        )
        windows[row['areamanagerid'], row['regulationid']][window] |= 1 << DAYS.index(day)
    return {
        rule: sorted([days, *window[:3], [list(part) for part in window[3]], window[4]] for window, days in options.items()) for rule, options in windows.items()
    }


def own_fare(tariffs, now):
    """
    Reads the prices that a car park publishes itself

    Arguments
    ---------
        - tariffs (list): its prices, with those of the past
        - now (float): the time in seconds

    Returns
    -------
        - list: the prices of today, as for a rule
    """


    def is_current(start, end):
        """
        Tells whether a period has begun and hasn't ended

        Arguments
        ---------
            - start (float): its begin in seconds, None for unknown
            - end (float): its end in seconds, None or negative for none

        Returns
        -------
            - bool: whether it does
        """
        return (start or 0) <= now and (end is None or end < 0 or end > now)


    windows = defaultdict(int)
    for tariff in tariffs:
        if not is_current(tariff.get('startOfPeriod'), tariff.get('endOfPeriod')):
            continue
        rates = [
            rate for rate in tariff.get('intervalRates', [])
            if is_current(rate.get('validityStartOfPeriod'), rate.get('validityEndOfPeriod')) and rate.get('durationType') == 'Minutes' and rate.get('chargePeriod')
        ]
        since = max((rate.get('validityStartOfPeriod') or 0 for rate in rates), default=0)
        start, end = tariff.get('validityFromTime') or {}, tariff.get('validityUntilTime') or {}
        parts = tuple(sorted({
            (rate['durationFrom'], ALWAYS if rate['durationUntil'] < 0 else rate['durationUntil'], round(rate['charge'], 5), rate['chargePeriod']) for rate in rates
        }))
        until = end.get('h', 24) * 60 + end.get('m', 0) + (end.get('s', 0) > 0)
        if parts:
            days = sum(1 << WEEK.index(day) for day in set(tariff.get('validityDays', [])) if day in WEEK)
            windows[start.get('h', 0) * 60 + start.get('m', 0), until, 0, parts, date.fromtimestamp(since).year] |= days
    return sorted([days, *window[:3], [list(part) for part in window[3]], window[4]] for window, days in windows.items() if days)


def live_parks(index):
    """
    Reads the car parks that tell how many spaces are free

    Arguments
    ---------
        - index (list): the car parks that the RDW knows

    Returns
    -------
        - dict: by id their name, spot, kind, spaces and prices, as far as they are known
    """
    wanted = [place for place in index if place.get('dynamicDataUrl') and not place.get('limitedAccess')]


    def details(place):
        """
        Downloads what is known about a car park

        Arguments
        ---------
            - place (dict): its entry in the index

        Returns
        -------
            - dict: the details, empty if they aren't there
        """
        try:
            with urllib.request.urlopen(urllib.request.Request(place['staticDataUrl'], headers={'User-Agent': 'bledwizer-maps'}), timeout=30) as answer:
                return json.load(answer).get('parkingFacilityInformation') or {}
        except (OSError, ValueError) as error:
            print(f'{place["identifier"]}: {error}', flush=True)
            return {}


    found = {}
    with ThreadPoolExecutor(8) as pool:
        for place, known in zip(wanted, pool.map(details, wanted)):
            size = (known.get('specifications') or [{}])[0]
            doors = [door for point in known.get('accessPoints') or [] for door in point.get('accessPointLocation') or [] if point.get('isVehicleEntrance') is not False]
            doors = [(round(door['latitude'], 5), round(door['longitude'], 5)) for door in doors if door.get('latitude') and door.get('longitude')]
            found[place['identifier']] = {
                'name': known.get('name') or place.get('name') or '', 'at': doors[0] if doors else None, 'kind': USAGES.get(size.get('usage')),
                'spaces': size.get('capacity') or None, 'fare': own_fare(known.get('tariffs') or [], time.time()),
            }
    return found


def recent(fare):
    """
    Leaves out prices of a car park that are too old to trust

    Arguments
    ---------
        - fare (list): the prices

    Returns
    -------
        - list: those that are left
    """
    return [window for window in fare if window[5] >= date.today().year - OLDEST_YEARS]


def rings_of(text):
    """
    Reads the shape of a zone

    Arguments
    ---------
        - text (str): the shape as well-known text

    Returns
    -------
        - list: its rings, each a list of longitude, latitude, longitude and so on
    """
    rings = []
    for ring in re.findall(r'\(([^()]+)\)', text):
        points = [tuple(round(float(number), 5) for number in point.split()[:2]) for point in ring.split(',')]
        points = [point for index, point in enumerate(points) if index == 0 or point != points[index - 1]]
        if len(points) > 3:
            rings.append([number for point in points for number in point])
    return rings


def official_park(identity, at, name, kind, spaces, fare, is_live):
    """
    Makes a car park of the RDW

    Arguments
    ---------
        - identity (str): its id there
        - at (tuple): latitude and longitude of the way in
        - name (str): its name
        - kind (str): what it is
        - spaces (int): how many cars fit in, None if unknown
        - fare (list): its prices
        - is_live (bool): whether it tells how many spaces are free

    Returns
    -------
        - dict: the car park
    """
    amounts = [part[2] for window in fare for part in window[4]]
    return {
        'id': f'rdw:{identity}', 'at': at, 'name': '' if '\ufffd' in name else re.sub(r'\s+', ' ', name).strip(), 'kind': kind, 'spaces': spaces,
        'paid': any(amounts) if amounts else None, 'longest': '', 'live': identity if is_live else None, 'fare': fare if any(amounts) else None,
    }


def dutch_zones_and_parks(today):
    """
    Reads the paid zones and the car parks of the RDW

    Arguments
    ---------
        - today (str): the day, as 20270131

    Returns
    -------
        - tuple: a list of zones and a list of car parks
    """
    with ThreadPoolExecutor(4) as pool:
        tables = dict(zip(TABLES, pool.map(lambda table: json.loads(read(RDW.format(table))), TABLES.values())))
        index = json.loads(read(LIVE_INDEX))['ParkingFacilities']
    live = live_parks(index)
    prices = fares(tables, today)
    names = {(row['areamanagerid'], row['areaid']): row.get('areadesc', '').strip() for row in tables['names']}
    keys = {(row['areamanagerid'], row['areaid']): row['uuid'] for row in tables['keys']}
    sizes = {(row['areamanagerid'], row['areaid']): int(row['capacity']) for row in tables['sizes'] if row.get('capacity', '').isdigit()}
    shapes = {
        (row['areamanagerid'], row['areaid']): row['areageometryastext'] for row in tables['shapes']
        if row.get('areageometryastext') and is_valid(row, 'startdatearea', 'enddatearea', today)
    }

    # the way in for cars is where the route has to go
    ways_in = {
        row['locationreference']: (round(float(row['latitude']), 5), round(float(row['longitude']), 5)) for row in tables['spots']
        if row.get('locationreferencetype') == 'I-O' and row.get('latitude') and row.get('longitude')
    }
    doors = {}
    for row in sorted(tables['entrances'], key=lambda row: row.get('vehicleentrance') == '1'):
        if row['entranceexitid'] in ways_in:
            doors[row['areamanagerid'], row['areaid']] = ways_in[row['entranceexitid']]

    zones, parks, used = {}, {}, set()
    for row in tables['rules']:
        area, use = (row['areamanagerid'], row['areaid']), row['usageid']
        if not is_valid(row, 'startdatearearegulation', 'enddatearearegulation', today):
            continue
        fare = prices.get((row['areamanagerid'], row['regulationid']), [])
        shape = shapes.get(area, '')
        if use in (PAID, DISC) and 'POLYGON' in shape:
            zone = zones.setdefault((area, use), {'code': area[1], 'city': area[0], 'name': names.get(area, ''), 'disc': use == DISC, 'rings': rings_of(shape), 'fare': []})
            zone['fare'] = sorted(zone['fare'] + [window for window in fare if window not in zone['fare']])
        elif use in KINDS:
            at = doors.get(area)
            if at is None and shape:
                numbers = [float(number) for number in re.findall(r'-?\d+\.\d+', shape)]
                at = (round(sum(numbers[1::2]) / len(numbers[1::2]), 5), round(sum(numbers[::2]) / len(numbers[::2]), 5)) if len(numbers) > 1 else None
            if at is None or not 50 < at[0] < 54:
                continue
            identity = keys.get(area, '-'.join(area))
            own = live.get(identity)
            used.add(identity)
            # an area may have several rules, such as one for the evening
            before = parks[area]['fare'] or [] if area in parks else []
            fare = (own and recent(own['fare'])) or sorted(before + [window for window in recent(fare) if window not in before])
            parks[area] = official_park(
                identity, at, names.get(area, ''), KINDS[use], sizes.get(area) or (own and own['spaces']), fare, own is not None,
            )
    for identity, own in live.items():
        if identity in used or not own['at'] or not own['kind'] or not 50 < own['at'][0] < 54:
            continue
        # some are in the register twice
        if not any(park['name'] == own['name'].strip() and distance(park['at'], own['at']) < SAME_PARK_M for park in parks.values()):
            parks[identity] = official_park(identity, own['at'], own['name'], own['kind'], own['spaces'], recent(own['fare']), True)
    return [zone for zone in zones.values() if zone['rings'] and (zone['fare'] or zone['disc'])], list(parks.values())


def words(name):
    """
    Gives the words that tell a car park from others

    Arguments
    ---------
        - name (str): its name

    Returns
    -------
        - set: the words
    """
    return {word for word in re.split(r'[^a-z0-9]+', name.lower()) if word} - COMMON_WORDS


def together(mapped, official):
    """
    Puts what the RDW knows on the car parks of OpenStreetMap, and adds those that are missing there

    Arguments
    ---------
        - mapped (list): the car parks of OpenStreetMap
        - official (list): those of the RDW

    Returns
    -------
        - list: all of them
    """
    near = defaultdict(list)
    for park in mapped:
        near[square(*park['at'])].append(park)
    pairs = []
    for number, park in enumerate(official):
        latitude, longitude = park['at']
        around = {square(latitude + x * SAME_NAME_M / METERS_PER_DEGREE, longitude + y * 2 * SAME_NAME_M / METERS_PER_DEGREE) for x in (-1, 0, 1) for y in (-1, 0, 1)}
        for other in (other for key in around for other in near[key]):
            away = distance(park['at'], other['at'])
            is_named = bool(words(park['name']) & words(other['name']))
            is_alike = (park['kind'] == 'garage') == (other['kind'] == 'garage')
            if away < (SAME_NAME_M if is_named else SAME_PARK_M) and (is_alike or is_named):
                pairs.append((away - 200 * is_named, number, other))
    taken, added = set(), set()
    for _, number, other in sorted(pairs, key=lambda pair: pair[:2]):
        if number in added or other['id'] in taken:
            continue
        taken.add(other['id'])
        added.add(number)
        park = official[number]
        other.update(live=park['live'], fare=park['fare'], name=other['name'] or park['name'], spaces=park['spaces'] or other['spaces'])
        # what the city asks counts more than what someone once mapped
        other['paid'] = other['paid'] if park['paid'] is None else park['paid']
        if park['kind'] == 'garage':
            other['at'] = park['at']
        if park['kind'] == 'ride':
            other['kind'] = 'ride'
    return mapped + [park for number, park in enumerate(official) if number not in added]


def pack(content):
    """
    Packs something for the database

    Arguments
    ---------
        - content (list): what to pack

    Returns
    -------
        - bytes: the packed text
    """
    return zlib.compress(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode(), 9)


def write(target, country, source, parks, zones):
    """
    Writes the list of a country

    Arguments
    ---------
        - target (Path): the folder
        - country (str): its code
        - source (str): who has to be named
        - parks (list): the car parks
        - zones (list): the paid zones
    """
    print(f'{country}: {len(parks)} car parks, {sum(bool(park["fare"]) for park in parks)} with prices, {sum(bool(park["live"]) for park in parks)} live, {len(zones)} zones', flush=True)
    print(Counter((park['kind'], park['paid']) for park in parks), flush=True)
    if len(parks) < LEAST_PLACES[country] or (country == 'nl' and len(zones) < LEAST_ZONES):
        raise SystemExit(f'the car parks of {country} look incomplete')
    path = target / f'parking-{country}.sqlite'
    path.unlink(missing_ok=True)
    known, rows, inside = {}, defaultdict(list), defaultdict(list)


    def number_of(fare):
        """
        Gives the number of a price, which many places share

        Arguments
        ---------
            - fare (list): the price

        Returns
        -------
            - int: its number, None without a price
        """
        return known.setdefault(json.dumps(fare, separators=(',', ':')), len(known)) if fare else None


    for park in parks:
        rows[square(*park['at'])].append([
            park['id'], *park['at'], park['name'], park['kind'], park['spaces'], park['paid'], park['longest'], park['live'], number_of(park['fare']),
        ])
    database = sqlite3.connect(path)
    database.executescript(
        'CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT); CREATE TABLE cell(k INTEGER PRIMARY KEY, parks BLOB, zones TEXT);'
        'CREATE TABLE zone(i INTEGER PRIMARY KEY, z BLOB); CREATE TABLE fare(i INTEGER PRIMARY KEY, j TEXT);',
    )
    for number, zone in enumerate(zones):
        longitudes = [value for ring in zone['rings'] for value in ring[::2]]
        latitudes = [value for ring in zone['rings'] for value in ring[1::2]]
        for row in range(math.floor(min(latitudes) / SQUARE), math.floor(max(latitudes) / SQUARE) + 1):
            for column in range(math.floor(min(longitudes) / SQUARE), math.floor(max(longitudes) / SQUARE) + 1):
                inside[row * ROWS + column].append(number)
        database.execute('INSERT INTO zone VALUES (?, ?)', (number, pack([zone['code'], zone['name'], zone['disc'], number_of(zone['fare']), zone['rings'], zone['city']])))
    database.executemany('INSERT INTO cell VALUES (?, ?, ?)', ((key, pack(rows[key]), json.dumps(inside[key])) for key in sorted(set(rows) | set(inside))))
    database.executemany('INSERT INTO fare VALUES (?, ?)', ((number, fare) for fare, number in known.items()))
    database.executemany('INSERT INTO meta VALUES (?, ?)', (('made', date.today().isoformat()), ('source', source)))
    database.commit()
    database.execute('VACUUM')
    database.close()
    print(f'{path.name}: {path.stat().st_size:,} bytes', flush=True)


def make(target, country):
    """
    Makes the list of a country

    Arguments
    ---------
        - target (Path): the folder it goes to
        - country (str): its code
    """
    parks = {}
    for region in REGIONS[country]:
        found = list(mapped_parks(read(OPENSTREETMAP, urllib.parse.urlencode({'data': QUESTION.format(region)}).encode())))
        print(f'{region}: {len(found)}', flush=True)
        if not found:
            raise SystemExit(f'nothing in {region}')
        parks.update((park['id'], park) for park in found)
        time.sleep(REGION_WAIT)
    zones, source = [], '© OpenStreetMap contributors, ODbL'
    parks = list(parks.values())
    if country == 'nl':
        zones, official = dutch_zones_and_parks(date.today().strftime('%Y%m%d'))
        parks = together(parks, official)
        source += '; RDW, CC0'
    write(target, country, source, parks, zones)


if __name__ == '__main__':
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    make(folder, sys.argv[2])
