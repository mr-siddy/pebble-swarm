"""Rolling statistics for the alerting windows: python bench.py SERIES_FILE"""
import hashlib
import sys

from metrics import load_series, report

WINDOWS = (60, 360, 1440)  # 1 hour, 6 hours, 1 day of per-minute counts


def main(path: str) -> None:
    values = load_series(path)
    result = report(values, WINDOWS)
    digest = hashlib.sha256(repr(sorted(result.items())).encode()).hexdigest()
    busiest = {w: max((x.total for x in ws), default=None) for w, ws in sorted(result.items())}
    print(f"values={len(values)} busiest={busiest} sha256={digest}")


if __name__ == "__main__":
    main(sys.argv[1])
