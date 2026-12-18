"""National Gallery of Art, Washington (NGA) kaynak adaptörü.

NGA'nın canlı bir eser arama API'si yoktur; koleksiyon verisi açık veri
deposunda CSV olarak yayımlanır. Adaptör, repodaki süzülmüş anlık görüntüyü
(data/nga_open_access.json, scripts/refresh_nga_open_access.py) okur; metadata
için ağ çağrısı yapmaz. Görsel NGA IIIF sunucusundan indirilir.

Hak kapısı: sağlayıcının eser görseli için verdiği ``openaccess`` bayrağı
(NGA açık erişim = CC0). Bayrak yoksa veya True değilse eser yayınlanmaz.
"""

import json
import random
import re
from pathlib import Path
from typing import List, Optional, Set

import config

from artfolio.domain.artwork import Artwork
from artfolio.scoring.scorer import ArtworkScorer
from artfolio.scoring.source_fairness import fair_score

from .base import _sanitize_reason, MuseumSource, is_persisted_duplicate, logger

NGA_SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "nga_open_access.json"
NGA_IIIF_PREFIX = "https://api.nga.gov/iiif/"
NGA_LICENSE_NAME = "CC0 1.0"
NGA_LICENSE_URL = "https://creativecommons.org/publicdomain/zero/1.0/"
# IIIF "!w,h": en-boy oranı korunur, uzun kenar en çok 3000 px. Tam boy
# görsellerin bir kısmı image_processor'ın piksel sınırını aşar.
NGA_IMAGE_SIZE = "!3000,3000"

TARGET_CLASSIFICATIONS = {"Painting": "painting", "Sculpture": "sculpture"}

# İki yüzlü eserlerde başlığın sonundaki katalog notu: "[reverse]",
# "[obverse, Indian facing left]". Pano notları ("[left panel]") korunur.
_SIDE_NOTE = re.compile(r"\s*\[(?:obverse|reverse)\b[^\]]*\]\s*$", re.IGNORECASE)


def load_nga_snapshot(path: Path = NGA_SNAPSHOT) -> List[dict]:
    """Anlık görüntü kayıtları; eksik/bozuk dosyada boş liste."""
    try:
        with open(path, encoding="utf-8") as fh:
            records = json.load(fh).get("records")
    except FileNotFoundError:
        logger.warning("source=nga snapshot_missing")
        return []
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("source=nga snapshot_invalid type=%s", type(e).__name__)
        return []
    if not isinstance(records, list):
        logger.warning("source=nga snapshot_invalid type=records")
        return []
    return [r for r in records if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("id")]


def nga_image_url(record: dict) -> str:
    """Yalnızca NGA'nın kendi IIIF sunucusuna işaret eden temel URL kabul edilir."""
    base = str(record.get("iiif") or "")
    if not base.startswith(NGA_IIIF_PREFIX) or any(ch.isspace() for ch in base):
        return ""
    return f"{base.rstrip('/')}/full/{NGA_IMAGE_SIZE}/0/default.jpg"


def nga_object_url(object_id: str) -> str:
    return f"https://www.nga.gov/collection/art-object-page.{object_id}.html"


def nga_is_public_domain(record: dict) -> bool:
    return record.get("openaccess") is True


class NGASource(MuseumSource):
    source_id = "nga"
    museum_name = "National Gallery of Art, Washington"

    SAMPLE_SIZE = 40

    def __init__(self, *args, snapshot_path: Path = NGA_SNAPSHOT, **kwargs):
        super().__init__(*args, **kwargs)
        self._snapshot_path = snapshot_path
        self._records: Optional[List[dict]] = None

    def _all_records(self) -> List[dict]:
        if self._records is None:
            self._records = load_nga_snapshot(self._snapshot_path)
        return self._records

    def fetch_artwork(self, posted_ids: Set[str], target_medium: str = None) -> Optional[Artwork]:
        stats = self._start_fetch_stats()
        logger.info(f"National Gallery of Art (NGA) anlık görüntüsü taranıyor (Hedef: {target_medium or 'Karışık'})...")

        try:
            records = self._all_records()
            if not records:
                # Eksik/bozuk yerel dosya bir uzak kaynak arızası değildir.
                self._record_health_disabled()
                self._log_fetch_stats(stats)
                return None

            wanted = TARGET_CLASSIFICATIONS.get(target_medium)
            pool = [r for r in records if not wanted or r.get("classification") == wanted]
            sample = random.sample(pool, min(self.SAMPLE_SIZE, len(pool)))
            if not sample:
                self._log_fetch_stats(stats)
                return None

            stats["candidates"] = len(sample)
            stats["duplicates"] = sum(1 for r in sample if is_persisted_duplicate(posted_ids, r["id"]))
            self.scoring_telemetry.record_duplicate("nga", stats["duplicates"])
            self._safe_pool_operation(self.record_pool, sample, posted_ids)
            logger.info("source=nga candidate_response_count=%d", stats["candidates"])

            for record in sample:
                artwork_id = record["id"]
                if artwork_id in posted_ids:
                    continue
                self.scoring_telemetry.record_evaluated("nga")

                image_url = nga_image_url(record)
                if not image_url:
                    stats["rejected_image"] += 1
                    continue

                fields = self._display_fields(record)
                on_view = record.get("on_view") is True
                additional_images = record.get("additional_images") is True

                score, log_summary = ArtworkScorer.calculate_score(
                    title=fields["title"], artist=fields["artist"], date_str=fields["date"],
                    raw_medium=fields["raw_medium"], classification=fields["classification"],
                    object_name=fields["object_name"], image_url=image_url,
                    is_highlight=False, has_additional_images=additional_images, on_view=on_view,
                )
                score = fair_score(score, "nga")

                logger.debug(f"NGA ID {artwork_id} Değerlendirmesi: {log_summary}")
                self.scoring_telemetry.record_scored(
                    "nga", fields["raw_medium"], fields["classification"], fields["object_name"],
                    fields["artist"], score, False, on_view, additional_images,
                )

                if score < config.MINIMUM_QUALITY_SCORE:
                    stats["rejected_quality"] += 1
                    continue

                is_public_domain = nga_is_public_domain(record)
                if not is_public_domain:
                    stats["rejected_rights"] += 1
                    logger.warning(
                        "rights_rejection source=nga object_id=%s reason=rights_not_publishable",
                        artwork_id,
                    )
                    continue

                stats["eligible"] = 1
                self._log_fetch_stats(stats)
                self._record_health_success()
                medium_type = ArtworkScorer.classify_medium(
                    fields["raw_medium"], fields["classification"], fields["object_name"]
                )
                logger.info(
                    f"✓ NGA Eseri Onaylandı ({score}/100): '{fields['title']}' by {fields['artist']} [{medium_type}]"
                )
                alt_text = (record.get("alt") or "").strip() or (
                    f"{fields['title']} by {fields['artist']}. {fields['raw_medium']}."
                )
                return Artwork(
                    museum="nga",
                    id=artwork_id,
                    title=fields["title"],
                    artist=fields["artist"],
                    artist_bio=fields["artist"],
                    date=fields["date"],
                    image_url=image_url,
                    original_source_url=nga_object_url(artwork_id),
                    museum_name=self.museum_name,
                    location_info=self.museum_name,
                    dimensions=(record.get("dimensions") or "").strip(),
                    medium_type=medium_type,
                    raw_medium=fields["raw_medium"],
                    score=score,
                    alt_text=alt_text,
                    license_name=NGA_LICENSE_NAME,
                    license_url=NGA_LICENSE_URL,
                    is_public_domain=is_public_domain,
                )

        except Exception as e:
            logger.error("source=nga api_failure type=%s detail=%s", type(e).__name__, _sanitize_reason(e))
            self._record_health_failure("internal_error")

        self._log_fetch_stats(stats)
        return None

    @staticmethod
    def _display_fields(record: dict) -> dict:
        medium = (record.get("medium") or "").strip()
        # NGA malzeme alanı "bronze//Light brown patina" biçiminde not taşıyabilir.
        raw_medium = medium.split("//", 1)[0].strip()
        return {
            "title": _SIDE_NOTE.sub("", record.get("title") or "").strip() or "Untitled",
            "artist": (record.get("artist") or "").strip() or "Unknown Artist",
            "date": (record.get("date") or "").strip() or "Unknown Date",
            "raw_medium": raw_medium,
            "classification": (record.get("classification") or "").strip(),
            "object_name": (record.get("subclassification") or "").strip(),
        }

    def record_pool(self, records, posted_ids: Set[str]):
        """Shadow-telemetry for the sampled NGA candidates."""
        source = "nga"
        self._set_pool_coverage(source, "partial", len(records))
        self.pool_telemetry.record_duplicate(
            source, sum(1 for r in records if is_persisted_duplicate(posted_ids, r.get("id")))
        )
        for record in records:
            if record.get("id") in posted_ids:
                continue
            fields = self._display_fields(record)
            self._record_pool_candidate(
                source, fields["title"], fields["artist"], fields["date"], fields["raw_medium"],
                fields["classification"], fields["object_name"], nga_image_url(record),
                False, record.get("additional_images") is True, record.get("on_view") is True,
            )
