#!/usr/bin/env python3
"""Verify a revealed round's SHA-256 commitment hash against its published answer and salt."""

import argparse
import hashlib
import json
import sys
from pathlib import Path


def compute_commitment(round_id: str, answer: int, salt: str) -> str:
    payload = f"{round_id}:{answer:02d}:{salt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_archive_file(path: Path) -> bool:
    data = json.loads(path.read_text(encoding="utf-8"))
    round_id = data["round_id"]
    answer = int(data["revealed_answer"])
    salt = data["revealed_salt"]
    expected = data["commitment_sha256"]
    actual = compute_commitment(round_id, answer, salt)
    ok = actual == expected
    status = "VALID" if ok else "MISMATCH"
    print(f"[{status}] {round_id}: answer={answer:02d} commitment={actual}")
    if not ok:
        print(f"  expected: {expected}", file=sys.stderr)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify commit-reveal SHA-256 hashes for closed benchmark rounds."
    )
    parser.add_argument(
        "archive_files",
        nargs="*",
        help="Paths to archive/<round_id>.json files (defaults to all JSON files in archive/).",
    )
    parser.add_argument("--round-id", help="Verify a single round manually with --answer, --salt, --commitment.")
    parser.add_argument("--answer", type=int, help="Revealed integer answer (0-99).")
    parser.add_argument("--salt", help="Revealed hex salt.")
    parser.add_argument("--commitment", help="Published commitment SHA-256 hex digest.")
    args = parser.parse_args()

    if args.round_id is not None:
        if args.answer is None or args.salt is None or args.commitment is None:
            parser.error("--round-id requires --answer, --salt, and --commitment")
        actual = compute_commitment(args.round_id, args.answer, args.salt)
        ok = actual == args.commitment
        print(f"[{'VALID' if ok else 'MISMATCH'}] {args.round_id}: {actual}")
        return 0 if ok else 1

    paths = [Path(p) for p in args.archive_files] if args.archive_files else sorted(Path("archive").glob("*.json"))
    if not paths:
        print("No archived rounds found to verify yet.")
        return 0

    all_ok = True
    for p in paths:
        if not verify_archive_file(p):
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
