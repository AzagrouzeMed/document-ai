"""Validation automatique des resultats JMeter (erreur <= 1 %, P95 <= 500 ms)."""

from __future__ import annotations

import csv
import math
import sys
from pathlib import Path


def valider_resultats(
    chemin_jtl: Path = Path("results.jtl"),
    *,
    seuil_erreur: float = 0.01,
    seuil_p95_ms: int = 500,
) -> dict[str, float | int]:
    """Verifie le fichier results.jtl et leve ValueError si un seuil est depasse."""
    with chemin_jtl.open(encoding="utf-8") as file:
        rows = list(csv.DictReader(file))

    if not rows:
        raise ValueError("No JMeter results")

    errors = sum(row["success"].lower() != "true" for row in rows)
    times = sorted(int(row["elapsed"]) for row in rows)
    error_rate = errors / len(rows)
    p95 = times[math.ceil(0.95 * len(times)) - 1]

    print("Requests:", len(rows))
    print("Error rate:", f"{error_rate:.4f}")
    print("P95:", p95, "ms")

    if error_rate > seuil_erreur or p95 > seuil_p95_ms:
        raise ValueError(
            f"Performance validation failed (error_rate={error_rate:.4f}, p95={p95}ms)"
        )

    return {"requests": len(rows), "error_rate": error_rate, "p95_ms": p95}


if __name__ == "__main__":
    cible = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("results.jtl")
    valider_resultats(cible)
