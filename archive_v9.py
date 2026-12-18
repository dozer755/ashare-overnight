"""Retrieve just the public, pinned reports for the local quality screen."""
from archive_v6 import PINS, STORE, checksum, download
from collect import CACHE

DIRECTORY = CACHE / 'v9'
FILES = {
    'fundamentals.parquet': ('recent', 28_701_900,
                             '261a3b748c8389afa280300fb77cae6b336c96cace57a7fb5e32b0516c18ca64'),
    'dividends.parquet': ('recent', 233_809,
                          '0e0e4bdcab3eb6a6109dc5fa5bef8bc77fb4c4e93983e988f3eb729c8daed73a'),
    'early.parquet': ('early', 9_603_730,
                     'fb9ed6ec048047278fcf5d4beadd722ded3c945612e354fd5adc7ee17b611e29'),
}


def inputs():
    return [DIRECTORY / x for x in FILES] + [
        STORE / f'5min_clean_year_{year}_part-0.parquet' for year in range(2022, 2027)
    ] + [CACHE / 'calendar.csv.gz']


def verify():
    hashes = {f.name: checksum(f) for f in inputs()}
    for name, (_, _, expected) in FILES.items():
        if hashes[name] != expected:
            raise ValueError(f'Unexpected snapshot for {name}')
    return hashes


def acquire():
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    for name, (source, length, expected) in FILES.items():
        path = 'base/' + name if source == 'recent' else 'fundamentals.parquet'
        base = 'https://huggingface.co/datasets/' + PINS[source]
        download(base + path, DIRECTORY / name, length, expected)


if __name__ == '__main__':
    acquire()
