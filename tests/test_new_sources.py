"""Mia (canlı arama API'si) ve NGA (açık veri anlık görüntüsü) adaptörleri."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import config
from artfolio.curation import MuseumAPIClient
from artfolio.scoring.source_fairness import unavailable_points
from artfolio.sources import MiaSource, NGASource
from artfolio.sources.base import SourceAttemptStatus
from artfolio.sources.mia import mia_is_public_domain
from artfolio.sources.nga import NGA_IIIF_PREFIX, NGA_SNAPSHOT, load_nga_snapshot


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        yield self.payload

    def close(self):
        pass


def mia_item(**overrides):
    item = {
        "id": 1978, "title": "Convulsionists of Tangier", "artist": "Eugène Delacroix",
        "life_date": "French, 1798–1863", "dated": "1837–38", "medium": "Oil on canvas",
        "classification": "Paintings", "object_name": "Painting", "rights_type": "Public Domain",
        "restricted": None, "public_access": 1, "image": "valid", "image_width": 6536,
        "image_height": 4876, "room": "G357", "highlights": 0, "nationality": "French",
        "dimension": "38 3/4 x 51 7/8 in. (98.4 x 131.8 cm) (canvas)\r\n50 x 63 in. (outer frame)",
    }
    item.update(overrides)
    return item


def mia_page(*items, total=None):
    hits = [{"_source": item} for item in items]
    return FakeResponse({"hits": {"total": {"value": len(hits) if total is None else total}, "hits": hits}})


def nga_record(**overrides):
    record = {
        "id": "46114", "title": "The Emperor Napoleon in His Study at the Tuileries",
        "date": "1812", "artist": "Jacques-Louis David", "medium": "oil on canvas",
        "dimensions": "overall: 203.9 x 125.1 cm", "classification": "painting",
        "subclassification": "", "on_view": True, "additional_images": False,
        "iiif": NGA_IIIF_PREFIX + "abc-123", "width": 3000, "height": 4800,
        "openaccess": True, "alt": "A man in uniform stands beside a desk.",
    }
    record.update(overrides)
    return record


class TestMiaSource(unittest.TestCase):
    def setUp(self):
        self.client = MuseumAPIClient()
        self.mia = self.client._sources["mia"]
        self.mia.session = Mock()

    def _serve(self, *responses, unavailable_images=(), error_pages=()):
        """Arama yanıtları sırayla; görsel yoklaması (Range isteği) ayrı yanıtlanır."""
        searches = list(responses)
        self.probed = []

        def get(url, **kwargs):
            if url.startswith("https://0.api.artsmia.org/"):
                self.probed.append(url)
                if url in unavailable_images:
                    return FakeResponse(b"", status_code=403)
                if url in error_pages:
                    return FakeResponse(b"<br />\n<b>Warning</b>: mkdir()", status_code=200)
                return FakeResponse(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01", status_code=206)
            return searches.pop(0)

        self.mia.session.get = Mock(side_effect=get)

    def _search_calls(self):
        return [c for c in self.mia.session.get.call_args_list if c.args[0].startswith(MiaSource.SEARCH_URL)]

    def test_public_domain_painting_is_selected_with_metadata(self):
        self._serve(mia_page(mia_item()))
        artwork = self.mia.fetch_artwork(set(), "Painting")

        self.assertIsNotNone(artwork)
        self.assertEqual((artwork.museum, artwork.id), ("mia", "1978"))
        self.assertTrue(artwork.is_publishable)
        self.assertEqual(artwork.license_name, "Public Domain")
        self.assertEqual(artwork.image_url, "https://0.api.artsmia.org/full/1978.jpg")
        self.assertEqual(artwork.original_source_url, "https://collections.artsmia.org/art/1978")
        self.assertEqual(artwork.artist_bio, "Eugène Delacroix (French, 1798–1863)")
        self.assertEqual(artwork.dimensions, "38 3/4 x 51 7/8 in. (98.4 x 131.8 cm) (canvas)")
        self.assertEqual(artwork.medium_type, "Painting")
        self.assertGreaterEqual(artwork.score, config.MINIMUM_QUALITY_SCORE)

        search = self._search_calls()[0]
        self.assertIn("Public%20Domain", search.args[0])
        self.assertIn("classification%3A%22Paintings%22", search.args[0])
        self.assertIn("from", search.kwargs["params"])
        self.assertEqual(self.probed, ["https://0.api.artsmia.org/full/1978.jpg"])

    def test_restricted_or_copyrighted_records_are_rights_rejections(self):
        self._serve(mia_page(
            mia_item(id=1, restricted=1),
            mia_item(id=2, rights_type="In Copyright"),
            mia_item(id=3, rights_type="No Copyright - United States"),
        ))
        artwork = self.mia.fetch_artwork(set(), "Painting")

        self.assertIsNone(artwork)
        self.assertEqual(self.mia.last_fetch_stats["rejected_rights"], 3)
        self.assertEqual(self.mia.last_fetch_health.status, SourceAttemptStatus.SUCCESS)

    def test_rights_rule_matches_shared_licence_rules(self):
        self.assertTrue(mia_is_public_domain(mia_item(restricted=0)))
        self.assertTrue(mia_is_public_domain(mia_item(restricted="")))
        self.assertFalse(mia_is_public_domain(mia_item(rights_type="public domain")))
        self.assertFalse(mia_is_public_domain(mia_item(rights_type=None)))

    def test_oversized_or_invalid_image_is_rejected_before_download(self):
        self._serve(mia_page(
            mia_item(id=1, image_width=12000, image_height=12000),
            mia_item(id=2, image="invalid"),
            mia_item(id=3, image_width=None),
        ))
        self.assertIsNone(self.mia.fetch_artwork(set(), "Painting"))
        self.assertEqual(self.mia.last_fetch_stats["rejected_image"], 3)

    def test_posted_ids_are_skipped(self):
        self._serve(mia_page(mia_item()))
        self.assertIsNone(self.mia.fetch_artwork({"1978"}, "Painting"))
        self.assertEqual(self.mia.last_fetch_stats["duplicates"], 1)

    def test_empty_random_page_retries_once_inside_total(self):
        self._serve(mia_page(total=12), mia_page(mia_item()))
        with patch("artfolio.sources.mia.random.randint", side_effect=[30, 0]):
            artwork = self.mia.fetch_artwork(set(), "Painting")

        self.assertEqual(artwork.id, "1978")
        offsets = [call.kwargs["params"]["from"] for call in self._search_calls()]
        self.assertEqual(offsets, [1200, 0])

    def test_missing_full_size_image_skips_to_next_candidate(self):
        self._serve(
            mia_page(mia_item(id=1), mia_item(id=2), mia_item(id=3)),
            unavailable_images={"https://0.api.artsmia.org/full/1.jpg"},
            error_pages={"https://0.api.artsmia.org/full/2.jpg"},
        )
        with patch("artfolio.sources.mia.random.shuffle"):
            artwork = self.mia.fetch_artwork(set(), "Painting")

        self.assertEqual(artwork.id, "3")
        self.assertEqual(self.mia.last_fetch_stats["rejected_image"], 2)
        self.assertEqual(self.mia.last_fetch_health.status, SourceAttemptStatus.SUCCESS)

    def test_place_of_origin_is_not_treated_as_artist(self):
        fields = MiaSource._display_fields(mia_item(artist="Italy (Rome)", life_date=None, country="Italy"))
        self.assertEqual((fields["artist"], fields["artist_bio"]), ("Unknown Artist", "Italy (Rome)"))
        named = MiaSource._display_fields(mia_item(artist="Ōmori Shōhō", life_date=None, country="Japan"))
        self.assertEqual(named["artist"], "Ōmori Shōhō")

    def test_http_error_is_operational_failure(self):
        self._serve(FakeResponse({}, status_code=404))
        self.assertIsNone(self.mia.fetch_artwork(set(), "Painting"))
        self.assertEqual(self.mia.last_fetch_health.status, SourceAttemptStatus.FAILURE)
        self.assertEqual(self.mia.last_fetch_health.failure_reason, "http_404")


class TestNGASource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MuseumAPIClient()

    def _source(self, *records):
        path = Path(self.tmp.name) / "nga.json"
        path.write_text(json.dumps({"records": list(records)}), encoding="utf-8")
        nga = NGASource(Mock(), self.client.scoring_telemetry, self.client.pool_telemetry,
                        self.client.pool_coverage, snapshot_path=path)
        return nga

    def test_open_access_painting_is_selected_with_cc0_licence(self):
        nga = self._source(nga_record())
        artwork = nga.fetch_artwork(set(), "Painting")

        self.assertIsNotNone(artwork)
        self.assertEqual((artwork.museum, artwork.id), ("nga", "46114"))
        self.assertTrue(artwork.is_publishable)
        self.assertEqual(artwork.license_name, "CC0 1.0")
        self.assertEqual(artwork.image_url, NGA_IIIF_PREFIX + "abc-123/full/!3000,3000/0/default.jpg")
        self.assertEqual(
            artwork.original_source_url, "https://www.nga.gov/collection/art-object-page.46114.html"
        )
        self.assertEqual(artwork.alt_text, "A man in uniform stands beside a desk.")
        nga.session.get.assert_not_called()

    def test_target_medium_filters_the_snapshot(self):
        nga = self._source(nga_record(id="1"), nga_record(
            id="2", classification="sculpture", subclassification="bust", medium="marble",
        ))
        artwork = nga.fetch_artwork(set(), "Sculpture")
        self.assertEqual(artwork.id, "2")
        self.assertEqual(artwork.medium_type, "Sculpture")

    def test_missing_open_access_flag_is_rights_rejection(self):
        nga = self._source(nga_record(openaccess=False), nga_record(id="2", openaccess="1"))
        self.assertIsNone(nga.fetch_artwork(set(), "Painting"))
        self.assertEqual(nga.last_fetch_stats["rejected_rights"], 2)

    def test_foreign_image_host_is_rejected(self):
        nga = self._source(nga_record(iiif="https://evil.example/iiif/abc"))
        self.assertIsNone(nga.fetch_artwork(set(), "Painting"))
        self.assertEqual(nga.last_fetch_stats["rejected_image"], 1)

    def test_medium_notes_after_double_slash_are_dropped(self):
        nga = self._source(nga_record(
            classification="sculpture", subclassification="statuette",
            medium="bronze//Light brown patina",
        ))
        artwork = nga.fetch_artwork(set(), "Sculpture")
        self.assertEqual(artwork.raw_medium, "bronze")

    def test_side_notes_are_dropped_from_titles(self):
        cases = {
            "Lot and His Daughters [reverse]": "Lot and His Daughters",
            "Ginevra de' Benci [obverse]": "Ginevra de' Benci",
            "Indian Tobacco Shop Sign [reverse, Indian facing right]": "Indian Tobacco Shop Sign",
            "[reverse]": "Untitled",
            # Pano notu eserin hangi parçası olduğunu söyler; korunur.
            "The Fall of Man [middle panel]": "The Fall of Man [middle panel]",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(NGASource._display_fields(nga_record(title=raw))["title"], expected)

    def test_missing_snapshot_disables_source_without_failure(self):
        nga = NGASource(Mock(), self.client.scoring_telemetry, self.client.pool_telemetry,
                        self.client.pool_coverage, snapshot_path=Path(self.tmp.name) / "missing.json")
        self.assertIsNone(nga.fetch_artwork(set(), "Painting"))
        self.assertEqual(nga.last_fetch_health.status, SourceAttemptStatus.DISABLED)


class TestShippedNGASnapshot(unittest.TestCase):
    """Repodaki anlık görüntü: yenileme betiğinin süzgeçleri korunmuş olmalı."""

    def test_snapshot_is_open_access_paintings_and_free_standing_sculpture(self):
        records = load_nga_snapshot(NGA_SNAPSHOT)
        self.assertGreaterEqual(len(records), 3000)
        self.assertTrue(all(r["openaccess"] is True for r in records))
        self.assertTrue(all(r["iiif"].startswith(NGA_IIIF_PREFIX) for r in records))
        self.assertEqual({r["classification"] for r in records}, {"painting", "sculpture"})
        excluded = {"medal/medallion", "plaquette", "coin", "utilitarian object"}
        self.assertFalse(any(r["subclassification"] in excluded for r in records))
        self.assertEqual(len({r["id"] for r in records}), len(records))


class TestNGASnapshotRefresh(unittest.TestCase):
    def test_unchanged_records_skip_the_write(self):
        from scripts.refresh_nga_open_access import snapshot_unchanged, write_snapshot

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nga.json"
            records = [nga_record(id="1"), nga_record(id="2")]
            self.assertFalse(snapshot_unchanged(records, path))  # dosya yok
            write_snapshot(records, path)
            self.assertTrue(snapshot_unchanged(records, path))
            self.assertFalse(snapshot_unchanged(records[:1], path))
            self.assertEqual(load_nga_snapshot(path), records)


class TestNewSourceFairness(unittest.TestCase):
    def test_missing_signals(self):
        self.assertEqual(unavailable_points("mia"), 25)  # highlight listesi çok dar, ek görsel yok
        self.assertEqual(unavailable_points("nga"), 20)  # highlight bayrağı yok


if __name__ == "__main__":
    unittest.main()
