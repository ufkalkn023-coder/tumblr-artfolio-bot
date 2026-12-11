"""
test_artfolio_package.py - artfolio paket yapısı ve kaynak adaptörü testleri.

Kapsam:
  - Kaldırılan museum_api cephesinin hiçbir modülde geri gelmemesi
  - Doğrudan adaptör testleri: her kaynak sınıfı kendi modülünden kurulur,
    sağlayıcı HTTP'si mock'lanır (gerçek ağ yok)
  - AIC devre dışı bayrağının yeni kanonik patch yolu
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import config

from artfolio.curation import MuseumAPIClient
from artfolio.domain import Artwork
from artfolio.sources import (
    AICSource,
    CMASource,
    HarvardSource,
    MetSource,
    SMKSource,
)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


def build_client():
    return MuseumAPIClient()


class TestPackageStructure(unittest.TestCase):

    def test_artwork_semantics_preserved(self):
        """Alan modeli: rights alanları ve is_publishable semantiği aynen korunur."""
        artwork = Artwork(
            museum="met", id="1", title="T", artist="A", artist_bio="A", date="1900",
            image_url="https://example.com/x.jpg", original_source_url="https://example.com/o",
            museum_name="M", location_info="G", dimensions="10 cm", medium_type="Painting",
            raw_medium="Oil on canvas", score=90,
        )
        self.assertFalse(artwork.is_publishable)  # fail-closed default
        artwork.is_public_domain = True
        self.assertTrue(artwork.is_publishable)
        artwork.is_public_domain = 1
        self.assertFalse(artwork.is_publishable)  # yalnızca `is True`

    def test_retired_facade_is_not_imported_anywhere(self):
        """museum_api cephesi kaldırıldı; hiçbir modül onu geri getirmemeli."""
        self.assertFalse(Path("museum_api.py").exists())
        package_files = list(Path("artfolio").rglob("*.py")) + list(Path(".").glob("*.py"))
        self.assertTrue(package_files)
        for py_file in package_files:
            text = py_file.read_text(encoding="utf-8")
            facade = "museum" + "_api"  # bu dosyanın kendisi eşleşmesin
            self.assertNotIn(f"\nimport {facade}\n", text, f"{py_file} imports the facade")
            self.assertNotIn(f"from {facade} import", text, f"{py_file} imports the facade")


class TestSourceAdapters(unittest.TestCase):
    """Doğrudan adaptör testleri: kaynak sınıfları kendi modüllerinden kurulur."""

    def setUp(self):
        self.client = build_client()

    def _adapter(self, cls):
        return self.client._sources[cls.source_id]

    def test_client_owns_shared_session_and_telemetry(self):
        """Orkestratör tek bir oturum + telemetri kurar; adaptörlerle paylaşır."""
        met = self._adapter(MetSource)
        aic = self._adapter(AICSource)
        self.assertIs(met.session, aic.session)
        self.assertIs(self.client.session, met.session)
        self.assertIs(met.scoring_telemetry, self.client.scoring_telemetry)
        self.assertIs(aic.pool_telemetry, self.client.pool_telemetry)
        self.assertIs(self.client.pool_coverage, met.pool_coverage)

    def test_met_source_direct_normalization(self):
        met = self._adapter(MetSource)
        met.session.get = Mock(side_effect=[
            FakeResponse({"objectIDs": [123]}),
            FakeResponse({
                "isPublicDomain": True,
                "primaryImage": "https://example.com/mona-lisa.jpg",
                "title": "Mona Lisa",
                "artistDisplayName": "Leonardo da Vinci",
                "objectDate": "1503",
                "department": "European Paintings",
                "medium": "Oil on panel",
                "classification": "Paintings",
                "objectName": "Painting",
                "isHighlight": True,
                "additionalImages": ["detail.jpg"],
                "objectURL": "https://www.metmuseum.org/art/collection/search/123",
                "rightsAndReproduction": "Public domain",
            }),
        ])
        artwork = met.fetch_artwork(set())
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.museum, "met")
        self.assertEqual(artwork.museum_name, "The Metropolitan Museum of Art, New York")
        self.assertTrue(artwork.is_publishable)
        self.assertEqual(artwork.rights_statement, "Public domain")
        self.assertEqual(met.last_fetch_stats["source"], "met")

    def test_met_search_uses_v1_1_and_random_page_within_window(self):
        """v1 /search emekli (410): v1.1 kullanılır, rastgele sayfa 10.000 penceresinde kalır."""
        met = self._adapter(MetSource)
        met.session.get = Mock(side_effect=[
            FakeResponse({"total": 50_000, "objectIDs": list(range(1, 101))}),
            FakeResponse({"total": 50_000, "objectIDs": []}),
        ])
        with patch("artfolio.sources.met.random.randint", return_value=9_900) as randint:
            met.fetch_artwork(set())
        randint.assert_called_once_with(0, MetSource.SEARCH_RESULT_WINDOW - MetSource.SEARCH_PAGE_SIZE)
        first_url = met.session.get.call_args_list[0].args[0]
        self.assertIn("/v1.1/search", first_url)
        second_params = met.session.get.call_args_list[1].kwargs["params"]
        self.assertEqual(second_params["offset"], 9_900)
        self.assertEqual(second_params["limit"], MetSource.SEARCH_PAGE_SIZE)

    def test_met_search_single_page_needs_no_second_request(self):
        met = self._adapter(MetSource)
        met.session.get = Mock(side_effect=[FakeResponse({"total": 0, "objectIDs": None})])
        self.assertIsNone(met.fetch_artwork(set()))
        self.assertEqual(met.session.get.call_count, 1)

    def test_aic_source_direct_normalization(self):
        aic = self._adapter(AICSource)
        aic.session.post = Mock(return_value=FakeResponse({
            "data": [{
                "id": 456, "title": "The Test Painting", "artist_display": "Leonardo da Vinci",
                "date_display": "1503", "image_id": "test-image", "artwork_type_title": "Painting",
                "medium_display": "Oil on canvas", "classification_title": "Paintings",
                "is_public_domain": True, "is_boosted": True, "is_on_view": True,
            }],
            "config": {"iiif_url": "https://images.example/iiif/2"},
        }))
        artwork = aic.fetch_artwork(set())
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.image_url, "https://images.example/iiif/2/test-image/full/1686,/0/default.jpg")
        self.assertTrue(artwork.is_publishable)
        self.assertEqual(aic.last_fetch_stats["eligible"], 1)

    def test_cma_null_description_does_not_fail_source(self):
        """Regresyon: CMA bazı eserlerde description=null döner; TypeError kaynağı düşürmemeli."""
        cma = self._adapter(CMASource)
        cma.session.get = Mock(return_value=FakeResponse({"data": [{
            "id": 790, "title": "The Test Sculpture", "description": None,
            "creators": [{"description": "Auguste Rodin (French, 1840-1917)"}],
            "creation_date": "1904", "technique": "Bronze", "type": "Sculpture",
            "department": "Sculpture", "culture": ["French"],
            "images": {"web": {"url": "https://example.com/thinker.jpg"}},
            "current_location": "Gallery 1", "share_license_status": "CC0",
            "url": "https://www.clevelandart.org/art/collection/790",
        }]}))
        artwork = cma.fetch_artwork(set())
        self.assertIsNotNone(artwork)
        self.assertEqual(cma.last_fetch_health.status.value, "success")
        self.assertTrue(artwork.alt_text.startswith("The Test Sculpture by Auguste Rodin"))

    def test_cma_source_direct_rights_gate(self):
        cma = self._adapter(CMASource)
        cma.session.get = Mock(return_value=FakeResponse({"data": [{
            "id": 789, "title": "The Test Sculpture",
            "creators": [{"description": "Auguste Rodin (French, 1840-1917)"}],
            "creation_date": "1904", "technique": "Bronze", "type": "Sculpture",
            "department": "Sculpture", "culture": ["French"],
            "images": {"web": {"url": "https://example.com/thinker.jpg"}},
            "current_location": "Gallery 1", "share_license_status": "CC0",
            "url": "https://www.clevelandart.org/art/collection/789",
        }]}))
        artwork = cma.fetch_artwork(set())
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.license_name, "CC0")
        self.assertTrue(artwork.is_publishable)

    def test_smk_source_direct_fail_closed_without_flag(self):
        smk = self._adapter(SMKSource)
        smk.session.get = Mock(return_value=FakeResponse({"items": [{
            "object_number": "smk-1", "image_native": "https://example.com/s.jpg",
            "titles": [{"title": "X"}], "production": [], "production_date": [],
            "techniques": ["Wood"], "object_names": [{"name": "Object"}], "on_display": False,
        }]}))
        with patch.object(config, "MINIMUM_QUALITY_SCORE", 0):
            artwork = smk.fetch_artwork(set())
        self.assertIsNone(artwork)  # public_domain alanı yok -> fetch düzeyinde hak reddi
        self.assertEqual(smk.last_fetch_stats["rejected_rights"], 1)

    def test_harvard_source_direct_fail_closed(self):
        harvard = self._adapter(HarvardSource)
        harvard.session.get = Mock(return_value=FakeResponse({"records": [{
            "id": 1, "title": "H", "images": [{"baseimageurl": "https://example.com/h.jpg"}],
            "dated": "1900", "medium": "Oil on canvas", "classification": "Paintings",
            "imagepermissionlevel": 0,
        }]}))
        with patch.object(config, "HARVARD_API_KEY", "test-key"), \
                patch.object(config, "MINIMUM_QUALITY_SCORE", 0):
            artwork = harvard.fetch_artwork(set())
        self.assertIsNone(artwork)  # sağlayıcı hak bildirimi yok -> her zaman fail-closed
        self.assertEqual(harvard.last_fetch_stats["rejected_rights"], 1)

    def test_aic_disable_flag_patched_at_canonical_location(self):
        """AIC bayrağı artık artfolio.sources.aic üzerinden patch'lenir; bayrak
        açıkken orkestratör AIC fetcher'ını rotasyona dahil eder."""
        import requests

        client = build_client()
        aic_mock = Mock(return_value=None)
        client.fetch_aic_artwork = aic_mock
        # Gerçek ağ erişimini tamamen kes: paylaşılan oturum ve adaptör oturumları mock.
        offline_session = Mock(side_effect=requests.ConnectionError("offline"))
        client.session = offline_session
        for source in client._sources.values():
            source.session = offline_session

        with patch("artfolio.sources.aic.AIC_PUBLISHING_ENABLED", True), \
                patch("random.shuffle", side_effect=lambda values: None), \
                patch("http_requests.time.sleep"):
            client.get_random_artwork({})
        self.assertTrue(aic_mock.called)

    def test_pool_telemetry_delegation_preserves_client_contract(self):
        """client._record_aic_pool çağrıları adaptörün record_pool'una delege edilir."""
        client = build_client()
        with tempfile.TemporaryDirectory() as tmp:
            client._record_aic_pool([{
                "id": 1, "title": "P", "artist_display": "Public artist", "date_display": "1900",
                "image_id": "img", "artwork_type_title": "Painting", "medium_display": "Oil on canvas",
                "classification_title": "Paintings",
            }], {"9"})
            self.assertEqual(client.pool_coverage["aic"]["coverage"], "full")
            path = Path(tmp) / "scoring.json"
            client.write_scoring_telemetry(path, publish_success=True, run_timestamp="ts")
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], 1)
        self.assertIn("aic", payload["pool"]["sources"])


EN = {"id": "http://vocab.getty.edu/aat/300388277"}
NL = {"id": "http://vocab.getty.edu/aat/300388256"}


def rijks_object(license_uri="https://creativecommons.org/publicdomain/mark/1.0/", artist="Rembrandt van Rijn (mentioned on object)"):
    """Canlı id.rijksmuseum.nl yanıtının (Linked Art) küçültülmüş hali."""
    return {
        "id": "https://id.rijksmuseum.nl/200107928",
        "type": "HumanMadeObject",
        "identified_by": [
            {"type": "Name", "content": "De Nachtwacht", "language": [NL]},
            {"type": "Name", "content": "The Night Watch", "language": [EN]},
            {"type": "Identifier", "content": "SK-C-5"},
        ],
        "produced_by": {
            "type": "Production",
            "referred_to_by": [{"type": "LinguisticObject", "content": artist, "language": [EN]}],
            "part": [{"referred_to_by": [{"content": "painter: Rembrandt van Rijn, Amsterdam", "language": [EN]}]}],
            "timespan": {"identified_by": [{"type": "Name", "content": "1642", "language": [EN]}]},
        },
        "referred_to_by": [
            {"content": "olieverf op doek", "language": [NL],
             "classified_as": [{"id": "http://vocab.getty.edu/aat/300435429"}]},
            {"content": "oil on canvas", "language": [EN],
             "classified_as": [{"id": "http://vocab.getty.edu/aat/300435429"}]},
            {"content": "height 379.5 cm x width 453.5 cm", "language": [EN],
             "classified_as": [{"id": "http://vocab.getty.edu/aat/300435430"}]},
        ],
        "current_location": {"type": "Place"},
        "member_of": [{"id": "https://id.rijksmuseum.nl/260213"}, {"id": "https://id.rijksmuseum.nl/260239"}],
        "subject_of": [
            {"digitally_carried_by": [{
                "type": "DigitalObject",
                "access_point": [{"id": "https://iiif.micr.io/PJEZO/full/max/0/default.jpg"}],
                "referred_to_by": [{"_label": "Public Domain", "content": license_uri}],
            }]},
            {"digitally_carried_by": [{
                "format": "text/html",
                "access_point": [{"id": "https://www.rijksmuseum.nl/nl/collectie/object/SK-C-5--abc"}],
            }]},
        ],
    }


class TestRijksmuseumSource(unittest.TestCase):

    def setUp(self):
        self.client = build_client()
        self.rijks = self.client._sources["rijksmuseum"]
        # Bu sınıf arama yolunu test eder; highlight havuzu TestRijksmuseumHighlightPool'da.
        self.rijks._top1000_records = []

    def _serve(self, obj, ids=("200107928",)):
        search = FakeResponse({"orderedItems": [
            {"id": f"https://id.rijksmuseum.nl/{oid}", "type": "HumanMadeObject"} for oid in ids
        ]})
        self.rijks.session.get = Mock(side_effect=[search, FakeResponse(obj)])

    def test_normalizes_linked_art_object(self):
        self._serve(rijks_object())
        artwork = self.rijks.fetch_artwork(set(), "Painting")
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.museum, "rijksmuseum")
        self.assertEqual(artwork.id, "200107928")
        self.assertEqual(artwork.title, "The Night Watch")
        self.assertEqual(artwork.artist, "Rembrandt van Rijn")
        self.assertEqual(artwork.date, "1642")
        self.assertEqual(artwork.raw_medium, "oil on canvas")
        self.assertEqual(artwork.medium_type, "Painting")
        self.assertEqual(artwork.image_url, "https://iiif.micr.io/PJEZO/full/2000,/0/default.jpg")
        self.assertEqual(
            artwork.original_source_url,
            "https://www.rijksmuseum.nl/en/collection/object/SK-C-5--abc",
        )
        self.assertTrue(artwork.is_publishable)
        search_params = self.rijks.session.get.call_args_list[0].kwargs["params"]
        self.assertEqual(search_params["type"], "painting")
        self.assertRegex(search_params["creationDate"], r"^1[5-8]\d\*$")

    def test_sculpture_search_uses_century_prefix(self):
        # Heykel havuzu on yıl filtresinde 0-1 sonuca düşüyordu; yüzyıl öneki kullanılır.
        self.rijks.session.get = Mock(return_value=FakeResponse({"orderedItems": []}))
        self.rijks.fetch_artwork(set(), "Sculpture")
        search_params = self.rijks.session.get.call_args_list[0].kwargs["params"]
        self.assertEqual(search_params["type"], "sculpture")
        self.assertRegex(search_params["creationDate"], r"^1[5-8]\*$")

    def test_image_without_public_domain_license_is_rejected(self):
        self._serve(rijks_object(license_uri="https://www.rijksmuseum.nl/en/copyright"))
        self.assertIsNone(self.rijks.fetch_artwork(set(), "Painting"))
        self.assertEqual(self.rijks.last_fetch_stats["rejected_rights"], 1)
        self.assertEqual(self.rijks.last_fetch_health.status.value, "success")

    def test_already_posted_ids_are_not_fetched(self):
        search = FakeResponse({"orderedItems": [{"id": "https://id.rijksmuseum.nl/200107928"}]})
        self.rijks.session.get = Mock(side_effect=[search])
        self.assertIsNone(self.rijks.fetch_artwork({"200107928"}, "Painting"))
        self.assertEqual(self.rijks.session.get.call_count, 1)
        self.assertEqual(self.rijks.last_fetch_stats["duplicates"], 1)

    def test_without_highlight_set_master_painting_stays_below_threshold(self):
        """Top 100/1000 üyeliği highlight sinyalidir; olmadan bu eser 80'in altında kalır."""
        obj = rijks_object()
        obj["member_of"] = [{"id": "https://id.rijksmuseum.nl/260239"}]
        self._serve(obj)
        self.assertIsNone(self.rijks.fetch_artwork(set(), "Painting"))
        self.assertEqual(self.rijks.last_fetch_stats["rejected_quality"], 1)

    def test_list_shaped_timespan_uses_first_entry(self):
        """Regresyon (üretim 2026-12-11): çok yapımcılı eserlerde timespan listedir."""
        obj = rijks_object()
        obj["produced_by"]["timespan"] = [
            {"identified_by": [{"type": "Name", "content": "1751 - 1807", "language": [EN]}]},
            {"identified_by": [{"type": "Name", "content": "1788 - 1835", "language": [EN]}]},
        ]
        self._serve(obj)
        artwork = self.rijks.fetch_artwork(set(), "Painting")
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.date, "1751 - 1807")
        self.assertEqual(self.rijks.last_fetch_health.status.value, "success")

    def test_malformed_object_is_skipped_not_a_source_failure(self):
        bad = rijks_object()
        bad["produced_by"] = "unexpected"
        bad["identified_by"] = 42
        search = FakeResponse({"orderedItems": [
            {"id": "https://id.rijksmuseum.nl/1"}, {"id": "https://id.rijksmuseum.nl/2"},
        ]})
        self.rijks.session.get = Mock(side_effect=[search, FakeResponse(bad), FakeResponse(rijks_object())])
        with patch("artfolio.sources.rijksmuseum.random.shuffle"):
            artwork = self.rijks.fetch_artwork(set(), "Painting")
        self.assertIsNotNone(artwork)
        self.assertEqual(self.rijks.last_fetch_stats["rejected_other"], 1)
        self.assertEqual(self.rijks.last_fetch_health.status.value, "success")

    def test_retired_legacy_api_key_is_gone(self):
        """Eski anahtarlı API 410 döner; yapılandırmada ölü anahtar tutulmaz."""
        self.assertFalse(hasattr(config, "RIJKSMUSEUM_API_KEY"))


class TestRijksmuseumHighlightPool(unittest.TestCase):

    PD, PAINTING, SCULPTURE = "260239", "261208", "26126"

    def setUp(self):
        self.client = build_client()
        self.rijks = self.client._sources["rijksmuseum"]
        self.rijks._top1000_records = [
            {"id": "200107928", "sets": ["260214", self.PD, self.PAINTING]},
            {"id": "111", "sets": ["260214", self.PAINTING]},             # kamu malı işareti yok
            {"id": "222", "sets": ["260214", self.PD, self.SCULPTURE]},   # başka tür
            {"id": "333", "sets": ["260214", self.PD, self.PAINTING]},    # daha önce yayınlandı
        ]

    def test_candidates_filtered_by_medium_public_domain_and_history(self):
        self.assertEqual(self.rijks._highlight_candidates("painting", {"333"}), ["200107928"])
        self.assertEqual(self.rijks._highlight_candidates("sculpture", set()), ["222"])
        self.assertEqual(self.rijks._highlight_candidates("unknown", set()), [])

    def test_highlight_pool_is_tried_before_search(self):
        self.rijks.session.get = Mock(return_value=FakeResponse(rijks_object()))
        artwork = self.rijks.fetch_artwork({"333"}, "Painting")
        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.id, "200107928")
        self.assertGreaterEqual(artwork.score, config.MINIMUM_QUALITY_SCORE)
        urls = [c.args[0] for c in self.rijks.session.get.call_args_list]
        self.assertEqual(urls, ["https://id.rijksmuseum.nl/200107928"])
        self.assertEqual(self.rijks.last_fetch_health.status.value, "success")

    def test_rights_still_checked_per_object_then_falls_back_to_search(self):
        # Anlık görüntüdeki kamu malı işareti hak kararı değildir.
        unlicensed = rijks_object(license_uri="https://www.rijksmuseum.nl/en/copyright")
        empty_search = FakeResponse({"orderedItems": []})
        self.rijks.session.get = Mock(side_effect=[FakeResponse(unlicensed), empty_search])
        self.assertIsNone(self.rijks.fetch_artwork({"333"}, "Painting"))
        self.assertEqual(self.rijks.last_fetch_stats["rejected_rights"], 1)
        urls = [c.args[0] for c in self.rijks.session.get.call_args_list]
        self.assertEqual(urls[1], self.rijks.SEARCH_URL)

    def test_missing_or_corrupt_snapshot_yields_empty_pool(self):
        from artfolio.sources.rijksmuseum import load_top1000_snapshot
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "none.json"
            corrupt = Path(tmp) / "bad.json"
            corrupt.write_text("{not json", encoding="utf-8")
            wrong_shape = Path(tmp) / "shape.json"
            wrong_shape.write_text('{"records": {"id": "1"}}', encoding="utf-8")
            for path in (missing, corrupt, wrong_shape):
                with self.assertLogs("artfolio_bot.museum_api", level="WARNING"):
                    self.assertEqual(load_top1000_snapshot(path), [])

    def test_committed_snapshot_is_valid(self):
        from artfolio.sources.rijksmuseum import MEDIUM_SETS, load_top1000_snapshot
        records = load_top1000_snapshot()
        self.assertGreater(len(records), 500)
        public = [r for r in records if self.PD in r["sets"]]
        for medium in ("painting", "sculpture"):
            self.assertTrue(any(MEDIUM_SETS[medium] in r["sets"] for r in public), medium)


if __name__ == "__main__":
    unittest.main()
