"""Kaynak sağlığı uyarısı: kalıcı arızalı müze kaynakları için GitHub Issue aç/kapat.

Neden: Met'in v1 arama ucu 2026-10-01'de 410 döndürmeye başladı ve bot iki ay
boyunca tek müzeyle çalıştı; loglarda görünüyordu ama kimse bakmıyordu.

Girdi: main.py'nin her çağrıda yazdığı output/source_health/health-*.json
dosyaları (bir workflow işinde birden fazla olabilir).

Kural:
- Herhangi bir çağrıda `permanent=true` olan kaynak → açık issue yoksa açılır.
- Bu işte en az bir başarılı etkileşimi olan ve hiç kalıcı arıza görmeyen kaynak
  → açık issue varsa yorumla kapatılır.
- Diğer durumlar (geçici timeout, hiç denenmemiş kaynak) issue'ya dokunmaz.

Bu adım yayını asla etkilemez: workflow'da continue-on-error ile çalışır.
Kullanım: python scripts/source_health_alert.py [health_dir]   (GH_TOKEN gerekir)
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, Set, Tuple

LABEL = "source-health"
TITLE_PREFIX = "Kaynak arızası: "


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
    """Açık source-health issue'ları: {kaynak: numara}."""
    issues = json.loads(_gh(
        "issue", "list", "--label", LABEL, "--state", "open", "--json", "number,title", "--limit", "100",
    ))
    return {
        issue["title"][len(TITLE_PREFIX):]: issue["number"]
        for issue in issues if issue["title"].startswith(TITLE_PREFIX)
    }


def main(health_dir: Path) -> int:
    to_open, to_close = plan_alerts(load_snapshots(health_dir))
    if not to_open and not to_close:
        print("source_health_alert nothing_to_do")
        return 0

    _gh("label", "create", LABEL, "--color", "d93f0b",
        "--description", "Otomatik: müze kaynağı kalıcı arıza", "--force")
    existing = open_issue_numbers()

    for source, reason in sorted(to_open.items()):
        if source in existing:
            print(f"source_health_alert already_open source={source} issue={existing[source]}")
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

    for source in sorted(to_close):
        if source not in existing:
            continue
        _gh("issue", "close", str(existing[source]),
            "--comment", f"`{source}` bu koşuda başarılı yanıt verdi; otomatik kapatıldı.")
        print(f"source_health_alert closed source={source} issue={existing[source]}")
    return 0


if __name__ == "__main__":
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("output/source_health")
    raise SystemExit(main(directory))
