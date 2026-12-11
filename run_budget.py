"""run_budget.py - Bu koşuda kaç yayın denemesi yapılacağını hesaplar.

GitHub Actions zamanlanmış işleri yoğunlukta atlar; saatlik cron pratikte
günde 1-3 koşu üretir. Workflow bu modülün yazdırdığı sayı kadar main.py'yi
art arda çağırır. Her main.py çağrısı state'i diskten taze okur ve atomik
yazar; dolayısıyla duplicate, rezervasyon ve çeşitlilik kuralları ardışık
yayınlar arasında da geçerlidir.

Kullanım:  python run_budget.py   → stdout'a tek bir tam sayı (>= 1)
"""

from datetime import datetime, timezone
from typing import Optional

import config
from publication_state import PublicationStateStore, StateCorruptionError


def posts_due_this_run(
    last_published_at: Optional[datetime],
    now: datetime,
    interval_minutes: int,
    max_posts: int,
    grace_minutes: int = 0,
) -> int:
    """Son yayından bu yana kaçırılan aralıklara göre bu koşunun yayın sayısı.

    Args:
        last_published_at: En son başarılı yayının UTC zamanı; geçmiş yoksa None.
        now: Şimdiki UTC zamanı (testler için enjekte edilir).
        interval_minutes: Hedeflenen iki yayın arası süre (dakika).
        max_posts: Tek koşuda izin verilen üst sınır.
        grace_minutes: Aralığın bu kadar erken dolmuş sayılmasına izin verilir.
            Zincir koşuları ~55-60 dk arayla gelir; tolerans olmasa 58. dakikada
            gelen koşu yayın yapmaz ve o saat kaybolurdu.

    Returns:
        0 ile max_posts arasında (dahil) bir tam sayı. 0: aralık henüz dolmadı
        (örn. zincir koşusundan kısa süre sonra gelen yedek cron), yayın yapılmaz.
    """
    # Geçmiş yok: tek deneme. Son yayın "gelecekte" (saat kayması): kalıcı
    # kilitlenmemek için yine tek deneme.
    if last_published_at is None or now <= last_published_at:
        return 1
    elapsed_seconds = (now - last_published_at).total_seconds() + grace_minutes * 60
    missed_intervals = int(elapsed_seconds // (interval_minutes * 60))
    # Uzun boşluklar üst sınırda kesilir ki akışa tek seferde yığın düşmesin.
    return max(0, min(missed_intervals, max_posts))


def _last_published_at(store: PublicationStateStore) -> Optional[datetime]:
    recent = store.get_recent_published(limit=1)
    if not recent:
        return None
    return datetime.fromisoformat(recent[0].published_at.replace("Z", "+00:00"))


def main() -> int:
    try:
        store = PublicationStateStore().load()
    except StateCorruptionError:
        # Bozuk state'te main.py zaten fail-closed durur; burada tek deneme
        # yazdırmak o hatanın görünür biçimde oluşmasını sağlar.
        print(1)
        return 0
    print(posts_due_this_run(
        _last_published_at(store),
        datetime.now(timezone.utc),
        config.TARGET_POST_INTERVAL_MINUTES,
        config.MAX_POSTS_PER_RUN,
        config.POST_INTERVAL_GRACE_MINUTES,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
