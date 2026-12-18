"""Kaynak sağlığı uyarısı: kalıcı arızalı müze kaynakları için GitHub Issue aç/kapat.

Neden: Met'in v1 arama ucu 2026-10-01'de 410 döndürmeye başladı ve bot iki ay
boyunca tek müzeyle çalıştı; loglarda görünüyordu ama kimse bakmıyordu.

Girdi: main.py'nin her çağrıda yazdığı output/source_health/health-*.json
dosyaları (bir workflow işinde birden fazla olabilir).

Kural:
- Herhangi bir çağrıda `permanent=true` olan kaynak → "Kaynak arızası" issue'su açılır.
- Geçici arızalar koşular arası sayılır (scripts/source_outages.py,
  source_outages.json); OUTAGE_ALERT_RUNS başarısız koşudan sonra
  "Kaynak erişilemiyor" issue'su açılır.
- Bu işte en az bir başarılı etkileşimi olan ve hiç kalıcı arıza görmeyen kaynak
  → iki türden açık issue'su da yorumla kapatılır.
- Hiç denenmemiş kaynak hiçbir şeye dokunmaz.

Bu adım yayını asla etkilemez: workflow'da continue-on-error ile çalışır.
Kullanım: python scripts/source_health_alert.py [health_dir]   (GH_TOKEN gerekir)
"""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Set, Tuple

try:  # python scripts/source_health_alert.py (workflow) ve python -m scripts.… (testler)
    from scripts import source_outages
except ImportError:  # pragma: no cover - doğrudan betik olarak çalıştırıldığında
    import source_outages

LABEL = "source-health"
TITLE_PREFIX = "Kaynak arızası: "
OUTAGE_TITLE_PREFIX = "Kaynak erişilemiyor: "


def plan_alerts(snapshots: Iterable[dict]) -> Tuple[Dict[str, str], Set[str]]:
    """Sağlık anlık görüntülerinden (açılacak {kaynak: neden}, kapatılacak {kaynak}) üretir."""
    permanent: Dict[str, str] = {}
    succeeded: Set[str] = set()
    for snapshot in snapshots:
        for source, health in (snapshot.get("sources") or {}).items():
            if health.get("permanent"):
                permanent[source] = health.get("last_failure_reason") or "unknown"
            if health.get("total_successes", 0) > 0:
                succeeded.add(source)
    return permanent, succeeded - set(permanent)


def load_snapshots(health_dir: Path) -> list:
    snapshots = []
    for path in sorted(health_dir.glob("health-*.json")):
        try:
            snapshots.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"source_health_alert skipped_file={path.name} error={type(exc).__name__}")
    return snapshots


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def open_issue_numbers() -> Dict[str, int]:
    """Açık source-health issue'ları: {başlık: numara}."""
    issues = json.loads(_gh(
        "issue", "list", "--label", LABEL, "--state", "open", "--json", "number,title", "--limit", "100",
    ))
    return {issue["title"]: issue["number"] for issue in issues}


def outage_issue_body(source: str, record: dict) -> str:
    return (
        f"`{source}` kaynağı art arda **{record.get('failed_runs')} koşuda** yanıt vermedi "
        f"(son neden: `{record.get('last_reason')}`).\n\n"
        f"- İlk başarısız koşu: {record.get('since')}\n"
        f"- Son başarısız koşu: {record.get('last_failure_at')}\n\n"
        "Arızalar geçici türde (timeout/bağlantı) olduğu için her koşu kaynağı yeniden "
        "dener ve süre harcar; diğer müzelerden yayın devam eder. Uç nokta taşındıysa "
        "adaptörün güncellenmesi, sunucu kapalıysa beklemek gerekir.\n\n"
        "Kaynak tekrar başarılı yanıt verdiğinde bu issue otomatik kapanır."
    )


def main(health_dir: Path, state_path: Path = source_outages.DEFAULT_PATH) -> int:
    snapshots = load_snapshots(health_dir)
    to_open, to_close = plan_alerts(snapshots)

    # Sayaç gh çağrılarından ÖNCE yazılır: GitHub API hatası kesinti geçmişini silmesin.
    outage_state, outage_alerts, _ = source_outages.track_outages(
        source_outages.load_state(state_path), snapshots, datetime.now(timezone.utc),
    )
    source_outages.save_state(outage_state, state_path)
    for source, record in sorted(outage_state["sources"].items()):
        print(f"source_outage_tracked source={source} failed_runs={record['failed_runs']}")

    if not to_open and not to_close and not outage_alerts:
        print("source_health_alert nothing_to_do")
        return 0

    _gh("label", "create", LABEL, "--color", "d93f0b",
        "--description", "Otomatik: müze kaynağı arızası veya kesintisi", "--force")
    existing = open_issue_numbers()

    for source, reason in sorted(to_open.items()):
        title = f"{TITLE_PREFIX}{source}"
        if title in existing:
            print(f"source_health_alert already_open source={source} issue={existing[title]}")
            continue
        body = (
            f"`{source}` kaynağı bu koşuda **kalıcı** bir arıza verdi (`{reason}`) ve koşu "
            "boyunca devre dışı bırakıldı.\n\n"
            "- `http_410`: uç nokta emekliye ayrılmış; adaptörün yeni API'ye taşınması gerekir.\n"
            "- `http_401`: kimlik bilgisi/anahtar reddedildi.\n\n"
            "Kaynak tekrar başarılı yanıt verdiğinde bu issue otomatik kapanır."
        )
        _gh("issue", "create", "--title", f"{TITLE_PREFIX}{source}", "--label", LABEL, "--body", body)
        print(f"source_health_alert opened source={source} reason={reason}")

    for source, record in sorted(outage_alerts.items()):
        title = f"{OUTAGE_TITLE_PREFIX}{source}"
        if title in existing:
            continue
        _gh("issue", "create", "--title", title, "--label", LABEL,
            "--body", outage_issue_body(source, record))
        print(f"source_health_alert outage_opened source={source} failed_runs={record['failed_runs']}")

    for source in sorted(to_close):
        for prefix in (TITLE_PREFIX, OUTAGE_TITLE_PREFIX):
            number = existing.get(f"{prefix}{source}")
            if number is None:
                continue
            _gh("issue", "close", str(number),
                "--comment", f"`{source}` bu koşuda başarılı yanıt verdi; otomatik kapatıldı.")
            print(f"source_health_alert closed source={source} issue={number}")
    return 0


if __name__ == "__main__":
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("output/source_health")
    raise SystemExit(main(directory))
