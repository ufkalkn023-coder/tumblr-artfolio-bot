import unittest

import config
from artfolio.scoring.source_fairness import (
    MAX_SCORE,
    SOURCE_UNSUPPORTED_SIGNALS,
    fair_score,
    unavailable_points,
)


class TestSourceFairness(unittest.TestCase):

    def test_unavailable_points_per_source(self):
        self.assertEqual(unavailable_points("cma"), 0)
        self.assertEqual(unavailable_points("met"), 5)
        self.assertEqual(unavailable_points("smk"), 25)
        self.assertEqual(unavailable_points("rijksmuseum"), 5)
        self.assertEqual(unavailable_points("not-a-source"), 0)

    def test_full_signal_sources_are_unchanged(self):
        for raw in (0, 20, 55, 79, 80, 100):
            self.assertEqual(fair_score(raw, "cma"), raw)
            self.assertEqual(fair_score(raw, "aic"), raw)

    def test_scores_stay_in_range_and_monotonic(self):
        for source in SOURCE_UNSUPPORTED_SIGNALS:
            ceiling = MAX_SCORE - unavailable_points(source)
            previous = -1
            for raw in range(0, ceiling + 1):
                adjusted = fair_score(raw, source)
                self.assertGreaterEqual(adjusted, 0)
                self.assertLessEqual(adjusted, MAX_SCORE)
                self.assertGreaterEqual(adjusted, previous, f"{source} raw={raw}")
                previous = adjusted

    def test_hard_rejections_stay_below_threshold(self):
        # Fragment reddi (20) ve eksik görsel (0) hiçbir kaynakta eşiği geçemez.
        for source in SOURCE_UNSUPPORTED_SIGNALS:
            self.assertLess(fair_score(20, source), config.MINIMUM_QUALITY_SCORE)
            self.assertLess(fair_score(0, source), config.MINIMUM_QUALITY_SCORE)

    def test_source_ceiling_maps_to_full_score(self):
        for source in SOURCE_UNSUPPORTED_SIGNALS:
            ceiling = MAX_SCORE - unavailable_points(source)
            self.assertEqual(fair_score(ceiling, source), MAX_SCORE, source)

    def test_strong_smk_work_can_reach_threshold(self):
        # SMK: bilinen sanatçı (+15), yağlı boya (+20), görsel (+20), tam
        # metadata (+5) = 60; sergide ise +5 = 65. Tavan 75 iken eşik (80)
        # ulaşılamazdı.
        self.assertGreaterEqual(fair_score(65, "smk"), config.MINIMUM_QUALITY_SCORE)
        self.assertGreaterEqual(fair_score(60, "smk"), config.MINIMUM_QUALITY_SCORE)
        # Anonim yağlı boya (20 + 20 + 5 = 45) eşiğin altında kalır.
        self.assertLess(fair_score(45, "smk"), config.MINIMUM_QUALITY_SCORE)


if __name__ == "__main__":
    unittest.main()
