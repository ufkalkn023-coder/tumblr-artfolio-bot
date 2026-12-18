"""Koşular arası kaynak kesintisi sayacı.

Neden: kaynak sağlığı (artfolio/curation/source_health.py) her koşuda sıfırlanır
ve source_health_alert.py yalnızca kalıcı arızada (410/401) issue açar. SMK'nın
API'si Aralık 2026 ortasında bağlantı kabul etmemeye başladı; her koşu geçici
timeout aldığı için hiçbir uyarı oluşmadı ve kesinti günlerce fark edilmedi.

Durum dosyası source_outages.json, publication state ile aynı commit'te main'e
yazılır. Kurallar (bir workflow işindeki tüm health-*.json birlikte değerlendirilir):
- Kaynak bu işte en az bir kez başarılı → kaydı silinir (kurtuldu).
- Başarısı yok, en az bir geçici arıza var → failed_runs bir artar.
- Hiç denenmedi (rotasyon ondan önce yayın buldu) → kayıt değişmez.
- Kalıcı arıza → bu sayaç değil, source_health_alert.py'nin mevcut yolu ilgilenir.
"""

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Set, Tuple

SCHEMA_VERSION = 1
# Saatlik zincirde ~6 saat. Tek tük timeout'lar (ör. bir gece bakım penceresi)
# uyarı üretmesin, ama bir günlük kesinti kaçmasın.
OUTAGE_ALERT_RUNS = 6
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "source_outages.json"


def empty_state() -> dict:
    return {"schema_version": SCHEMA_VERSION, "sources": {}}


def _job_outcomes(snapshots: Iterable[dict]) -> Tuple[Set[str], Dict[str, str], Set[str]]:
    """(başarılı kaynaklar, {yalnızca geçici arıza alan: son neden}, kalıcı arızalılar)."""
    succeeded: Set[str] = set()
    failed: Dict[str, str] = {}
    permanent: Set[str] = set()
    for snapshot in snapshots:
        for source, health in (snapshot.get("sources") or {}).items():
            if not isinstance(health, dict):
                continue
            if health.get("permanent"):
                permanent.add(source)
            if health.get("total_successes", 0) > 0:
                succeeded.add(source)
            elif health.get("total_failures", 0) > 0:
                failed[source] = health.get("last_failure_reason") or "unknown"
    transient = {s: r for s, r in failed.items() if s not in succeeded and s not in permanent}
    return succeeded, transient, permanent


def track_outages(
    previous: dict,
    snapshots: Iterable[dict],
    now: datetime,
    threshold: int = OUTAGE_ALERT_RUNS,
) -> Tuple[dict, Dict[str, dict], Set[str]]:
    """Yeni durum, uyarılacak {kaynak: kayıt} ve bu işte başarılı olan kaynaklar.

    Uyarı, sayaç eşiğe ulaşan her koşuda yeniden döner; issue'nun zaten açık
    olup olmadığına çağıran karar verir (mükerrer issue açılmaz).
    """
    sources = dict((previous or {}).get("sources") or {})
    succeeded, transient, permanent = _job_outcomes(snapshots)

    for source in succeeded | permanent:
        sources.pop(source, None)

    stamp = now.isoformat()
    for source, reason in transient.items():
        record = dict(sources.get(source) or {})
        record["failed_runs"] = int(record.get("failed_runs", 0)) + 1
        record.setdefault("since", stamp)
        record["last_failure_at"] = stamp
        record["last_reason"] = reason
        sources[source] = record

    alerts = {s: r for s, r in sources.items() if r.get("failed_runs", 0) >= threshold}
    state = {"schema_version": SCHEMA_VERSION, "sources": dict(sorted(sources.items()))}
    return state, alerts, succeeded


def load_state(path: Path = DEFAULT_PATH) -> dict:
    """Eksik/bozuk dosya boş durumla başlar: bu bir izleme sayacıdır, yayın state'i değil."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_state()
    except (OSError, ValueError) as exc:
        print(f"source_outages state_reset reason={type(exc).__name__}")
        return empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        print("source_outages state_reset reason=schema")
        return empty_state()
    return data


def save_state(state: dict, path: Path = DEFAULT_PATH) -> None:
    serialized = json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".source_outages_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
