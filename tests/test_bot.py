"""
test_bot.py - 80/100 Kalite Puanlama Sistemi, Müze API'leri ve Formatlama Testleri
"""

import unittest
from unittest.mock import Mock, patch

import requests

from artfolio.curation import MuseumAPIClient
from artfolio.domain import Artwork
from artfolio.scoring import ArtworkScorer
from artfolio.sources.aic import build_aic_iiif_image_url
from tumblr_poster import (
    TumblrPoster,
    artist_internal_tag,
    century_tag,
    format_attribution,
    generate_public_tags,
    normalize_artist_name,
    normalize_dimensions,
    normalize_medium_display,
    safe_source_url,
)
import config
from tests._mock_tumblr_credentials import apply_mock_tumblr_credentials
from http_requests import JSON_REQUEST_HEADERS, MAX_TRANSIENT_HTTP_ATTEMPTS


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class TestTumblrBot(unittest.TestCase):

    def setUp(self):
        self.museum_client = MuseumAPIClient()
        apply_mock_tumblr_credentials(config)

    def test_scoring_system_rules(self):
        """Puanlama sisteminin 80/100 üretim eşiğini doğru uyguladığını test eder."""
        # 1. Başyapıt Resim (Mona Lisa - Da Vinci): 80+ almalı
        score_master, reason_master = ArtworkScorer.calculate_score(
            title="Mona Lisa",
            artist="Leonardo da Vinci",
            date_str="1503",
            raw_medium="Oil on poplar panel",
            classification="Paintings",
            object_name="Painting",
            image_url="https://example.com/highres_monalisa.jpg",
            is_highlight=True,
            has_additional_images=True,
            on_view=True
        )
        print(f"\n[Test Master Painting] {reason_master}")
        self.assertGreaterEqual(score_master, 80)

        # 2. Ünlü Mermer Heykel (Michelangelo David veya Rodin): 80+ almalı
        score_sculpture, reason_sculpture = ArtworkScorer.calculate_score(
            title="The Thinker",
            artist="Auguste Rodin",
            date_str="1904",
            raw_medium="Bronze",
            classification="Sculpture",
            object_name="Sculpture",
            image_url="https://example.com/the_thinker.jpg",
            is_highlight=True,
            has_additional_images=True,
            on_view=True
        )
        print(f"[Test Master Sculpture] {reason_sculpture}")
        self.assertGreaterEqual(score_sculpture, 80)

        # 3. Düşük Kalite / Fragman / Önemsiz Parça: 80'in altında kalmalı ve elenmeli
        score_fragment, reason_fragment = ArtworkScorer.calculate_score(
            title="Fragment of a jar rim",
            artist="Unknown Artist",
            date_str="Unknown Date",
            raw_medium="Terracotta fragment",
            classification="Ceramics",
            object_name="Vessel fragment",
            image_url="https://example.com/fragment.jpg",
            is_highlight=False,
            has_additional_images=False,
            on_view=False
        )
        print(f"[Test Low Quality Fragment] {reason_fragment}")
        self.assertLess(score_fragment, 80)

    def test_met_api_fetch_with_score(self):
        """The Met fixture'ından geçerli ve yeterli puanlı eser seçilir."""
        self.museum_client.session.get = Mock(side_effect=[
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
            }),
        ])

        artwork = self.museum_client.fetch_met_artwork(posted_ids=set())

        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.museum, "met")
        self.assertGreaterEqual(artwork.score, 80)
        self.assertTrue(artwork.image_url.startswith("http"))

    def test_aic_api_fetch_with_score(self):
        """AIC fixture'ından geçerli ve yeterli puanlı eser seçilir."""
        self.museum_client.session.post = Mock(return_value=FakeResponse({
            "data": [{
                "id": 456,
                "title": "The Test Painting",
                "artist_display": "Leonardo da Vinci",
                "date_display": "1503",
                "image_id": "test-image",
                "artwork_type_title": "Painting",
                "medium_display": "Oil on canvas",
                "classification_title": "Paintings",
                "is_public_domain": True,
                "is_boosted": True,
                "is_on_view": True,
                "style_title": "Renaissance",
            }],
            "config": {"iiif_url": "https://images.example/iiif/2"},
        }))

        artwork = self.museum_client.fetch_aic_artwork(posted_ids=set())

        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.museum, "aic")
        self.assertGreaterEqual(artwork.score, 80)
        self.assertEqual(
            artwork.image_url,
            "https://images.example/iiif/2/test-image/full/1686,/0/default.jpg",
        )

    def test_aic_unknown_or_nonpublic_artwork_uses_standard_iiif_size(self):
        self.museum_client.session.post = Mock(return_value=FakeResponse({
            "config": {"iiif_url": "https://images.example/iiif/2"},
            "data": [{
                "id": 457, "title": "The Test Painting", "artist_display": "Leonardo da Vinci",
                "date_display": "1503", "image_id": "nonpublic-image", "artwork_type_title": "Painting",
                "medium_display": "Oil on canvas", "classification_title": "Paintings",
                "is_public_domain": False, "is_boosted": True, "is_on_view": True,
            }],
        }))

        artwork = self.museum_client.fetch_aic_artwork(posted_ids=set())

        self.assertEqual(
            artwork.image_url,
            "https://images.example/iiif/2/nonpublic-image/full/843,/0/default.jpg",
        )
        self.assertEqual(
            build_aic_iiif_image_url("unknown-image", "https://images.example/iiif/2", None),
            "https://images.example/iiif/2/unknown-image/full/843,/0/default.jpg",
        )

    def test_aic_metadata_request_retries_transient_403_with_json_headers(self):
        blocked = Mock(status_code=403)
        success = FakeResponse({
            "data": [{
                "id": 456, "title": "The Test Painting", "artist_display": "Leonardo da Vinci",
                "date_display": "1503", "image_id": "test-image", "artwork_type_title": "Painting",
                "medium_display": "Oil on canvas", "classification_title": "Paintings",
                "is_boosted": True, "is_on_view": True,
            }]
        })
        self.museum_client.session.post = Mock(side_effect=[blocked, success])

        with patch("http_requests.time.sleep") as sleep, \
                patch("random.shuffle", side_effect=lambda values: None):
            artwork = self.museum_client.fetch_aic_artwork(set())

        self.assertIsNotNone(artwork)
        self.assertEqual(self.museum_client.session.post.call_count, 2)
        self.assertEqual(self.museum_client.session.post.call_args.kwargs["headers"], JSON_REQUEST_HEADERS)
        sleep.assert_called_once()

    def test_aic_metadata_persistent_403_fails_cleanly_after_bounded_retries(self):
        blocked_responses = [Mock(status_code=403) for _ in range(MAX_TRANSIENT_HTTP_ATTEMPTS)]
        self.museum_client.session.post = Mock(side_effect=blocked_responses)

        with patch("http_requests.time.sleep") as sleep:
            artwork = self.museum_client.fetch_aic_artwork(set())

        self.assertIsNone(artwork)
        self.assertEqual(self.museum_client.session.post.call_count, MAX_TRANSIENT_HTTP_ATTEMPTS)
        self.assertEqual(sleep.call_count, MAX_TRANSIENT_HTTP_ATTEMPTS - 1)

    def test_aic_disabled_is_excluded_without_consuming_an_attempt(self):
        calls = []

        def make_fetcher(source, result=None):
            def fetch(posted_ids, target_medium):
                calls.append(source)
                self.museum_client.last_fetch_stats = {
                    "source": source, "candidates": 0, "duplicates": 0,
                    "rejected_image": 0, "rejected_quality": 0,
                    "rejected_other": 0, "eligible": int(result is not None),
                }
                return result
            return fetch

        harvard_artwork = Artwork(
            museum="harvard", id="harvard-1", title="Eligible", artist="Artist",
            artist_bio="Artist", date="1900", image_url="https://example.com/image.jpg",
            original_source_url="https://example.com/artwork", museum_name="Harvard",
            location_info="Gallery", dimensions="", medium_type="Painting",
            raw_medium="Oil on canvas", score=80,
            is_public_domain=True,
        )
        self.museum_client.fetch_met_artwork = make_fetcher("met")
        self.museum_client.fetch_aic_artwork = Mock()
        self.museum_client.fetch_cma_artwork = make_fetcher("cma")
        self.museum_client.fetch_smk_artwork = make_fetcher("smk")
        self.museum_client.fetch_rijksmuseum_artwork = make_fetcher("rijksmuseum")
        self.museum_client.fetch_mia_artwork = make_fetcher("mia")
        self.museum_client.fetch_nga_artwork = make_fetcher("nga")
        self.museum_client.fetch_harvard_artwork = make_fetcher("harvard", harvard_artwork)

        with patch("artfolio.sources.aic.AIC_PUBLISHING_ENABLED", False), \
                patch("random.shuffle", side_effect=lambda values: None), \
                patch("artfolio.curation.museum_client.logger") as mock_logger:
            artwork = self.museum_client.get_random_artwork({"aic": ["already-posted"]})
            repeated_artwork = self.museum_client.get_random_artwork({"aic": ["already-posted"]})

        self.assertEqual(artwork.id, "harvard-1")
        self.assertEqual(repeated_artwork.id, "harvard-1")
        self.assertEqual(calls, ["met", "cma", "smk", "rijksmuseum", "mia", "nga", "harvard"] * 2)
        self.museum_client.fetch_aic_artwork.assert_not_called()
        self.assertNotIn("aic", self.museum_client.scoring_telemetry.sources)
        self.assertNotIn("aic", self.museum_client.pool_telemetry.sources)
        disabled_logs = [
            call for call in mock_logger.info.call_args_list
            if call.args == ("source=aic publishing_disabled reason=iiif_cloudflare_403",)
        ]
        self.assertEqual(len(disabled_logs), 1)

    def test_aic_publishing_flag_restores_existing_source_order(self):
        calls = []

        def make_fetcher(source, result=None):
            def fetch(posted_ids, target_medium):
                calls.append(source)
                self.museum_client.last_fetch_stats = {
                    "source": source, "candidates": 0, "duplicates": 0,
                    "rejected_image": 0, "rejected_quality": 0,
                    "rejected_other": 0, "eligible": int(result is not None),
                }
                return result
            return fetch

        aic_artwork = Artwork(
            museum="aic", id="aic-1", title="Eligible", artist="Artist",
            artist_bio="Artist", date="1900", image_url="https://example.com/image.jpg",
            original_source_url="https://example.com/artwork", museum_name="AIC",
            location_info="Gallery", dimensions="", medium_type="Painting",
            raw_medium="Oil on canvas", score=80,
            is_public_domain=True,
        )
        self.museum_client.fetch_met_artwork = make_fetcher("met")
        self.museum_client.fetch_aic_artwork = make_fetcher("aic", aic_artwork)
        self.museum_client.fetch_cma_artwork = Mock()
        self.museum_client.fetch_smk_artwork = Mock()
        self.museum_client.fetch_mia_artwork = Mock()
        self.museum_client.fetch_nga_artwork = Mock()
        self.museum_client.fetch_harvard_artwork = Mock()

        with patch("artfolio.sources.aic.AIC_PUBLISHING_ENABLED", True), \
                patch("random.shuffle", side_effect=lambda values: None):
            artwork = self.museum_client.get_random_artwork({})

        self.assertEqual(artwork.id, "aic-1")
        self.assertEqual(calls, ["met", "aic"])
        self.assertEqual(self.museum_client.scoring_telemetry.sources["aic"]["attempts"], 1)

    def test_cma_api_fetch_with_score(self):
        """CMA fixture'ından geçerli ve yeterli puanlı eser seçilir."""
        self.museum_client.session.get = Mock(return_value=FakeResponse({
            "data": [{
                "id": 789,
                "title": "The Test Sculpture",
                "creators": [{"description": "Auguste Rodin (French, 1840-1917)"}],
                "creation_date": "1904",
                "technique": "Bronze",
                "type": "Sculpture",
                "department": "Sculpture",
                "culture": ["French"],
                "images": {"web": {"url": "https://example.com/thinker.jpg"}},
                "current_location": "Gallery 1",
                "share_license_status": "CC0",
                "url": "https://www.clevelandart.org/art/collection/789",
            }]
        }))

        artwork = self.museum_client.fetch_cma_artwork(posted_ids=set())

        self.assertIsNotNone(artwork)
        self.assertEqual(artwork.museum, "cma")
        self.assertGreaterEqual(artwork.score, 80)
        self.assertTrue(artwork.image_url.startswith("http"))

    def test_api_network_error_is_not_success(self):
        """Ağ hatası, sessizce başarılı kabul edilmemelidir (retry tükenince de None)."""
        self.museum_client.session.get = Mock(side_effect=requests.ConnectionError("offline"))

        with patch("http_requests.time.sleep"):
            artwork = self.museum_client.fetch_met_artwork(posted_ids=set())

        self.assertIsNone(artwork)
        self.assertEqual(self.museum_client.session.get.call_count, MAX_TRANSIENT_HTTP_ATTEMPTS)

    def test_api_invalid_response_is_not_success(self):
        """Geçersiz API cevabı, sessizce başarılı kabul edilmemelidir."""
        self.museum_client.session.post = Mock(return_value=FakeResponse([]))

        artwork = self.museum_client.fetch_aic_artwork(posted_ids=set())

        self.assertIsNone(artwork)

    def test_multi_medium_tag_generation(self):
        """Farklı türler (Heykel, Çizim, Resim, Obje) için etiketlerin tam 5 adet olduğunu test eder."""
        poster = TumblrPoster()

        # Heykel Testi
        sculpture = Artwork(
            museum="met", id="1", title="Bust of Zeus", artist="Unknown Greek Master",
            artist_bio="Unknown Greek Master", date="4th Century BC", image_url="https://example.com/zeus.jpg",
            original_source_url="https://example.com/zeus", location_info="Gallery 1", dimensions="Unknown dimensions",
            museum_name="The Met", medium_type="Sculpture", raw_medium="Stone",
            score=90, style_or_era="Classical Antiquity"
        )
        sculpture_tags = poster.generate_tags(sculpture)
        self.assertEqual(len(sculpture_tags), 5)
        self.assertIn("sculpture", sculpture_tags)
        self.assertNotIn("unknown greek master", sculpture_tags)
        print(f"\n[Heykel Etiketleri (5 adet)]: {sculpture_tags}")

        # Çizim Testi
        drawing = Artwork(
            museum="aic", id="2", title="Study of Hands", artist="Leonardo da Vinci",
            artist_bio="Leonardo da Vinci", date="1490", image_url="https://example.com/hands.jpg",
            original_source_url="https://example.com/hands", location_info="Gallery 2", dimensions="Unknown dimensions",
            museum_name="AIC", medium_type="Drawing", raw_medium="Ink and silverpoint on paper",
            score=95, style_or_era="Renaissance"
        )
        drawing_tags = poster.generate_tags(drawing)
        self.assertEqual(len(drawing_tags), 5)
        self.assertIn("drawing", drawing_tags)
        print(f"[Çizim Etiketleri (5 adet)]: {drawing_tags}")

    def test_caption_escapes_dynamic_values_without_escaping_markup(self):
        """Dinamik caption alanları escape edilir, bot HTML'i korunur."""
        poster = TumblrPoster()
        artwork = Artwork(
            museum="met", id="3", title='A & <Title> "One"', artist="A & <Artist>",
            artist_bio='A & <Artist> "One"', date="18<20 & 'era'",
            image_url="https://example.com/image.jpg", original_source_url="https://example.com/source",
            museum_name="The Met", location_info="Gallery", dimensions='10" & <20',
            medium_type="Painting & Art", raw_medium="Oil <on> canvas", score=90,
            style_or_era="Renaissance"
        )

        caption = poster.format_caption(artwork)

        self.assertIn("<p><b>Title:</b> A &amp; &lt;Title&gt; &quot;One&quot;</p>", caption)
        self.assertIn("<p><b>Artist:</b> A &amp; &lt;Artist&gt; &quot;One&quot;</p>", caption)
        self.assertIn("<p><b>Date:</b> 18&lt;20 &amp; &#x27;era&#x27;</p>", caption)
        self.assertIn('<p><b>Dimensions:</b> 10&quot; &amp; &lt;20</p>', caption)
        self.assertIn("<p><b>Type:</b> Painting &amp; Art (Oil &lt;on&gt; canvas)</p>", caption)
        self.assertIn("<br><p>More from this artist: <a href=", caption)

    def test_artist_name_normalization_is_conservative(self):
        self.assertEqual(normalize_artist_name("Christoffersen, Frede"), "Frede Christoffersen")
        self.assertEqual(normalize_artist_name("Frede Christoffersen"), "Frede Christoffersen")
        self.assertEqual(normalize_artist_name("Workshop of, Frede"), "Workshop of, Frede")
        self.assertEqual(normalize_artist_name("Anonymous, Unknown"), "Anonymous, Unknown")
        self.assertEqual(normalize_artist_name("After, Frede"), "After, Frede")
        self.assertEqual(normalize_artist_name("Artist Name (French, 1900-1980)"), "Artist Name (French, 1900-1980)")

    def test_dimension_normalization_is_metric_and_explicit_only(self):
        self.assertEqual(normalize_dimensions("31 centimeter"), "31 cm")
        self.assertEqual(normalize_dimensions("31 centimeters"), "31 cm")
        self.assertEqual(normalize_dimensions("31 centimetres"), "31 cm")
        self.assertEqual(normalize_dimensions("24.5 centimeter"), "24.5 cm")
        self.assertEqual(normalize_dimensions("24.5 centimeters x 31 centimeters"), "24.5 × 31 cm")
        self.assertEqual(normalize_dimensions("10 millimeters"), "10 mm")
        self.assertEqual(normalize_dimensions("1.2 meters"), "1.2 m")
        self.assertEqual(normalize_dimensions("12 inches"), "12 in")
        self.assertEqual(normalize_dimensions("12 in x 20 in"), "12 in x 20 in")
        self.assertEqual(normalize_dimensions("H. 31 centimeters; W. 20 centimeters"), "H. 31 cm; W. 20 cm")
        self.assertEqual(
            normalize_dimensions("Overall: 31 × 42 cm; framed: 50 × 61 cm"),
            "Overall: 31 × 42 cm; framed: 50 × 61 cm",
        )

    def test_medium_display_preserves_unmapped_source_text(self):
        self.assertEqual(normalize_medium_display("Painting", "Oil on canvas"), "Painting (Oil on canvas)")
        self.assertEqual(normalize_medium_display("Painting", "Olie på lærred"), "Painting (Olie på lærred)")
        self.assertEqual(normalize_medium_display("Painting", "Painting"), "Painting")

    def test_source_url_and_artist_tag_use_original_values(self):
        poster = TumblrPoster()
        poster.client.create_photo = Mock(return_value={"id": "post-1"})
        artwork = Artwork(
            museum="met", id="4", title="Christoffersen, Frede", artist="Christoffersen, Frede",
            artist_bio="Christoffersen, Frede", date="1900", image_url="https://example.com/image.jpg",
            original_source_url="https://museum.example/art/4", museum_name="The Met", location_info="Gallery",
            dimensions="31 centimeter", medium_type="Painting", raw_medium="Oil on canvas", score=90,
            is_public_domain=True,
        )

        self.assertTrue(poster.post_artwork(artwork).success)
        kwargs = poster.client.create_photo.call_args.kwargs
        self.assertEqual(kwargs["link"], "https://museum.example/art/4")
        self.assertIn('/tagged/my:christoffersenfrede', kwargs["caption"])
        self.assertIn("Frede Christoffersen", kwargs["caption"])
        self.assertIn("31 cm", kwargs["caption"])

    def test_safe_source_url_accepts_only_absolute_http_links(self):
        self.assertEqual(safe_source_url(" https://museum.example/a?b=1&c=2 "), "https://museum.example/a?b=1&c=2")
        self.assertEqual(safe_source_url("http://museum.example/a"), "http://museum.example/a")
        for bad in ("", None, "javascript:alert(1)", "JavaScript:alert(1)", "data:text/html,x",
                    "/relative/path", "museum.example/a", "https://", "https://exa mple.com/a",
                    "https://example.com/a\nb", "ftp://example.com/a"):
            self.assertEqual(safe_source_url(bad), "", bad)

    def test_post_link_drops_unsafe_source_url(self):
        poster = TumblrPoster()
        poster.client.create_photo = Mock(return_value={"id": "post-1"})
        artwork = Artwork(
            museum="met", id="5", title="T", artist="A", artist_bio="A", date="1900",
            image_url="https://example.com/image.jpg", original_source_url="javascript:alert(1)",
            museum_name="The Met", location_info="", dimensions="", medium_type="Painting",
            raw_medium="Oil on canvas", score=90, is_public_domain=True,
        )

        self.assertTrue(poster.post_artwork(artwork).success)
        kwargs = poster.client.create_photo.call_args.kwargs
        self.assertNotIn("link", kwargs)
        self.assertNotIn("javascript:", kwargs["caption"])

    def test_caption_places_attribution_before_artist_navigation(self):
        poster = TumblrPoster()
        artwork = Artwork(
            museum="rijksmuseum", id="6", title="T", artist="Rembrandt", artist_bio="", date="1642",
            image_url="https://example.com/image.jpg", original_source_url="javascript:alert(1)",
            museum_name=" Rijksmuseum, Amsterdam ", location_info="", dimensions="",
            medium_type="Painting", raw_medium="", score=90, license_name=" CC0 1.0 ",
        )
        with patch("tumblr_poster.format_attribution", return_value="<p>CREDIT</p>") as fmt:
            caption = poster.format_caption(artwork)

        fmt.assert_called_once_with("Rijksmuseum, Amsterdam", "", "CC0 1.0")
        self.assertLess(caption.index("<p>CREDIT</p>"), caption.index("More from this artist"))

    def test_attribution_is_empty_without_museum_or_url(self):
        self.assertEqual(format_attribution("", "", ""), "")
        self.assertEqual(format_attribution("", "", "CC0"), "")

    def test_attribution_credits_museum_and_escapes_values(self):
        """Hedef test: format_attribution yazılınca geçmeli."""
        html = format_attribution('A & <B> Museum', "https://museum.example/a?b=1&c=2", "CC0")

        self.assertIn("A &amp; &lt;B&gt; Museum", html)
        self.assertNotIn("<B>", html)
        self.assertIn('href="https://museum.example/a?b=1&amp;c=2"', html)

    def test_caption_omits_empty_display_labels(self):
        poster = TumblrPoster()
        artwork = Artwork(
            museum="met", id="7", title="", artist="", artist_bio=None, date=" ",
            image_url="https://example.com/image.jpg", original_source_url="",
            museum_name="", location_info="", dimensions=" ", medium_type=None,
            raw_medium="", score=90,
        )

        caption = poster.format_caption(artwork)

        self.assertEqual(caption, "")
        self.assertNotIn("Title:", caption)
        self.assertNotIn("Artist:", caption)
        self.assertNotIn("Date:", caption)
        self.assertNotIn("Dimensions:", caption)
        self.assertNotIn("Type:", caption)

    def test_tag_generation_is_deterministic_and_metadata_backed(self):
        artwork = Artwork(
            museum="smk", id="5", title="A & Portrait", artist="Christoffersen, Frede",
            artist_bio="Christoffersen, Frede", date="1966", image_url="https://example.com/image.jpg",
            original_source_url="https://museum.example/art/5", museum_name="SMK", location_info="Gallery",
            dimensions="31 centimeter", medium_type="Painting", raw_medium="Oil on canvas", score=90,
            style_or_era="Danish Art",
        )

        first = TumblrPoster().generate_tags(artwork)
        second = TumblrPoster().generate_tags(artwork)

        self.assertEqual(first, second)
        self.assertEqual(len(first), 5)
        self.assertIn("frede christoffersen", first)
        self.assertIn("painting", first)
        self.assertIn("oil painting", first)
        self.assertNotIn("20th century art", first)  # metadata priority and five-tag cap
        self.assertEqual(len({tag.casefold() for tag in first}), len(first))

    def test_internal_artist_tag_preserves_legacy_raw_slug(self):
        self.assertEqual(artist_internal_tag("Christoffersen, Frede"), "christoffersenfrede")
        self.assertEqual(artist_internal_tag("Frede Christoffersen"), "fredechristoffersen")
        self.assertEqual(artist_internal_tag("Leonardo da Vinci"), "leonardodavinci")

    def test_attribution_internal_slugs_are_not_reordered(self):
        expected = {
            "Workshop of ...": "workshopof",
            "Attributed to ...": "attributedto",
            "Circle of ...": "circleof",
            "School of ...": "schoolof",
            "After ...": "after",
            "Follower of ...": "followerof",
            "Anonymous": "anonymous",
            "Unknown": "unknown",
        }
        for artist, slug in expected.items():
            with self.subTest(artist=artist):
                self.assertEqual(artist_internal_tag(artist), slug)

    def test_empty_metadata_does_not_create_empty_tags(self):
        artwork = Artwork(
            museum="met", id="6", title="Untitled", artist="Unknown Artist",
            artist_bio=None, date="Unknown Date", image_url="https://example.com/image.jpg",
            original_source_url="", museum_name="The Met", location_info="", dimensions=None,
            medium_type=None, raw_medium=None, score=60,
        )

        tags = generate_public_tags(artwork)

        self.assertTrue(tags)
        self.assertLessEqual(len(tags), 5)
        self.assertTrue(all(tag.strip() for tag in tags))
        self.assertNotIn("none", tags)
        self.assertNotIn("unknown", tags)

    def test_century_tag_only_accepts_simple_years(self):
        self.assertEqual(century_tag("1966"), "20th century art")
        self.assertEqual(century_tag("1889"), "19th century art")
        self.assertEqual(century_tag("ca. 1889"), "")
        self.assertEqual(century_tag("1889-1890"), "")
        self.assertEqual(century_tag("1889 BCE"), "")


if __name__ == "__main__":
    unittest.main()
