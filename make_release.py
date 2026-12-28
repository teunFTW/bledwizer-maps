"""Makes the files of a release: a joined map for every choice of countries, with its search files and its table for live traffic"""
import gzip
import hashlib
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from chargers import make_lists
from cut_tiles import cut
from join_maps import join_countries

SOURCE = 'https://openwebmap.org/tiles/offline'
TRAFFIC_SITES = 'https://opendata.ndw.nu'

# its https certificate is for another name
FLEMISH_LOOPS = 'http://miv.opendata.belfla.be/miv/configuratie/xml'
HERE = Path(__file__).parent
PORT = 8012
ENDINGS = {'.pmtiles': 'mapBytes', '.pois.pmtiles': 'poisBytes', '.routing.tar.gz': 'routingGzBytes', '.search.sqlite': 'searchBytes'}

# relief for the map, coarse enough to stay small
RELIEF = 'https://download.mapterhorn.com/planet.pmtiles'
RELIEF_ZOOM = 9

# raise this when the same source has to give another release
RECIPE = 3

# GitHub takes files up to 2 GiB. The app counts on exactly this size for all parts but the last
PART_BYTES = 2_000_000_000


def fetch(address, target, size=None):
    """
    Downloads a file, unless it is there already

    Arguments
    ---------
        - address (str): where the file is
        - target (Path): where it goes
        - size (int): how large it must be. Default: None, for not known
    """
    if target.exists() and (size is None or target.stat().st_size == size):
        return
    partial = target.with_name(target.name + '.part')
    for attempt in range(5):
        try:
            request = urllib.request.Request(address, headers={'User-Agent': 'bledwizer-maps'})
            with urllib.request.urlopen(request, timeout=60) as answer, open(partial, 'wb') as output:
                shutil.copyfileobj(answer, output, 2 ** 20)
            if size is not None and partial.stat().st_size != size:
                raise OSError(f'{target.name} has {partial.stat().st_size} bytes instead of {size}')
            partial.replace(target)
            return
        except OSError as error:
            print(f'attempt {attempt + 1}: {error}', flush=True)
            time.sleep(20 * attempt)
    raise SystemExit(f'{address} could not be downloaded')


def make_traffic_table(roads, table, built, work):
    """
    Makes the table that ties Dutch and Flemish traffic data to the roads of one map

    Arguments
    ---------
        - roads (Path): the packed road data
        - table (Path): where the table goes
        - built (str): the build of the map
        - work (Path): a folder for temporary files
    """
    unpacked = work / 'roads.tar'
    with gzip.open(roads) as packed, open(unpacked, 'wb') as output:
        shutil.copyfileobj(packed, output, 2 ** 20)
    cache = work / f'{table.name}.matches.sqlite'
    planner = subprocess.Popen([sys.executable, HERE / 'roads' / 'planner.py', unpacked, str(PORT)])
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{PORT}/', timeout=2).close()
                break
            except OSError:
                if planner.poll() is not None:
                    raise SystemExit('the route planner does not start, is pyvalhalla installed?')
                time.sleep(1)
        sites = [work / f'{name}.xml.gz' for name in ('reistijden', 'snelheden_en_intensiteiten')]
        for site_file in sites:
            fetch(f'{TRAFFIC_SITES}/{site_file.name.removesuffix(".xml.gz")}_configuratie_meetlocaties.xml.gz', site_file)
        loops = work / 'loops.xml'
        fetch(FLEMISH_LOOPS, loops)
        command = ['node', '--no-warnings', HERE / 'roads' / 'export.ts', unpacked, f'http://127.0.0.1:{PORT}', cache, *sites, loops, built, table]
        subprocess.run(command, check=True)
    finally:
        planner.kill()
        planner.wait()
    unpacked.unlink()


def split(file):
    """
    Cuts a file that is too large for GitHub into parts with a number behind their name

    Arguments
    ---------
        - file (Path): the file, which makes way for its parts
    """
    size = file.stat().st_size
    if size <= PART_BYTES:
        return
    with open(file, 'rb') as whole:
        for number in range(-(-size // PART_BYTES)):
            left = PART_BYTES
            with open(file.with_name(f'{file.name}.{number}'), 'wb') as part:
                while left and (piece := whole.read(min(left, 2 ** 23))):
                    part.write(piece)
                    left -= len(piece)
    file.unlink()


def main():
    """Makes a release: make_release.py <work folder> <target folder> <list of the last release, may be missing>"""
    work, target, last = (Path(argument) for argument in sys.argv[1:4])
    work.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    choices = json.loads((HERE / 'choices.json').read_text(encoding='utf-8'))
    catalogue = work / 'source.json'
    catalogue.unlink(missing_ok=True)
    fetch(f'{SOURCE}/regions.json', catalogue)
    offered = {region['id']: region for region in json.loads(catalogue.read_text(encoding='utf-8'))['regions']}
    names = [[name for parts in choice['countries'].values() for name in parts] for choice in choices]
    countries = {name: offered[name] for choice_names in names for name in choice_names}
    sources = sorted(f'{country}.{region["built"]}' for country, region in countries.items())

    # the same maps with the same choices are no news
    recipe = hashlib.sha256(json.dumps([RECIPE, sources, choices]).encode()).hexdigest()
    if last.exists() and json.loads(last.read_text(encoding='utf-8')).get('recipe') == recipe:
        print('nothing new')
        return
    built = max(region['built'] for region in countries.values())[:16] + recipe[:8]

    make_lists(target)
    regions = []
    for number, choice in enumerate(choices):
        parts = [countries[name] for name in names[number]]
        for part in parts:
            for ending, size in ENDINGS.items():
                name = f'{part["id"]}.{part["built"]}{ending}'
                fetch(f'{SOURCE}/{name}', work / name, part[size])
        region = join_countries(work, parts, target, choice['id'], ','.join(choice['countries']), built)
        stem = f'{choice["id"]}.{built}'

        # room for the road data that is unpacked next
        later = {name for choice_names in names[number + 1:] for name in choice_names}
        for part in parts:
            if part['id'] not in later:
                for ending in ('.pmtiles', '.pois.pmtiles', '.routing.tar.gz'):
                    (work / f'{part["id"]}.{part["built"]}{ending}').unlink()
        make_traffic_table(target / f'{stem}.routing.tar.gz', target / f'{stem}.roads.bin', built, work)

        # every country keeps its own search file, the first one as the main file
        relief = target / f'{stem}.relief.pmtiles'
        cut(RELIEF, relief, region['boxes'], 0, RELIEF_ZOOM)
        extras = [('roads.bin', target / f'{stem}.roads.bin'), ('relief.pmtiles', relief)]
        for index, part in enumerate(parts):
            ending = 'search.sqlite' if index == 0 else f'{part["id"]}.search.sqlite'
            search = work / f'{part["id"]}.{part["built"]}.search.sqlite'
            shutil.copyfile(search, target / f'{stem}.{ending}')
            if part['id'] not in later:
                search.unlink()
            if index > 0:
                extras.append((ending, target / f'{stem}.{ending}'))
        regions.append({
            **region,
            'name': choice['name'],
            'searchBytes': parts[0]['searchBytes'],
            'searchFormat': min(part['searchFormat'] for part in parts),
            'extraFiles': [{'name': name, 'bytes': file.stat().st_size} for name, file in extras],
            'replaces': [other['id'] for other in choices if other is not choice],
        })
        for file in list(target.glob(f'{stem}.*')):
            split(file)
        print(f'made {stem}, {shutil.disk_usage(target).free / 1e9:.0f} GB left', flush=True)
    release = {'built': built, 'recipe': recipe, 'sources': sources, 'regions': regions}
    (target / 'regions.json').write_text(json.dumps(release, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'made {built}')


if __name__ == '__main__':
    main()
