"""Rijksmuseum (Amsterdam) kaynak adaptörü — Linked Art (JSON-LD) API.

Eski www.rijksmuseum.nl/api (anahtarlı) 410 Gone döner. Yeni uçlar anahtarsızdır:

- Arama:  https://data.rijksmuseum.nl/search/collection  → yalnızca nesne URI'leri
          (sayfa başı 100, opak pageToken). Çeşitlilik için rastgele bir on yıl
          (`creationDate=165*`) filtresi kullanılır; joker karakterler desteklenir.
- Nesne:  https://id.rijksmuseum.nl/<sayısal id>  → tek istekte başlık, sanatçı,
          tarih, teknik, ölçüler, IIIF görsel ve GÖRSEL BAZLI hak beyanı.

Yayın hakkı (fail-closed): yalnızca görselin kendi DigitalObject kaydı Public
Domain Mark 1.0 veya CC0 1.0 beyan ediyorsa yayınlanabilir. Beyan yoksa ret.

Highlight havuzu: rastgele arama müzenin ~1000 eserlik "Top 1000" seçkisine
nadiren denk gelir (highlight olmayan eserlerin tavanı ~65). Önce repodaki
anlık görüntüden (data/rijksmuseum_top1000.json, scripts/refresh_rijksmuseum_top1000.py)
hedef türdeki adaylar denenir; uygun eser çıkmazsa arama yoluna düşülür.
"""

import json
import random
import re
from pathlib import Path
from typing import Iterable, List, Optional, Set

import config
import requests

from artfolio.domain.artwork import Artwork
from artfolio.scoring.scorer import ArtworkScorer
from artfolio.scoring.source_fairness import fair_score

from .base import _sanitize_reason, HTTP_TIMEOUT, MuseumSource, is_persisted_duplicate, logger
from http_requests import request_with_bounded_retry

AAT_ENGLISH = "http://vocab.getty.edu/aat/300388277"
AAT_MATERIAL_STATEMENT = "http://vocab.getty.edu/aat/300435429"
AAT_DIMENSION_STATEMENT = "http://vocab.getty.edu/aat/300435430"

# Müzenin kendi seçkileri ("Top 100", "Top 1000"): Met isHighlight karşılığı.
HIGHLIGHT_SETS = frozenset({
    "https://id.rijksmuseum.nl/260213",
    "https://id.rijksmuseum.nl/260214",
})

PUBLISHABLE_LICENSES = frozenset({
    "https://creativecommons.org/publicdomain/mark/1.0/",
    "https://creativecommons.org/publicdomain/zero/1.0/",
})

_OBJECT_ID_PATTERN = re.compile(r"^https://id\.rijksmuseum\.nl/(\d+)$")
_PARENTHETICAL = re.compile(r"\s*\([^)]*\)\s*$")

TOP_1000_SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "rijksmuseum_top1000.json"
# OAI-PMH setSpec'leri: yalnızca aday ön filtresi; hak kararı nesne lisansından verilir.
PUBLIC_DOMAIN_SET = "260239"
MEDIUM_SETS = {
    "painting": "261208",
    "sculpture": "26126",
    "drawing": "26133",
}


def load_top1000_snapshot(path: Path = TOP_1000_SNAPSHOT) -> List[dict]:
    """Anlık görüntü kayıtları; eksik/bozuk dosyada boş liste (arama yolu sürer)."""
    try:
        with open(path, encoding="utf-8") as fh:
            records = json.load(fh).get("records")
    except FileNotFoundError:
        logger.warning("source=rijksmuseum highlight_snapshot_missing")
        return []
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("source=rijksmuseum highlight_snapshot_invalid type=%s", type(e).__name__)
        return []
    if not isinstance(records, list):
        logger.warning("source=rijksmuseum highlight_snapshot_invalid type=records")
        return []
    return [
        r for r in records
        if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("sets"), list)
    ]


def _one(value) -> dict:
    """Linked Art'ta tek nesne ya da liste olabilen alanı ilk sözlüğe indirger.

    Örn. birden fazla yapımcısı olan eserlerde produced_by.timespan bir listedir.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, dict)), {})
    return {}


def _contents(entries: Iterable, classification: Optional[str] = None) -> List[str]:
    """Linked Art Name/LinguisticObject listesinden metinler; İngilizce önce."""
    english, other = [], []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if classification is not None and classification not in {
            c.get("id") for c in entry.get("classified_as") or [] if isinstance(c, dict)
        }:
            continue
        content = (entry.get("content") or "").strip()
        if not content:
            continue
        languages = {lang.get("id") for lang in entry.get("language") or [] if isinstance(lang, dict)}
        (english if AAT_ENGLISH in languages else other).append(content)
    return english + other


def _names(obj) -> List[str]:
    return _contents(
        entry for entry in _one(obj).get("identified_by") or []
        if isinstance(entry, dict) and entry.get("type") == "Name"
    )


def _artist(production: dict) -> str:
    """'Henriëtte Ronner (mentioned on object)' → 'Henriëtte Ronner'."""
    statements = _contents(production.get("referred_to_by"))
    if not statements:
        return ""
    return _PARENTHETICAL.sub("", statements[0]).strip()


def _image_and_license(obj: dict):
    """subject_of → digitally_carried_by → IIIF access_point + o görselin lisans URI'si."""
    for subject in obj.get("subject_of") or []:
        for digital in (subject or {}).get("digitally_carried_by") or []:
            for access in (digital or {}).get("access_point") or []:
                url = (access or {}).get("id") or ""
                if "iiif" not in url:
                    continue
                licenses = _contents(digital.get("referred_to_by"))
                return url, (licenses[0] if licenses else "")
    return "", ""


def _sized_iiif_url(url: str, width: int = 2000) -> str:
    """full/max görseller 20 MP'yi aşabilir; image_processor sınırları için genişliği sabitler."""
    return url.replace("/full/max/", f"/full/{width},/")


def _public_page(obj: dict) -> str:
    for subject in obj.get("subject_of") or []:
        for digital in (subject or {}).get("digitally_carried_by") or []:
            if (digital or {}).get("format") != "text/html":
                continue
            for access in digital.get("access_point") or []:
                url = (access or {}).get("id") or ""
                if url.startswith("https://www.rijksmuseum.nl/"):
                    return url.replace("/nl/collectie/", "/en/collection/")
    return ""


class RijksmuseumSource(MuseumSource):
    source_id = "rijksmuseum"
    museum_name = "Rijksmuseum, Amsterdam"

    SEARCH_URL = "https://data.rijksmuseum.nl/search/collection"
    MAX_DETAIL_FETCHES = 12

    TARGET_TYPE_PARAMS = {
        "Painting": "painting",
        "Sculpture": "sculpture",
        "Drawing": "drawing",
    }
    # Koleksiyonun kamu malı yoğunluğu 1500-1899; aramada bu dönemden rastgele bir
    # on yıl (heykelde yüzyıl, aşağıya bakın) seçilir.
    CENTURIES = ("15", "16", "17", "18")
    DECADES = [f"{century}{decade}" for century in CENTURIES for decade in range(10)]
    # Heykel koleksiyonu on yıllara bölününce havuz tükeniyor (1720*: 1, 1840*: 0
    # sonuç; yüzyıl düzeyinde ~70-100). Bu türler için yüzyıl öneki kullanılır.
    CENTURY_GRANULARITY_TYPES = frozenset({"sculpture"})

    def _creation_date_prefix(self, search_type: str) -> str:
        periods = self.CENTURIES if search_type in self.CENTURY_GRANULARITY_TYPES else self.DECADES
        return f"{random.choice(periods)}*"

    # Top 1000 eserlerinin çoğu eşiği geçer; birkaç detay isteği yeterlidir.
    MAX_HIGHLIGHT_FETCHES = 6
    _top1000_records: Optional[List[dict]] = None

    def _highlight_candidates(self, search_type: str, posted_ids: Set[str]) -> List[str]:
        """Hedef türdeki, kamu malı işaretli, daha önce yayınlanmamış Top 1000 kimlikleri (karışık)."""
        medium_set = MEDIUM_SETS.get(search_type)
        if medium_set is None:
            return []
        if self._top1000_records is None:
            self._top1000_records = load_top1000_snapshot()
        ids = [
            r["id"] for r in self._top1000_records
            if PUBLIC_DOMAIN_SET in r["sets"] and medium_set in r["sets"] and r["id"] not in posted_ids
        ]
        random.shuffle(ids)
        return ids

    def _evaluate_ids(self, object_ids: List[str], search_type: str, stats: dict) -> Optional[Artwork]:
        """Kimlikleri sırayla değerlendirir; ilk uygun eseri döndürür.

        Operasyonel arızalar (timeout, bağlantı, bozuk JSON) kaynak düzeyine yükselir.
        """
        for obj_id in object_ids:
            try:
                artwork = self._evaluate(obj_id, search_type, stats)
            except (requests.Timeout, requests.ConnectionError, json.JSONDecodeError):
                raise
            except Exception as e:
                # Tek bir nesnenin beklenmedik şekli kaynağı arızalı yapmaz;
                # nesne atlanır, arama sürer.
                stats["rejected_other"] += 1
                logger.warning(
                    "source=rijksmuseum object_parse_failed object_id=%s type=%s detail=%s",
                    obj_id, type(e).__name__, _sanitize_reason(e),
                )
                continue
            if artwork is not None:
                stats["eligible"] = 1
                self._log_fetch_stats(stats)
                self._record_health_success()
                return artwork
        return None

    def fetch_artwork(self, posted_ids: Set[str], target_medium: str = None) -> Optional[Artwork]:
        stats = self._start_fetch_stats()
        logger.info(f"Rijksmuseum API taranıyor (Hedef: {target_medium or 'Karışık'})...")

        search_type = self.TARGET_TYPE_PARAMS.get(target_medium, "painting")
        params = {
            "type": search_type,
            "imageAvailable": "true",
            "creationDate": self._creation_date_prefix(search_type),
        }

        try:
            highlight_ids = self._highlight_candidates(search_type, posted_ids)
            if highlight_ids:
                self._set_pool_coverage("rijksmuseum", "partial", 0)  # _evaluate sayaç kaydı bekler
                stats["candidates"] += len(highlight_ids)
                logger.info(
                    "source=rijksmuseum highlight_pool_candidates=%d medium=%s",
                    len(highlight_ids), search_type,
                )
                artwork = self._evaluate_ids(
                    highlight_ids[:self.MAX_HIGHLIGHT_FETCHES], search_type, stats,
                )
                if artwork is not None:
                    return artwork

            resp = request_with_bounded_retry(
                lambda: self.session.get(self.SEARCH_URL, params=params, timeout=HTTP_TIMEOUT),
                endpoint="rijksmuseum_search",
                logger=logger,
            )
            if resp.status_code != 200:
                self._record_health_failure(f"http_{resp.status_code}")
                logger.error("source=rijksmuseum api_failure type=http_status status=%s", resp.status_code)
                return None

            object_ids = []
            for item in resp.json().get("orderedItems") or []:
                match = _OBJECT_ID_PATTERN.match((item or {}).get("id") or "")
                if match:
                    object_ids.append(match.group(1))
            if not object_ids:
                self._log_fetch_stats(stats)
                return None

            stats["candidates"] += len(object_ids)
            stats["duplicates"] = sum(1 for oid in object_ids if is_persisted_duplicate(posted_ids, oid))
            self.scoring_telemetry.record_duplicate("rijksmuseum", stats["duplicates"])
            self._set_pool_coverage("rijksmuseum", "partial", 0)
            self._safe_pool_operation(self.pool_telemetry.record_duplicate, "rijksmuseum", stats["duplicates"])
            logger.info("source=rijksmuseum candidate_response_count=%d", stats["candidates"])

            random.shuffle(object_ids)
            artwork = self._evaluate_ids(
                [oid for oid in object_ids if oid not in posted_ids][:self.MAX_DETAIL_FETCHES],
                search_type, stats,
            )
            if artwork is not None:
                return artwork

        except (requests.Timeout, requests.ConnectionError) as e:
            logger.error("source=rijksmuseum api_failure type=%s", type(e).__name__)
            self._record_health_failure("timeout" if isinstance(e, requests.Timeout) else "connection_error")
        except json.JSONDecodeError as e:
            logger.error("source=rijksmuseum api_failure type=%s", type(e).__name__)
            self._record_health_failure("malformed_json")
        except Exception as e:
            logger.error("source=rijksmuseum api_failure type=%s detail=%s", type(e).__name__, _sanitize_reason(e))
            self._record_health_failure("internal_error")

        self._log_fetch_stats(stats)
        return None

    def _evaluate(self, obj_id: str, search_type: str, stats: dict) -> Optional[Artwork]:
        self.scoring_telemetry.record_evaluated("rijksmuseum")
        detail_url = f"https://id.rijksmuseum.nl/{obj_id}"
        obj_resp = request_with_bounded_retry(
            lambda: self.session.get(
                detail_url, headers={"Accept": "application/ld+json"}, timeout=HTTP_TIMEOUT,
            ),
            endpoint="rijksmuseum_object",
            logger=logger,
        )
        if obj_resp.status_code == 404:
            stats["rejected_other"] += 1
            return None
        if obj_resp.status_code != 200:
            self._record_health_failure(f"http_{obj_resp.status_code}")
            return None

        obj = obj_resp.json()
        self.pool_coverage["rijksmuseum"]["materialized"] += 1
        self._safe_pool_operation(self.pool_telemetry.record_evaluated, "rijksmuseum")

        image_url, license_uri = _image_and_license(obj)
        if not image_url:
            stats["rejected_image"] += 1
            return None

        names = _names(obj)
        title = names[0] if names else "Untitled"
        production = _one(obj.get("produced_by"))
        artist = _artist(production) or "Unknown Artist"
        artist_bio = next(iter(_contents(
            statement
            for part in production.get("part") or []
            for statement in _one(part).get("referred_to_by") or []
        )), artist)
        dates = _names(production.get("timespan"))
        date_str = dates[0] if dates else "Unknown Date"
        materials = _contents(obj.get("referred_to_by"), AAT_MATERIAL_STATEMENT)
        raw_medium = materials[0] if materials else ""
        dimensions_list = _contents(obj.get("referred_to_by"), AAT_DIMENSION_STATEMENT)
        dimensions = dimensions_list[0] if dimensions_list else "Unknown dimensions"
        on_view = bool(obj.get("current_location"))
        is_highlight = any(
            (member or {}).get("id") in HIGHLIGHT_SETS for member in obj.get("member_of") or []
        )

        score, log_summary = ArtworkScorer.calculate_score(
            title=title, artist=artist, date_str=date_str,
            raw_medium=raw_medium, classification=search_type, object_name="",
            image_url=image_url, is_highlight=is_highlight, has_additional_images=False, on_view=on_view,
        )
        score = fair_score(score, "rijksmuseum")
        logger.debug(f"Rijksmuseum ID {obj_id} Değerlendirmesi: {log_summary}")
        self.scoring_telemetry.record_scored(
            "rijksmuseum", raw_medium, search_type, "", artist, score, is_highlight, on_view, False,
        )
        self._safe_pool_operation(
            self.pool_telemetry.record_scored,
            "rijksmuseum", raw_medium, search_type, "", artist, score, is_highlight, on_view, False,
        )

        if score < config.MINIMUM_QUALITY_SCORE:
            stats["rejected_quality"] += 1
            return None

        if license_uri not in PUBLISHABLE_LICENSES:
            stats["rejected_rights"] += 1
            logger.warning(
                "rights_rejection source=rijksmuseum object_id=%s reason=rights_not_publishable",
                obj_id,
            )
            return None

        medium_type = ArtworkScorer.classify_medium(raw_medium, search_type, "")
        logger.info(f"✓ Rijksmuseum Eseri Onaylandı ({score}/100): '{title}' by {artist} [{medium_type}]")
        return Artwork(
            museum="rijksmuseum",
            id=obj_id,
            title=title,
            artist=artist,
            artist_bio=artist_bio,
            date=date_str,
            image_url=_sized_iiif_url(image_url),
            original_source_url=_public_page(obj) or detail_url,
            museum_name=self.museum_name,
            location_info="Rijksmuseum, Amsterdam",
            dimensions=dimensions,
            medium_type=medium_type,
            raw_medium=raw_medium,
            score=score,
            style_or_era="Dutch Art",
            alt_text=f"{title} by {artist}. {raw_medium}.",
            license_url=license_uri,
            license_name="Public Domain" if "mark" in license_uri else "CC0 1.0",
            is_public_domain=True,
        )
