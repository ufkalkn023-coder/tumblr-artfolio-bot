"""Kaynaklar arası puan adaleti.

ArtworkScorer bazı puanları sağlayıcının verdiği bayraklara bağlar
(highlight, on_view, additional_images). Bir sağlayıcı bu bayrağı API'sinde
HİÇ sunmuyorsa adaptör onu sabit False gönderir ve o kaynağın eserleri bu
puanları asla alamaz. Örneğin SMK'nın tavanı 75 olur; 80 eşiğini hiçbir eseri
geçemez. Bu modül ham puanı, kaynağın ulaşabileceği en yüksek puana göre
ayarlar.

Kapsam: yalnızca kalite eşiği karşılaştırması ve kaydedilen puan. Yayın hakkı,
duplicate ve çeşitlilik kapıları bu puandan bağımsızdır ve değişmez.
"""

from typing import Dict, FrozenSet

MAX_SCORE = 100

# ArtworkScorer.calculate_score içinde her bayrağa bağlı puanlar.
# highlight: +20 doğrudan; ayrıca anonim eserlerde +10 "MasterpieceAntique"
# bonusunu da açar. Burada yalnızca doğrudan +20 sayılır.
SIGNAL_POINTS: Dict[str, int] = {
    "highlight": 20,
    "on_view": 5,
    "additional_images": 5,
}

# Sağlayıcının API'sinde eser bazında HİÇ sunulmayan, adaptörün sabit False
# gönderdiği bayraklar. "Bu eserde False" ile "kaynak bilmiyor" farklıdır;
# yalnızca ikincisi burada listelenir.
SOURCE_UNSUPPORTED_SIGNALS: Dict[str, FrozenSet[str]] = {
    "cma": frozenset(),
    "aic": frozenset(),
    "met": frozenset({"on_view"}),
    "smk": frozenset({"highlight", "additional_images"}),
    "rijksmuseum": frozenset({"additional_images"}),
    "harvard": frozenset({"highlight", "on_view"}),
    # Mia'nın "highlights" alanı yalnızca ~30 kamu malı eserde işaretli
    # (Aralık 2026): eser bazlı bir sinyal değil, küçük bir vitrin listesi.
    # Bayrak varsa puan yine verilir; tavan hesabında yok sayılır.
    "mia": frozenset({"highlight", "additional_images"}),
    "nga": frozenset({"highlight"}),
}


def unavailable_points(source_id: str) -> int:
    """Kaynağın yapısal olarak alamadığı toplam puan (bilinmeyen kaynak: 0)."""
    return sum(SIGNAL_POINTS[s] for s in SOURCE_UNSUPPORTED_SIGNALS.get(source_id, frozenset()))


def fair_score(raw_score: int, source_id: str) -> int:
    """Ham puanı kaynağın ulaşabileceği tavana göre ayarlar; 0..MAX_SCORE döner.

    missing = unavailable_points(source_id) ve kaynağın tavanı MAX_SCORE - missing.
    missing == 0 ise (CMA, AIC) puan aynen dönmelidir.

    Fragment reddi 20, görsel URL eksikliği 0 döner. Bu ret puanları eşiğin
    altında kalmalıdır.
    """
    missing = unavailable_points(source_id)
    if missing == 0:
        return raw_score
    # Orantılı ölçek: kaynağın kendi tavanına göre yüzde kaç aldığını
    # 100'lük ölçeğe taşır. Böylece eksik bayrak bir kaynağı cezalandırmaz,
    # ama ham puandaki sıralama (monotonluk) korunur.
    ceiling = MAX_SCORE - missing
    if ceiling <= 0:
        return raw_score
    return max(0, min(MAX_SCORE, round(raw_score * MAX_SCORE / ceiling)))
