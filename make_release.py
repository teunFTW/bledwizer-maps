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

from join_maps import join_countries

SOURCE = 'https://openwebmap.org/tiles/offline'
TRAFFIC_SITES = 'https://opendata.ndw.nu'

# its https certificate is for another name
FLEMISH_LOOPS = 'http://miv.opendata.belfla.be/miv/configuratie/xml'
HERE = Path(__file__).parent
PORT = 8012
ENDINGS = {'.pmtiles': 'mapBytes', '.pois.pmtiles': 'poisBytes', '.routing.tar.gz': 'routingGzBytes', '.search.sqlite': 'searchBytes'}

# raise this when the same source has to give another release
RECIPE = 2

# GitHub takes files up to 2 GiB
LARGEST_FILE = 2 ** 31 - 1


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
    countries = {country: offered[country] for choice in choices for country in choice['countries']}
    sources = sorted(f'{country}.{region["built"]}' for country, region in countries.items())

    # the same maps with the same choices are no news
    recipe = hashlib.sha256(json.dumps([RECIPE, sources, choices]).encode()).hexdigest()
    if last.exists() and json.loads(last.read_text(encoding='utf-8')).get('recipe') == recipe:
        print('nothing new')
        return
    built = max(region['built'] for region in countries.values())[:16] + recipe[:8]

    for country, region in countries.items():
        for ending, size in ENDINGS.items():
            name = f'{country}.{region["built"]}{ending}'
            fetch(f'{SOURCE}/{name}', work / name, region[size])

    regions = []
    for choice in choices:
        parts = [countries[country] for country in choice['countries']]
        region = join_countries(work, parts, target, choice['id'], built)
        stem = f'{choice["id"]}.{built}'
        make_traffic_table(target / f'{stem}.routing.tar.gz', target / f'{stem}.roads.bin', built, work)

        # every country keeps its own search file, the first one as the main file
        extras = [('roads.bin', target / f'{stem}.roads.bin')]
        for index, part in enumerate(parts):
            ending = 'search.sqlite' if index == 0 else f'{part["id"]}.search.sqlite'
            shutil.copyfile(work / f'{part["id"]}.{part["built"]}.search.sqlite', target / f'{stem}.{ending}')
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
    too_large = [file.name for file in target.iterdir() if file.stat().st_size > LARGEST_FILE]
    if too_large:
        raise SystemExit(f'too large for GitHub: {too_large}')
    release = {'built': built, 'recipe': recipe, 'sources': sources, 'regions': regions}
    (target / 'regions.json').write_text(json.dumps(release, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'made {built}')


if __name__ == '__main__':
    main()
