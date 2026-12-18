"""National Gallery of Art (NGA) açık erişim anlık görüntüsünü yeniler.

NGA'nın canlı bir eser API'si yoktur; koleksiyon verisi GitHub'daki açık veri
deposunda CSV olarak yayımlanır (objects.csv ~80 MB, published_images.csv
~90 MB). Bot her koşuda bunları indirmek yerine repodaki süzülmüş anlık
görüntüyü kullanır. Ayda bir elle çalıştırmak yeterlidir:

    python -m scripts.refresh_nga_open_access

Hak kararı sağlayıcının kendi görsel bayrağına dayanır: yalnızca birincil
görseli ``openaccess == 1`` (NGA: CC0) olan eserler alınır. Adaptör bu bayrağı
her seçimde yeniden kontrol eder (fail-closed).
"""

import csv
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

DATA_BASE = "https://raw.githubusercontent.com/NationalGalleryOfArt/opendata/main/data/"
SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "data" / "nga_open_access.json"
# classification -> izin verilen subclassification değerleri (casefold).
# NGA "Sculpture" sınıfının yarıdan fazlası madalya, plaket, sikke ve kullanım
# eşyasıdır; bunlar küçük, iki yüzlü (obverse/reverse) kayıtlar olarak akışa
# zayıf içerik getirir. Yalnızca bağımsız heykel alt sınıfları alınır.
SUBCLASSIFICATIONS = {
    "painting": {""},
    "sculpture": {"", "statue", "statuette", "bust", "head", "small bronze", "relief", "antiquities"},
}
MIN_EXPECTED_RECORDS = 3000  # kısmi/bozuk indirme mevcut dosyanın üzerine yazılmasın
MAX_ALT_TEXT_CHARS = 300

csv.field_size_limit(sys.maxsize)


def download(name: str, target_dir: Path, session) -> Path:
    path = target_dir / name
    with session.get(DATA_BASE + name, stream=True, timeout=(10, 120)) as resp:
        resp.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)
    return path


def _rows(path: Path):
    with open(path, newline="", encoding="utf-8") as fh:
        yield from csv.DictReader(fh)


def build_records(objects_csv: Path, images_csv: Path, locations_csv: Path) -> list:
    public_locations = {
        row["locationid"] for row in _rows(locations_csv) if row.get("publicaccess") == "1"
    }

    primary = {}
    open_image_counts = Counter()
    for row in _rows(images_csv):
        if row.get("openaccess") != "1":
            continue
        object_id = row.get("depictstmsobjectid") or ""
        if not object_id:
            continue
        open_image_counts[object_id] += 1
        if row.get("viewtype") == "primary" and object_id not in primary:
            primary[object_id] = row

    records = []
    for row in _rows(objects_csv):
        object_id = row.get("objectid") or ""
        classification = (row.get("classification") or "").strip().casefold()
        subclassification = (row.get("subclassification") or "").strip().casefold()
        image = primary.get(object_id)
        if (
            not image
            or subclassification not in SUBCLASSIFICATIONS.get(classification, ())
            or row.get("accessioned") != "1"
            or row.get("isvirtual") == "1"
        ):
            continue
        try:
            width, height = int(image.get("width") or 0), int(image.get("height") or 0)
        except ValueError:
            continue
        records.append({
            "id": object_id,
            "title": (row.get("title") or "").strip(),
            "date": (row.get("displaydate") or "").strip(),
            "artist": (row.get("attribution") or "").strip(),
            "medium": (row.get("medium") or "").strip(),
            "dimensions": " ".join((row.get("dimensions") or "").splitlines()[:1]).strip(),
            "classification": classification,
            "subclassification": subclassification,
            "on_view": (row.get("locationid") or "") in public_locations,
            "additional_images": open_image_counts[object_id] > 1,
            "iiif": image["iiifurl"],
            "width": width,
            "height": height,
            "openaccess": True,
            "alt": (image.get("assistivetext") or "").strip()[:MAX_ALT_TEXT_CHARS],
        })
    records.sort(key=lambda r: int(r["id"]))
    return records


def snapshot_unchanged(records: list, path: Path = SNAPSHOT_PATH) -> bool:
    """Kayıtlar mevcut dosyadakiyle aynı mı (generated_at hariç)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("records") == records
    except (OSError, ValueError, AttributeError):
        return False


def write_snapshot(records: list, path: Path = SNAPSHOT_PATH) -> None:
    payload_head = {
        "source": DATA_BASE,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(records),
    }
    lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records]
    body = json.dumps(payload_head, ensure_ascii=False)[:-1] + ', "records": [\n' + ",\n".join(lines) + "\n]}\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".nga_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main() -> int:
    session = requests.Session()
    with tempfile.TemporaryDirectory(prefix="nga_opendata_") as tmp:
        tmp_dir = Path(tmp)
        paths = {name: download(name, tmp_dir, session)
                 for name in ("objects.csv", "published_images.csv", "locations.csv")}
        records = build_records(paths["objects.csv"], paths["published_images.csv"], paths["locations.csv"])
    by_class = Counter(r["classification"] for r in records)
    print(f"nga_snapshot records={len(records)} by_class={dict(by_class)}")
    if len(records) < MIN_EXPECTED_RECORDS:
        print(f"nga_snapshot_refused reason=too_few_records min={MIN_EXPECTED_RECORDS}", file=sys.stderr)
        return 1
    if snapshot_unchanged(records):
        # Aylık workflow her koşuda yalnızca tarih değişen commit üretmesin.
        print("nga_snapshot_unchanged")
        return 0
    write_snapshot(records)
    print(f"nga_snapshot_written path={SNAPSHOT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
