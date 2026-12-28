"""Cuts a small map out of a very large one on the internet, reading only the parts it needs"""
import json
import math
import struct
import sys
import time
import urllib.request
from pathlib import Path

from join_maps import HEADER_BYTES, ROOT_LIMIT_BYTES, read_directory, write_directory

# tiles this close together are read at once
GAP_BYTES = 1 << 20
LARGEST_READ = 32 << 20
FIRST_READ = 16384


def tile_number(zoom, column, row):
    """
    Gives the number of a tile in a PMTiles file, along the Hilbert curve

    Arguments
    ---------
        - zoom (int): the zoom level
        - column (int): counted from the west
        - row (int): counted from the north

    Returns
    -------
        - int: its number
    """
    number = (4 ** zoom - 1) // 3
    side = 1 << zoom
    half = side >> 1
    while half:
        right, lower = int(column & half > 0), int(row & half > 0)
        number += half * half * ((3 * right) ^ lower)
        if lower == 0:
            if right == 1:
                column, row = side - 1 - column, side - 1 - row
            column, row = row, column
        half >>= 1
    return number


def tiles_of(boxes, lowest, highest):
    """
    Lists the tiles of some areas

    Arguments
    ---------
        - boxes (list): the areas as west, south, east, north
        - lowest (int): the first zoom level
        - highest (int): the last zoom level

    Returns
    -------
        - list: the numbers of the tiles, ascending
    """
    numbers = set()
    for zoom in range(lowest, highest + 1):
        side = 1 << zoom

        def row_at(latitude):
            """Gives the row of a latitude"""
            return min(side - 1, max(0, int((1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2 * side)))


        for west, south, east, north in boxes:
            columns = [min(side - 1, max(0, int((longitude + 180) / 360 * side))) for longitude in (west, east)]
            numbers.update(tile_number(zoom, column, row) for column in range(columns[0], columns[1] + 1) for row in range(row_at(north), row_at(south) + 1))
    return sorted(numbers)


class RemoteArchive:
    """A PMTiles file on the internet"""

    def __init__(self, address):
        """
        Reads the start of the file

        Arguments
        ---------
            - address (str): where it is
        """
        self.address = address
        start = self.read(0, FIRST_READ)
        self.header = start[:HEADER_BYTES]
        if self.header[:8] != b'PMTiles\x03' or self.header[97] != 2:
            raise SystemExit(f'{address} is no PMTiles file with gzip directories')
        self.fields = struct.unpack('<8Q', self.header[8:72])
        self.root = read_directory(start[self.fields[0]:self.fields[0] + self.fields[1]])
        self.metadata = self.read(self.fields[2], self.fields[3])


    def read(self, offset, length):
        """
        Reads a part of the file

        Arguments
        ---------
            - offset (int): where it starts
            - length (int): its size in bytes

        Returns
        -------
            - bytes: the part
        """
        for attempt in range(6):
            try:
                headers = {'User-Agent': 'bledwizer-maps', 'Range': f'bytes={offset}-{offset + length - 1}'}
                with urllib.request.urlopen(urllib.request.Request(self.address, headers=headers), timeout=90) as answer:
                    content = answer.read()
                if answer.status == 206 and len(content) == length:
                    return content
                raise OSError(f'{len(content)} bytes instead of {length}')
            except OSError as error:
                print(f'attempt {attempt + 1}: {error}', flush=True)
                time.sleep(10 * attempt)
        raise SystemExit(f'{self.address} could not be read')


    def entries(self, wanted, directory=None):
        """
        Finds tiles in the file's directories

        Arguments
        ---------
            - wanted (list): the numbers of the tiles, ascending
            - directory (list): the entries to look in. Default: None, for the first directory

        Yields
        ------
            - tuple: the number of a tile, its size and where it is among the tiles
        """
        directory = self.root if directory is None else directory
        at = 0
        for index, (first, run, length, offset) in enumerate(directory):
            end = first + run if run else directory[index + 1][0] if index + 1 < len(directory) else sys.maxsize
            while at < len(wanted) and wanted[at] < first:
                at += 1
            start = at
            while at < len(wanted) and wanted[at] < end:
                at += 1
            if run:
                yield from ((number, length, offset) for number in wanted[start:at])
            elif at > start:
                yield from self.entries(wanted[start:at], read_directory(self.read(self.fields[4] + offset, length)))


def cut(address, target, boxes, lowest, highest):
    """
    Makes a map of only some areas and zoom levels

    Arguments
    ---------
        - address (str): the large map
        - target (Path): where the small one goes
        - boxes (list): the areas as west, south, east, north
        - lowest (int): the first zoom level
        - highest (int): the last zoom level
    """
    archive = RemoteArchive(address)
    found = list(archive.entries(tiles_of(boxes, lowest, highest)))
    if not found:
        raise SystemExit(f'{address} has none of the tiles')
    # neighbours in the file are read together
    contents, reads = {}, []
    for offset, length in sorted({(offset, length) for _, length, offset in found}):
        if reads and offset - reads[-1][1] <= GAP_BYTES and offset + length - reads[-1][0] <= LARGEST_READ:
            reads[-1][1] = max(reads[-1][1], offset + length)
            reads[-1][2].append((offset, length))
        else:
            reads.append([offset, offset + length, [(offset, length)]])
    for start, end, parts in reads:
        content = archive.read(archive.fields[6] + start, end - start)
        for offset, length in parts:
            contents[offset] = content[offset - start:offset - start + length]
    places, entries, tiles = {}, [], bytearray()
    for number, length, offset in found:
        if offset not in places:
            places[offset] = len(tiles)
            tiles += contents[offset]
        place = places[offset]
        if entries and entries[-1][3] == place and entries[-1][0] + entries[-1][1] == number:
            entries[-1] = (entries[-1][0], entries[-1][1] + 1, length, place)
        else:
            entries.append((number, 1, length, place))
    root, leaves = write_directory(entries), b''
    if len(root) > ROOT_LIMIT_BYTES:
        pointers, packed = [], bytearray()
        for start in range(0, len(entries), 2048):
            leaf = write_directory(entries[start:start + 2048])
            pointers.append((entries[start][0], 0, len(leaf), len(packed)))
            packed += leaf
        root, leaves = write_directory(pointers), bytes(packed)
    header = bytearray(archive.header)
    start = HEADER_BYTES + len(root)
    behind = start + len(archive.metadata)
    struct.pack_into('<11Q', header, 8, HEADER_BYTES, len(root), start, len(archive.metadata), behind, len(leaves), behind + len(leaves), len(tiles),
                     len(found), len(entries), len(places))
    header[100], header[101] = lowest, highest
    box = [choose(area[side] for area in boxes) for side, choose in enumerate((min, min, max, max))]
    struct.pack_into('<4i', header, 102, *(round(degrees * 1e7) for degrees in box))
    target.write_bytes(bytes(header) + root + archive.metadata + leaves + tiles)
    print(f'{target.name}: {len(found)} tiles, {target.stat().st_size} bytes', flush=True)


if __name__ == '__main__':
    cut(sys.argv[1], Path(sys.argv[2]), json.loads(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))
