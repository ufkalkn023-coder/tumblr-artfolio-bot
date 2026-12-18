"""Minneapolis Institute of Art (Mia) kaynak adaptörü.

Uç nokta: https://search.artsmia.org/<Elasticsearch query_string>?size=N&from=M
(anahtarsız). Hak kapısı eser bazlıdır: yalnızca ``rights_type == "Public
Domain"`` ve ``restricted`` işaretsiz kayıtlar yayınlanabilir (fail-closed).
Görseller 0.api.artsmia.org üzerinden tam çözünürlükte gelir.
"""

import json
import random
from typing import Optional, Set
from urllib.parse import quote

import config
import requests

from artfolio.domain.artwork import Artwork
from artfolio.scoring.scorer import ArtworkScorer
from artfolio.scoring.source_fairness import fair_score
from image_processor import MAX_IMAGE_DIMENSION, MAX_IMAGE_PIXELS

from .base import _sanitize_reason, HTTP_TIMEOUT, MuseumSource, is_persisted_duplicate, logger
from http_requests import IMAGE_REQUEST_HEADERS, request_with_bounded_retry

PUBLIC_DOMAIN_RIGHTS = "Public Domain"
NOT_ON_VIEW = "not on view"


def mia_image_url(object_id) -> str:
    return f"https://0.api.artsmia.org/full/{object_id}.jpg"


def mia_object_url(object_id) -> str:
    return f"https://collections.artsmia.org/art/{object_id}"


def mia_is_public_domain(item: dict) -> bool:
    """Eser bazlı hak kararı: Public Domain beyanı var ve görsel kısıtlı değil."""
    return item.get("rights_type") == PUBLIC_DOMAIN_RIGHTS and not item.get("restricted")


def _mia_image_fits(item: dict) -> bool:
    """Tam boy görsel image_processor sınırlarına sığıyor mu (indirmeden önce)."""
    try:
        width = int(item.get("image_width") or 0)
        height = int(item.get("image_height") or 0)
    except (TypeError, ValueError):
        return False
    return (
        0 < width <= MAX_IMAGE_DIMENSION
        and 0 < height <= MAX_IMAGE_DIMENSION
        and width * height <= MAX_IMAGE_PIXELS
    )


# Dosya imzaları: Mia'nın CDN'i bazı eksik görseller için 200 ile PHP hata
# sayfası döndürür; durum kodu ve Content-Type tek başına yetmez.
_IMAGE_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")


def _looks_like_image(head: bytes) -> bool:
    return head.startswith(_IMAGE_SIGNATURES) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def _mia_artist(item: dict) -> str:
    """Mia anonim eserlerde sanatçı alanına köken yazar ("Italy (Rome)", "China").

    Yaşam tarihi olmayan ve ülke adıyla başlayan değer sanatçı değil kökendir;
    bilinen sanatçı puanı ve sanatçı bekleme kuralı ona uygulanmamalı.
    """
    artist = (item.get("artist") or "").strip()
    country = (item.get("country") or "").strip()
    if not artist:
        return "Unknown Artist"
    if not (item.get("life_date") or "").strip() and country and artist.casefold().startswith(country.casefold()):
        return "Unknown Artist"
    return artist


def _mia_on_view(item: dict) -> bool:
    room = (item.get("room") or "").strip()
    return bool(room) and room.casefold() != NOT_ON_VIEW


def _first_line(value) -> str:
    return " ".join(str(value or "").splitlines()[:1]).strip()


class MiaSource(MuseumSource):
    source_id = "mia"
    museum_name = "Minneapolis Institute of Art"

    SEARCH_URL = "https://search.artsmia.org/"
    PAGE_SIZE = 40
    BASE_QUERY = 'rights_type:"Public Domain" AND image:valid AND public_access:1'

    # Mia "classification" değerleri; eşleşmeyen tür karışık aramaya düşer.
    TARGET_CLASSIFICATIONS = {
        "Painting": "Paintings",
        "Sculpture": "Sculpture",
        "Drawing": "Drawings",
    }

    # Kayıt sayısı kaynağa göre değişir (Aralık 2026: ~2.600 resim, ~1.000
    # heykel). Rastgele ofset taşarsa toplam sayıyla bir kez yeniden denenir.
    MAX_RANDOM_OFFSET = 2400

    def _query(self, target_medium: Optional[str]) -> str:
        query = self.BASE_QUERY
        classification = self.TARGET_CLASSIFICATIONS.get(target_medium)
        if classification:
            query += f' AND classification:"{classification}"'
        return query

    def _search(self, query: str, offset: int):
        url = self.SEARCH_URL + quote(query, safe="")
        params = {"size": self.PAGE_SIZE, "from": offset}
        return request_with_bounded_retry(
            lambda: self.session.get(url, params=params, timeout=HTTP_TIMEOUT),
            endpoint="mia_search",
            logger=logger,
        )

    def _fetch_hits(self, query: str):
        """Rastgele bir sayfa döndürür; (hits, http_status) — status 200 değilse hits None."""
        offset = random.randint(0, self.MAX_RANDOM_OFFSET // self.PAGE_SIZE) * self.PAGE_SIZE
        resp = self._search(query, offset)
        if resp.status_code != 200:
            return None, resp.status_code
        data = resp.json()
        hits_block = data.get("hits") or {}
        hits = hits_block.get("hits") or []
        if not hits and offset:
            total = (hits_block.get("total") or {}).get("value") or 0
            if total > 0:
                offset = random.randint(0, max(0, total - self.PAGE_SIZE))
                resp = self._search(query, offset)
                if resp.status_code != 200:
                    return None, resp.status_code
                hits = ((resp.json().get("hits") or {}).get("hits")) or []
        return [h.get("_source") or {} for h in hits if isinstance(h, dict)], 200

    def fetch_artwork(self, posted_ids: Set[str], target_medium: str = None) -> Optional[Artwork]:
        stats = self._start_fetch_stats()
        logger.info(f"Minneapolis Institute of Art (Mia) API taranıyor (Hedef: {target_medium or 'Karışık'})...")

        try:
            artworks, status = self._fetch_hits(self._query(target_medium))
            if artworks is None:
                self._record_health_failure(f"http_{status}")
                logger.error("source=mia api_failure type=http_status status=%s", status)
                return None
            if not artworks:
                self._log_fetch_stats(stats)
                return None

            stats["candidates"] = len(artworks)
            stats["duplicates"] = sum(
                1 for item in artworks if is_persisted_duplicate(posted_ids, item.get("id"))
            )
            self.scoring_telemetry.record_duplicate("mia", stats["duplicates"])
            self._safe_pool_operation(self.record_pool, artworks, posted_ids)
            logger.info("source=mia candidate_response_count=%d", stats["candidates"])

            random.shuffle(artworks)

            for item in artworks:
                artwork_id = str(item.get("id") or "")
                if not artwork_id or artwork_id in posted_ids:
                    continue
                self.scoring_telemetry.record_evaluated("mia")

                if item.get("image") != "valid" or not _mia_image_fits(item):
                    stats["rejected_image"] += 1
                    continue
                image_url = mia_image_url(artwork_id)

                fields = self._display_fields(item)
                on_view = _mia_on_view(item)
                is_highlight = bool(item.get("highlights"))

                score, log_summary = ArtworkScorer.calculate_score(
                    title=fields["title"], artist=fields["artist"], date_str=fields["date"],
                    raw_medium=fields["raw_medium"], classification=fields["classification"],
                    object_name=fields["object_name"], image_url=image_url,
                    is_highlight=is_highlight, has_additional_images=False, on_view=on_view,
                )
                score = fair_score(score, "mia")

                logger.debug(f"Mia ID {artwork_id} Değerlendirmesi: {log_summary}")
                self.scoring_telemetry.record_scored(
                    "mia", fields["raw_medium"], fields["classification"], fields["object_name"],
                    fields["artist"], score, is_highlight, on_view, False,
                )

                if score < config.MINIMUM_QUALITY_SCORE:
                    stats["rejected_quality"] += 1
                    continue

                is_public_domain = mia_is_public_domain(item)
                if not is_public_domain:
                    stats["rejected_rights"] += 1
                    logger.warning(
                        "rights_rejection source=mia object_id=%s reason=rights_not_publishable",
                        artwork_id,
                    )
                    continue

                if not self._full_image_available(image_url):
                    # Tam boy görsellerin bir kısmı (Aralık 2026: ~%27) 403 döner
                    # ve metadata bunu göstermez; seçmeden önce tek bayt istenir.
                    stats["rejected_image"] += 1
                    logger.info("source=mia object_id=%s image_unavailable", artwork_id)
                    continue

                stats["eligible"] = 1
                self._log_fetch_stats(stats)
                self._record_health_success()
                medium_type = ArtworkScorer.classify_medium(
                    fields["raw_medium"], fields["classification"], fields["object_name"]
                )
                logger.info(
                    f"✓ Mia Eseri Onaylandı ({score}/100): '{fields['title']}' by {fields['artist']} [{medium_type}]"
                )
                return Artwork(
                    museum="mia",
                    id=artwork_id,
                    title=fields["title"],
                    artist=fields["artist"],
                    artist_bio=fields["artist_bio"],
                    date=fields["date"],
                    image_url=image_url,
                    original_source_url=mia_object_url(artwork_id),
                    museum_name=self.museum_name,
                    location_info=(item.get("room") or "").strip() if on_view else self.museum_name,
                    dimensions=_first_line(item.get("dimension")),
                    medium_type=medium_type,
                    raw_medium=fields["raw_medium"],
                    score=score,
                    style_or_era=(item.get("nationality") or "").strip() or None,
                    alt_text=f"{fields['title']} by {fields['artist']}. {fields['raw_medium']}.",
                    license_name=PUBLIC_DOMAIN_RIGHTS,
                    rights_statement=str(item.get("rights_type") or ""),
                    is_public_domain=is_public_domain,
                )

        except (requests.Timeout, requests.ConnectionError) as e:
            logger.error("source=mia api_failure type=%s", type(e).__name__)
            self._record_health_failure("timeout" if isinstance(e, requests.Timeout) else "connection_error")
        except json.JSONDecodeError as e:
            logger.error("source=mia api_failure type=%s", type(e).__name__)
            self._record_health_failure("malformed_json")
        except Exception as e:
            logger.error("source=mia api_failure type=%s detail=%s", type(e).__name__, _sanitize_reason(e))
            self._record_health_failure("internal_error")

        self._log_fetch_stats(stats)
        return None

    def _full_image_available(self, image_url: str) -> bool:
        """İlk 16 baytı ister ve dosya imzasına bakar.

        Ağ hatası kaynak arızası sayılmaz; yalnızca bu aday atlanır.
        """
        try:
            resp = self.session.get(
                image_url, headers={**IMAGE_REQUEST_HEADERS, "Range": "bytes=0-15"},
                timeout=HTTP_TIMEOUT, stream=True,
            )
        except requests.RequestException:
            return False
        try:
            if resp.status_code not in (200, 206):
                return False
            head = next(resp.iter_content(chunk_size=16), b"")
            return _looks_like_image(head[:16])
        except requests.RequestException:
            return False
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

    @staticmethod
    def _display_fields(item: dict) -> dict:
        artist = _mia_artist(item)
        raw_artist = (item.get("artist") or "").strip()
        life_date = (item.get("life_date") or "").strip()
        if artist != "Unknown Artist" and life_date:
            artist_bio = f"{artist} ({life_date})"
        elif artist == "Unknown Artist" and raw_artist:
            artist_bio = raw_artist  # köken bilgisi caption'da kalır
        else:
            artist_bio = artist
        return {
            "title": (item.get("title") or "").strip() or "Untitled",
            "artist": artist,
            "artist_bio": artist_bio,
            "date": (item.get("dated") or "").strip() or "Unknown Date",
            "raw_medium": (item.get("medium") or "").strip(),
            "classification": (item.get("classification") or "").strip(),
            "object_name": (item.get("object_name") or "").strip(),
        }

    def record_pool(self, artworks, posted_ids: Set[str]):
        """Shadow-telemetry for the materialized Mia candidate page."""
        source = "mia"
        self._set_pool_coverage(source, "partial", len(artworks))
        self.pool_telemetry.record_duplicate(
            source, sum(1 for item in artworks if is_persisted_duplicate(posted_ids, item.get("id")))
        )
        for item in artworks:
            artwork_id = str(item.get("id") or "")
            if not artwork_id or artwork_id in posted_ids:
                continue
            fields = self._display_fields(item)
            self._record_pool_candidate(
                source, fields["title"], fields["artist"], fields["date"], fields["raw_medium"],
                fields["classification"], fields["object_name"],
                mia_image_url(artwork_id) if item.get("image") == "valid" else "",
                bool(item.get("highlights")), False, _mia_on_view(item),
            )
