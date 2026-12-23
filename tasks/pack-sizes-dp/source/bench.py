"""Packing plan for an order file: python bench.py ORDERS_CSV"""
import hashlib
import sys

from packing import load_orders, plan_orders


def main(path: str) -> None:
    plan = plan_orders(load_orders(path))
    packs = sum(n for _, n in plan if n is not None)
    impossible = sum(1 for _, n in plan if n is None)
    digest = hashlib.sha256(repr(plan).encode()).hexdigest()
    print(f"lines={len(plan)} packs={packs} impossible={impossible} sha256={digest}")


if __name__ == "__main__":
    main(sys.argv[1])
