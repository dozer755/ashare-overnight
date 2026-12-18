"""Download pinned research archives. No raw data is part of the repository."""
import argparse
from hashlib import sha256
import json
import time

import requests

from collect import CACHE
from collect_v6 import GROUPS, SINCE, symbols

STORE = CACHE/'v6'/'research'
PINS = {
    'recent': 'CryUshio/ashare-market-base/resolve/aca15d635487af438d73de9f90e82666900d7399/',
    'early': 'ANTICH/traderharness-ashare-5y/resolve/3bf5151ab3e94851bb09dd8ade815563c44b15a6/',
}
WANTED = {
    'recent': ['stock_basic.parquet', 'adj_factor.parquet', 'daily.parquet', 'valuation.parquet']
              + [f'5min_clean/year={y}/part-0.parquet' for y in range(2022, 2027)],
    'early': [f'5min_clean/year=2021/part-{n}.parquet' for n in (0, 6)],
}
DAILY = 'https://huggingface.co/datasets/joshuaxql/qlib_data/resolve/ee0fa6b2299cb5e927d2df491888c84f6c9c027a/'
MINUTE = ('https://huggingface.co/datasets/yuanbosz/a-share-minute-bars/resolve/'
          '157c9d6aee97e18499ff8f49c29d2a00a071212d/tables/minute_bars/')
MISSING_AMOUNTS = frozenset(('600795 600801 600885 600886 601000 601009 601016 601106 601225 '
                            '601238 601360 601512 601600 601717 601718 601816 601975 601988 '
                            '601992 603225 603392').split())


def checksum(path):
    with path.open('rb') as f:
        h = sha256()
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
        return h.hexdigest()


def download(url, dest, length, expected):
    if dest.exists():
        if (length is not None and dest.stat().st_size != length) or checksum(dest) != expected:
            raise ValueError('checksum mismatch for '+dest.name)
        return
    partial = dest.with_suffix('.part')
    print('Downloading', dest.name, length, flush=True)
    failures = 0
    while not partial.exists() or (length is not None and partial.stat().st_size < length) or (
            length is None and checksum(partial) != expected):
        offset = partial.stat().st_size if partial.exists() else 0
        try:
            headers = {'Range': f'bytes={offset}-'} if offset else {}
            with requests.get(url, headers=headers, timeout=(20, 80), stream=True) as response:
                if response.status_code in (401, 403, 429):
                    raise PermissionError(f'provider refused {dest.name} ({response.status_code})')
                response.raise_for_status()
                if offset or response.status_code == 206:
                    interval = response.headers.get('Content-Range', '')
                    if response.status_code != 206 or not interval.startswith(f'bytes {offset}-'):
                        raise ValueError('unexpected file range')
                with partial.open('ab') as f:
                    for chunk in response.iter_content(1 << 18):
                        if f.tell()+len(chunk) > (length or 10_000_000):
                            raise ValueError('unexpected size')
                        f.write(chunk)
            if partial.stat().st_size <= offset:
                raise ValueError('empty response')
            if length is None:
                break
        except requests.RequestException as exc:
            failures += 1
            print('Interrupted', dest.name, type(exc).__name__, flush=True)
            if failures >= 4:
                raise RuntimeError('could not finish '+dest.name) from None
            time.sleep(3*failures)
    if (length is not None and partial.stat().st_size != length) or checksum(partial) != expected:
        raise ValueError('archive check failed for '+dest.name)
    partial.replace(dest)
    print('Verified', dest.name, flush=True)


def filename(path):
    return path.replace('/', '_').replace('=', '_')


def supplements(market):
    """Retrieve only the missing start of 2021 and histories for delisted stocks."""
    import duckdb
    manifest = STORE/'minute-manifest.json'
    download(MINUTE+'_manifest.json', manifest, 9155734,
             'a090975d8259c90a9b67ea963c7d8580fc900c5de70fdda52ac613b1eb19d18f')
    hashes = json.loads(manifest.read_text(encoding='utf8'))['files']
    info = duckdb.read_parquet(str(STORE/'stock_basic.parquet'))
    ends = {exchange+'.'+code: d for code, exchange, d in
            info.project('stock_code,exchange,out_date').fetchall() if d}
    (STORE/'minutes').mkdir(exist_ok=True)
    paths = []
    for group in GROUPS:
        for c in symbols(group):
            years = {2021} if group == 'hs300' and market == 'start' else set()
            if market == 'amount' and c[3:] in MISSING_AMOUNTS:
                years.update((2025, 2026))
            if market == 'delisted' and c in ends and ends[c] < '2026-07-01':
                years.update(range(max(2022, int(SINCE[group][:4])), int(ends[c][:4])+1))
            for y in sorted(years):
                source = 'public' if y == 2026 else 'archive'
                path = f'year={y}/{source}-{c.upper()}.parquet'
                if path in hashes:
                    paths.append(path)
    for path in paths:
        download(MINUTE+path, STORE/'minutes'/filename(path), None, hashes[path])


def acquire(source, subset):
    if source == 'daily':
        download(DAILY+'cn_data.zip', STORE/'cn_data.zip', 883089271,
                 '50d6fbb35634eb858f0e665e4811cbcbdcaccfba1d1e0084e8b7227deae17757')
        return
    if source in ('delisted', 'start', 'amount'):
        supplements(source)
        return
    root = 'https://huggingface.co/datasets/'+PINS[source]
    prefix = 'base/' if source == 'recent' else ''
    manifest = requests.get(root+'manifest.json', timeout=30)
    manifest.raise_for_status()
    inventory = {x['path']: x for x in manifest.json()['files']}
    for path in WANTED[source]:
        if subset and not any(path.startswith(s) for s in subset):
            continue
        item = inventory[path]
        download(root+prefix+path, STORE/filename(path), item['bytes'], item['sha256'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', choices=[*PINS, 'daily', 'delisted', 'start', 'amount'])
    parser.add_argument('prefix', nargs='*')
    args = parser.parse_args()
    STORE.mkdir(parents=True, exist_ok=True)
    acquire(args.source, args.prefix)
