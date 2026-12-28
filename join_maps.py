"""Joins the map files of neighbouring countries, cut from the same source, to one map that routes can cross borders in."""
import gzip
import hashlib
import mmap
import shutil
import struct
import zlib
from pathlib import Path

HEADER_BYTES = 127
ROOT_LIMIT_BYTES = 16384 - HEADER_BYTES
LEAF_ENTRIES = 4096
TAR_BLOCK = 512
COPY_BYTES = 8 << 20


def read_varint(data, position):
    """
    Reads one number of a map's directory

    Arguments
    ---------
        - data (bytes): the unpacked directory
        - position (int): where the number starts

    Returns
    -------
        - tuple: the number, and where the next one starts
    """
    value = shift = 0
    while True:
        byte = data[position]
        position += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, position
        shift += 7


def write_varint(target, value):
    """
    Adds one number to a map's directory

    Arguments
    ---------
        - target (bytearray): the directory so far
        - value (int): the number
    """
    while value > 127:
        target.append(value & 127 | 128)
        value >>= 7
    target.append(value)


def read_directory(packed):
    """
    Reads the entries of one directory of a PMTiles file

    Arguments
    ---------
        - packed (bytes): the packed directory

    Returns
    -------
        - list: a (tile id, run length, length, offset) for every entry
    """
    data = gzip.decompress(packed)
    count, position = read_varint(data, 0)
    columns = []
    for _ in range(4):
        column = []
        for _ in range(count):
            value, position = read_varint(data, position)
            column.append(value)
        columns.append(column)
    entries, tile_id, offset, length = [], 0, 0, 0
    for id_step, run, size, place in zip(*columns):
        tile_id += id_step
        # zero stands for right behind the previous entry
        offset = offset + length if place == 0 else place - 1
        length = size
        entries.append((tile_id, run, length, offset))
    return entries


def write_directory(entries):
    """
    Packs entries to one directory of a PMTiles file

    Arguments
    ---------
        - entries (list): a (tile id, run length, length, offset) for every entry

    Returns
    -------
        - bytes: the packed directory
    """
    target = bytearray()
    write_varint(target, len(entries))
    previous = 0
    for tile_id, _, _, _ in entries:
        write_varint(target, tile_id - previous)
        previous = tile_id
    for column in (1, 2):
        for entry in entries:
            write_varint(target, entry[column])
    expected = None
    for _, _, length, offset in entries:
        write_varint(target, 0 if offset == expected else offset + 1)
        expected = offset + length
    return gzip.compress(bytes(target), 9, mtime=0)


class TileArchive:
    """One PMTiles file that is read"""

    def __init__(self, path):
        """
        Opens the file and reads all its entries

        Arguments
        ---------
            - path (Path): the PMTiles file
        """
        with open(path, 'rb') as file:
            self.data = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
        self.header = self.data[:HEADER_BYTES]
        if self.header[:8] != b'PMTiles\x03' or self.header[97] != 2:
            raise ValueError(f'{path} is no PMTiles file with gzip directories')
        fields = struct.unpack('<8Q', self.header[8:72])
        self.metadata = self.data[fields[2]:fields[2] + fields[3]]
        self.leaves, self.tiles = fields[4], fields[6]
        self.entries = list(self.walk(fields[0], fields[1]))


    def tile(self, offset, length):
        """
        Reads one tile

        Arguments
        ---------
            - offset (int): where the tile starts among the tiles
            - length (int): its size in bytes

        Returns
        -------
            - bytes: the packed tile
        """
        return self.data[self.tiles + offset:self.tiles + offset + length]


    def walk(self, offset, length):
        """
        Reads a directory and those below it

        Arguments
        ---------
            - offset (int): where the directory starts
            - length (int): its size in bytes

        Yields
        ------
            - tuple: a (tile id, run length, length, offset) for every entry with tiles
        """
        for tile_id, run, size, place in read_directory(self.data[offset:offset + length]):
            if run:
                yield tile_id, run, size, place
            else:
                yield from self.walk(self.leaves + place, size)


def join_tiles(sources, target):
    """
    Joins PMTiles files that were cut from the same map

    Arguments
    ---------
        - sources (list): paths of the files
        - target (Path): where the joined file goes
    """
    archives = [TileArchive(source) for source in sources]
    if len({archive.header[97:102] for archive in archives}) != 1:
        raise ValueError('the maps have different formats or zoom levels')
    # a tile may be in several files, and must be the same in all of them
    places = {}
    for number, archive in enumerate(archives):
        for tile_id, run, length, offset in archive.entries:
            for tile in range(tile_id, tile_id + run):
                known = places.setdefault(tile, (number, offset, length))
                if known[0] != number and archives[known[0]].tile(known[1], known[2]) != archive.tile(offset, length):
                    raise ValueError(f'tile {tile} differs between the maps: they are of different versions')
    written, entries, total = {}, [], 0
    part = Path(f'{target}.tiles')
    with open(part, 'wb') as tiles:
        # identical tiles, such as open water, are stored once
        for tile in sorted(places):
            number, offset, length = places[tile]
            content = archives[number].tile(offset, length)
            digest = hashlib.blake2b(content, digest_size=16).digest()
            if digest not in written:
                written[digest] = total
                tiles.write(content)
                total += length
            place = written[digest]
            if entries and entries[-1][3] == place and entries[-1][0] + entries[-1][1] == tile:
                entries[-1] = (entries[-1][0], entries[-1][1] + 1, length, place)
            else:
                entries.append((tile, 1, length, place))
    root, leaves = write_directory(entries), b''
    if len(root) > ROOT_LIMIT_BYTES:
        size = LEAF_ENTRIES
        while True:
            pointers, packed = [], bytearray()
            for start in range(0, len(entries), size):
                leaf = write_directory(entries[start:start + size])
                pointers.append((entries[start][0], 0, len(leaf), len(packed)))
                packed += leaf
            root, leaves = write_directory(pointers), bytes(packed)
            if len(root) <= ROOT_LIMIT_BYTES:
                break
            size *= 2
    header = bytearray(archives[0].header)
    metadata = archives[0].metadata
    start = HEADER_BYTES + len(root)
    struct.pack_into('<11Q', header, 8, HEADER_BYTES, len(root), start, len(metadata), start + len(metadata), len(leaves),
                     start + len(metadata) + len(leaves), total, len(places), len(entries), len(written))
    corners = [struct.unpack('<4i', archive.header[102:118]) for archive in archives]
    box = [choose(corner[side] for corner in corners) for side, choose in enumerate((min, min, max, max))]
    struct.pack_into('<4i', header, 102, *box)
    with open(target, 'wb') as output, open(part, 'rb') as tiles:
        for piece in (bytes(header), root, metadata, leaves):
            output.write(piece)
        while piece := tiles.read(COPY_BYTES):
            output.write(piece)
    part.unlink()


def read_tile_header(content):
    """
    Reads what stands in front of a road tile in its archive

    Arguments
    ---------
        - content (bytes): the start of the tile's part of the archive

    Returns
    -------
        - tuple: the tile's name (empty at the archive's end), the size of its headers, and the size of the tile padded to whole blocks
    """
    position = 0
    while True:
        block = content[position:position + TAR_BLOCK]
        name = block[:100].rstrip(b'\0').decode()
        length = int(block[124:136].rstrip(b' \0') or b'0', 8)
        padded = length + -length % TAR_BLOCK
        position += TAR_BLOCK
        # an extra header with the exact time comes before the tile's own
        if block[156:157] != b'x':
            return name, position, padded
        position += padded


def packed_tiles(path):
    """
    Reads the road tiles of a packed archive without repacking them

    Arguments
    ---------
        - path (Path): a .routing.tar.gz whose tiles each start a gzip member

    Yields
    ------
        - tuple: a tile's name, its packed bytes, its unpacked size with header, and a digest of its content. The archive's end has an empty name
    """
    with open(path, 'rb') as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        position, name, packed, missing, size, digest = 0, None, [], 0, 0, None
        while position < len(data):
            # one gzip member at a time
            start, unpacker, unpacked = position, zlib.decompressobj(31), []
            while not unpacker.eof:
                piece = data[position:position + (1 << 20)]
                if not piece:
                    raise ValueError(f'{path} is cut short')
                unpacked.append(unpacker.decompress(piece))
                position += len(piece) - len(unpacker.unused_data)
            content = b''.join(unpacked)
            if missing == 0:
                if name is not None:
                    yield name, b''.join(packed), size, digest.hexdigest()
                name, headers, length = read_tile_header(content)
                missing = headers + length if name else len(content)
                packed, size, digest = [], missing, hashlib.blake2b(digest_size=16)
                # the headers may have another time, only the tile itself counts
                digest.update(content[headers:])
            else:
                digest.update(content)
            packed.append(data[start:position])
            missing -= len(content)
            if missing < 0:
                raise ValueError(f'{path}: a gzip member has more than one tile')
        yield name, b''.join(packed), size, digest.hexdigest()


def join_roads(sources, target):
    """
    Joins packed road data that was cut from the same road network

    Arguments
    ---------
        - sources (list): paths of the .routing.tar.gz files
        - target (Path): where the joined file goes

    Returns
    -------
        - dict: the sizes, the number of tiles, and how many were in several files
    """
    known, unpacked, shared = {}, 0, 0
    with open(target, 'wb') as output:
        for source in sources:
            for name, packed, size, digest in packed_tiles(source):
                if not name:
                    continue
                if name in known:
                    if known[name] != digest:
                        raise ValueError(f'road tile {name} differs: the files are of different versions')
                    shared += 1
                    continue
                known[name] = digest
                output.write(packed)
                unpacked += size
        end = 2 * TAR_BLOCK
        end += -(unpacked + end) % (20 * TAR_BLOCK)
        output.write(gzip.compress(bytes(end), 6, mtime=0))
        unpacked += end
        packed_bytes = output.tell()
    return {'packed': packed_bytes, 'unpacked': unpacked, 'tiles': len(known), 'shared': shared}


def join_countries(folder, regions, target, name, countries, built):
    """
    Joins the maps and roads of countries, or copies them if there is only one

    Arguments
    ---------
        - folder (Path): where the files of the countries are
        - regions (list): the entries of the countries in the list of maps
        - target (Path): where the joined files go
        - name (str): the id of the joined map
        - countries (str): the codes of the countries it holds, with commas
        - built (str): the build of the joined map

    Returns
    -------
        - dict: the entry of the joined map for the list of maps, without its search files
    """
    stems = [f'{region["id"]}.{region["built"]}' for region in regions]
    joined = target / f'{name}.{built}'
    if len(regions) == 1:
        for ending in ('.pmtiles', '.pois.pmtiles', '.routing.tar.gz'):
            shutil.copyfile(folder / (stems[0] + ending), f'{joined}{ending}')
        unpacked = regions[0]['routingBytes']
    else:
        for ending in ('.pmtiles', '.pois.pmtiles'):
            join_tiles([folder / (stem + ending) for stem in stems], Path(f'{joined}{ending}'))
        unpacked = join_roads([folder / f'{stem}.routing.tar.gz' for stem in stems], Path(f'{joined}.routing.tar.gz'))['unpacked']
    boxes = [region['bbox'] for region in regions]
    return {
        'id': name,
        'country': countries,
        'built': built,
        'bbox': [choose(box[side] for box in boxes) for side, choose in enumerate((min, min, max, max))],
        'boxes': boxes,
        'mapBytes': Path(f'{joined}.pmtiles').stat().st_size,
        'poisBytes': Path(f'{joined}.pois.pmtiles').stat().st_size,
        'routingBytes': unpacked,
        'routingGzBytes': Path(f'{joined}.routing.tar.gz').stat().st_size,
    }
