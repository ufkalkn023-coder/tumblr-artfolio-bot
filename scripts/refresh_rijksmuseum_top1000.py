"""Rijksmuseum "Top 1000" anlık görüntüsünü OAI-PMH'den yeniler.

Arama API'si set filtresini desteklemez; müzenin kendi seçkisi (set 260214)
yalnızca OAI-PMH ile listelenebilir (~21 sayfa, ~15 sn). Bot her koşuda bunu
çekmek yerine repodaki anlık görüntüyü kullanır. Set yavaş değiştiği için ara
sıra elle çalıştırmak yeterlidir:

    python -m scripts.refresh_rijksmuseum_top1000

Anlık görüntü yalnızca aday ön filtresidir: yayın hakkı her koşuda nesnenin
kendi görsel lisansından (fail-closed) yeniden doğrulanır.
"""

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests

OAI_URL = "https://data.rijksmuseum.nl/oai"
TOP_1000_SET = "260214"
SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "data" / "rijksmuseum_top1000.json"
MAX_PAGES = 100  # 1040 kayıt / 50 = 21 sayfa; sonsuz token döngüsüne karşı üst sınır
MIN_EXPECTED_RECORDS = 500  # kısmi/bozuk hasat mevcut dosyanın üzerine yazılmasın

_HEADER = re.compile(r"<header[^>]*>(.*?)</header>", re.S)
_IDENTIFIER = re.compile(r"<identifier>https://id\.rijksmuseum\.nl/(\d+)</identifier>")
_SET_SPEC = re.compile(r"<setSpec>([^<]+)</setSpec>")
_TOKEN = re.compile(r"<resumptionToken[^>]*>([^<]+)</resumptionToken>")


def harvest(session=None):
    session = session or requests.Session()
    params = {"verb": "ListIdentifiers", "set": TOP_1000_SET, "metadataPrefix": "edm"}
    records = {}
    for _ in range(MAX_PAGES):
        resp = session.get(OAI_URL, params=params, timeout=60)
        resp.raise_for_status()
        xml = resp.text
        for header in _HEADER.findall(xml):
            if 'status="deleted"' in header:
                continue
            match = _IDENTIFIER.search(header)
            if match:
                records[match.group(1)] = sorted(set(_SET_SPEC.findall(header)))
        token = _TOKEN.search(xml)
        if not token:
            break
        params = {"verb": "ListIdentifiers", "resumptionToken": token.group(1)}
    else:
        raise RuntimeError(f"OAI-PMH sayfalama {MAX_PAGES} sayfada bitmedi")
    return [{"id": oid, "sets": sets} for oid, sets in sorted(records.items())]


def write_snapshot(records, path=SNAPSHOT_PATH):
    if len(records) < MIN_EXPECTED_RECORDS:
        raise RuntimeError(f"yalnızca {len(records)} kayıt alındı; anlık görüntü güncellenmedi")
    payload = {
        "source": OAI_URL,
        "set": TOP_1000_SET,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "records": records,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    # Kayıt başına tek satır: okunabilir diff, küçük dosya.
    header = json.dumps({k: v for k, v in payload.items() if k != "records"}, ensure_ascii=False)[:-1]
    lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records]
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(header + ', "records": [\n' + ",\n".join(lines) + "\n]}\n")
    os.chmod(tmp, 0o644)  # mkstemp 0600 açar; repoda okunabilir olmalı
    os.replace(tmp, path)


def main():
    records = harvest()
    write_snapshot(records)
    print(f"{len(records)} kayıt yazıldı: {SNAPSHOT_PATH}")


if __name__ == "__main__":
    sys.exit(main())
