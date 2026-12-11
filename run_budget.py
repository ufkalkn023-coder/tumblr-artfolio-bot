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
) -> int:
    """Son yayından bu yana kaçırılan aralıklara göre bu koşunun yayın sayısı.

    Args:
        last_published_at: En son başarılı yayının UTC zamanı; geçmiş yoksa None.
        now: Şimdiki UTC zamanı (testler için enjekte edilir).
        interval_minutes: Hedeflenen iki yayın arası süre (dakika).
        max_posts: Tek koşuda izin verilen üst sınır.

    Returns:
        1 ile max_posts arasında (dahil) bir tam sayı. Koşu tetiklendiyse en az
        bir deneme yapılır; böylece mevcut "her koşu bir yayın" davranışı korunur.
    """
    # TODO(ufuk): telafi politikası — aşağıya bak.
    return 1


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
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
