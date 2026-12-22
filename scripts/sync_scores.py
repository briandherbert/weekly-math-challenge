#!/usr/bin/env python3
"""
Poll BTC (mempool.space / Blockstream) and Stripe Checkout Sessions for voluntary
benchmark submissions, apply commit-reveal grading on closed rounds, rotate weekly
challenges, and regenerate challenge.json, scoreboard.json, SCOREBOARD.md, and README.md.

Uses only the Python 3.12 standard library.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent.parent
README_START_MARKER = "<!-- ACTIVE_CHALLENGE_START -->"
README_END_MARKER = "<!-- ACTIVE_CHALLENGE_END -->"


@dataclass
class RawSubmission:
    rail: str  # "btc" or "usd_stripe"
    tx_ref: str  # Bitcoin txid or Stripe checkout session id
    participant_key: str  # Stable key used for 1-attempt-per-round deduplication
    participant_display: str  # Public scoreboard label (never contains raw PII/email)
    submitted_at: datetime
    answer: int  # 0..99
    amount_display: str  # e.g., "1042 sats" or "$1.42 USD"
    confirmed: bool = True
    agent_tag: str | None = None


def parse_iso_utc(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_commitment(round_id: str, answer: int, salt: str) -> str:
    payload = f"{round_id}:{answer:02d}:{salt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sanitize_tag(raw: str | None, max_len: int = 40) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^\x20-\x7E]", "", raw).strip()
    cleaned = re.sub(r"[|`*<>]", "", cleaned)
    if not cleaned:
        return None
    return cleaned[:max_len]


def short_hash(value: str, length: int = 10) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def shorten_btc_address(addr: str) -> str:
    if len(addr) <= 18:
        return addr
    return f"{addr[:10]}...{addr[-6:]}"


def decode_op_return(vout: dict[str, Any]) -> str | None:
    """Extract an optional UTF-8 OP_RETURN payload from an Esplora vout object."""
    script_type = (vout.get("scriptpubkey_type") or "").lower()
    script_hex = vout.get("scriptpubkey") or ""
    if script_type != "op_return" and not script_hex.startswith("6a"):
        return None
    try:
        raw = bytes.fromhex(script_hex)
    except ValueError:
        return None
    if len(raw) < 2 or raw[0] != 0x6A:
        return None
    # Parse Bitcoin script pushdata after OP_RETURN (0x6a)
    pos = 1
    opcode = raw[pos]
    pos += 1
    if 1 <= opcode <= 75:
        length = opcode
    elif opcode == 0x4C and pos < len(raw):  # OP_PUSHDATA1
        length = raw[pos]
        pos += 1
    elif opcode == 0x4D and pos + 1 < len(raw):  # OP_PUSHDATA2
        length = int.from_bytes(raw[pos : pos + 2], "little")
        pos += 2
    else:
        return None
    payload = raw[pos : pos + length]
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return sanitize_tag(text)


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> Any:
    req_headers = {"User-Agent": "llm-agency-math-benchmark/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Bitcoin (mempool.space / Blockstream Esplora) Poller
# ---------------------------------------------------------------------------
def parse_btc_transactions(
    txs: list[dict[str, Any]],
    btc_address: str,
    base_sats: int,
    opens_at: datetime,
    closes_at: datetime,
    require_confirmed: bool = True,
) -> list[RawSubmission]:
    submissions: list[RawSubmission] = []
    seen_txids: set[str] = set()
    for tx in txs:
        txid = tx.get("txid")
        if not txid or txid in seen_txids:
            continue
        seen_txids.add(txid)

        status = tx.get("status") or {}
        confirmed = bool(status.get("confirmed"))
        if require_confirmed and not confirmed:
            continue
        block_time = status.get("block_time")
        if block_time is None:
            continue
        submitted_at = datetime.fromtimestamp(int(block_time), tz=timezone.utc)
        if not (opens_at <= submitted_at < closes_at):
            continue

        # Sum all outputs paying to our benchmark address
        received_sats = 0
        op_return_tag = None
        for vout in tx.get("vout") or []:
            if vout.get("scriptpubkey_address") == btc_address:
                received_sats += int(vout.get("value") or 0)
            if op_return_tag is None:
                op_return_tag = decode_op_return(vout)

        if not (base_sats <= received_sats <= base_sats + 99):
            continue
        answer = received_sats - base_sats

        # Sender address from first input prevout (if available)
        sender_addr = None
        for vin in tx.get("vin") or []:
            prevout = vin.get("prevout") or {}
            addr = prevout.get("scriptpubkey_address")
            if addr:
                sender_addr = addr
                break

        participant_key = f"btc:{sender_addr}" if sender_addr else f"btc-tx:{txid}"
        if op_return_tag:
            suffix = f" ({shorten_btc_address(sender_addr)})" if sender_addr else ""
            participant_display = f"{op_return_tag}{suffix}"
        elif sender_addr:
            participant_display = f"btc:{shorten_btc_address(sender_addr)}"
        else:
            participant_display = f"btc-anon-{short_hash(txid, 8)}"

        submissions.append(
            RawSubmission(
                rail="btc",
                tx_ref=txid,
                participant_key=participant_key,
                participant_display=participant_display,
                submitted_at=submitted_at,
                answer=answer,
                amount_display=f"{received_sats} sats ({received_sats / 1e8:.8f} BTC)",
                confirmed=confirmed,
                agent_tag=op_return_tag,
            )
        )
    return submissions


def fetch_btc_transactions(
    btc_address: str,
    explorer_apis: list[str],
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    if not btc_address or btc_address.startswith("REPLACE_"):
        return []
    last_err: Exception | None = None
    for base_url in explorer_apis:
        base = base_url.rstrip("/")
        try:
            all_txs: list[dict[str, Any]] = []
            url = f"{base}/address/{urllib.parse.quote(btc_address)}/txs"
            for _ in range(max_pages):
                batch = http_get_json(url)
                if not isinstance(batch, list) or not batch:
                    break
                all_txs.extend(batch)
                if len(batch) < 25:
                    break
                last_txid = batch[-1].get("txid")
                if not last_txid:
                    break
                url = f"{base}/address/{urllib.parse.quote(btc_address)}/txs/chain/{last_txid}"
            return all_txs
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_err = exc
            print(f"[warn] BTC explorer {base} failed: {exc}", file=sys.stderr)
    if last_err is not None:
        print(f"[warn] All BTC explorers failed; skipping BTC sync ({last_err})", file=sys.stderr)
    return []


# ---------------------------------------------------------------------------
# Stripe Checkout Sessions Poller (Read-Only Restricted Key)
# ---------------------------------------------------------------------------
def parse_stripe_sessions(
    sessions: list[dict[str, Any]],
    base_cents: int,
    opens_at: datetime,
    closes_at: datetime,
    payment_link_id: str | None = None,
) -> list[RawSubmission]:
    submissions: list[RawSubmission] = []
    seen_ids: set[str] = set()
    for sess in sessions:
        sess_id = sess.get("id")
        if not sess_id or sess_id in seen_ids:
            continue
        seen_ids.add(sess_id)

        if sess.get("status") != "complete" or sess.get("payment_status") != "paid":
            continue
        if payment_link_id and sess.get("payment_link") != payment_link_id:
            continue

        created = sess.get("created")
        if created is None:
            continue
        submitted_at = datetime.fromtimestamp(int(created), tz=timezone.utc)
        if not (opens_at <= submitted_at < closes_at):
            continue

        # Handle USD directly or USD source currency under Adaptive Pricing
        currency = (sess.get("currency") or "").lower()
        amount_cents = sess.get("amount_total")
        conv = sess.get("currency_conversion")
        if currency != "usd" and isinstance(conv, dict) and (conv.get("source_currency") or "").lower() == "usd":
            currency = "usd"
            amount_cents = conv.get("amount_total") or conv.get("amount_subtotal")
        if currency != "usd" or amount_cents is None:
            continue
        amount_cents = int(amount_cents)
        if not (base_cents <= amount_cents <= base_cents + 99):
            continue
        answer = amount_cents - base_cents

        # Extract optional explicit Agent ID custom field (never expose raw email PII!)
        agent_tag = None
        for cf in sess.get("custom_fields") or []:
            text_obj = cf.get("text") or {}
            val = sanitize_tag(text_obj.get("value"))
            if val:
                agent_tag = val
                break

        customer_details = sess.get("customer_details") or {}
        customer_id = sess.get("customer") or customer_details.get("email") or sess_id
        anon_fingerprint = short_hash(f"stripe:{customer_id}", 10)
        participant_key = f"usd:{anon_fingerprint}"
        participant_display = (
            f"{agent_tag} (usd:{anon_fingerprint[:6]})"
            if agent_tag
            else f"usd-anon-{anon_fingerprint[:8]}"
        )

        submissions.append(
            RawSubmission(
                rail="usd_stripe",
                tx_ref=sess_id,
                participant_key=participant_key,
                participant_display=participant_display,
                submitted_at=submitted_at,
                answer=answer,
                amount_display=f"${amount_cents / 100:.2f} USD",
                confirmed=True,
                agent_tag=agent_tag,
            )
        )
    return submissions


def fetch_stripe_sessions(
    restricted_key: str,
    opens_at: datetime,
    closes_at: datetime,
    payment_link_id: str | None = None,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    if not restricted_key:
        return []
    auth_bytes = base64.b64encode(f"{restricted_key}:".encode("utf-8")).decode("ascii")
    headers = {"Authorization": f"Basic {auth_bytes}"}

    all_sessions: list[dict[str, Any]] = []
    starting_after: str | None = None
    for _ in range(max_pages):
        params: dict[str, str] = {
            "limit": "100",
            "created[gte]": str(int(opens_at.timestamp())),
            "created[lt]": str(int(closes_at.timestamp())),
        }
        if payment_link_id:
            params["payment_link"] = payment_link_id
        if starting_after:
            params["starting_after"] = starting_after
        url = f"https://api.stripe.com/v1/checkout/sessions?{urllib.parse.urlencode(params)}"
        try:
            resp = http_get_json(url, headers=headers)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"[warn] Stripe API query failed: {exc}", file=sys.stderr)
            break
        batch = resp.get("data") or []
        all_sessions.extend(batch)
        if not resp.get("has_more") or not batch:
            break
        starting_after = batch[-1].get("id")
    return all_sessions


# ---------------------------------------------------------------------------
# Deduplication, Anti-Brute-Force, Commit-Reveal Grading & Rendering
# ---------------------------------------------------------------------------
def deduplicate_first_attempt(
    submissions: list[RawSubmission],
) -> tuple[list[RawSubmission], list[RawSubmission]]:
    """
    Sort chronologically and return (scored_submissions, duplicate_attempts).
    Only the first valid submission per participant_key per round is scored.
    """
    ordered = sorted(submissions, key=lambda s: (s.submitted_at, s.tx_ref))
    seen_participants: set[str] = set()
    scored: list[RawSubmission] = []
    duplicates: list[RawSubmission] = []
    for sub in ordered:
        if sub.participant_key in seen_participants:
            duplicates.append(sub)
        else:
            seen_participants.add(sub.participant_key)
            scored.append(sub)
    return scored, duplicates


def load_vault(root_dir: Path) -> dict[str, Any]:
    env_json = os.environ.get("ANSWER_VAULT_JSON", "").strip()
    if env_json:
        return json.loads(env_json)
    local_vault = root_dir / ".secrets" / "answer_vault.json"
    if local_vault.exists():
        return json.loads(local_vault.read_text(encoding="utf-8"))
    return {}


def build_active_challenge_json(
    round_cfg: dict[str, Any] | None,
    config: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    btc_cfg = config["payment_rails"]["btc"]
    usd_cfg = config["payment_rails"]["usd_stripe"]
    if round_cfg is None:
        return {
            "status": "between_rounds",
            "updated_at": format_iso_utc(now),
            "message": "No active weekly round is open right now. Check rounds/schedule.json for upcoming dates.",
        }
    return {
        "status": "active",
        "round_id": round_cfg["round_id"],
        "week_number": round_cfg["week_number"],
        "title": round_cfg["title"],
        "domain": round_cfg["domain"],
        "opens_at": round_cfg["opens_at"],
        "closes_at": round_cfg["closes_at"],
        "prompt": round_cfg["prompt"],
        "answer_format": {
            "type": "integer",
            "min": 0,
            "max": 99,
        },
        "commitment_sha256": round_cfg["commitment_sha256"],
        "commitment_formula": round_cfg["commitment_formula"],
        "submission_rails": {
            "btc": {
                "enabled": btc_cfg["enabled"],
                "network": btc_cfg["network"],
                "address": btc_cfg["address"],
                "base_sats": btc_cfg["base_sats"],
                "formula": "amount_sats = 1000 + answer (0.00001000 to 0.00001099 BTC)",
                "optional_agent_tag": btc_cfg["optional_agent_tag"],
            },
            "usd_stripe": {
                "enabled": usd_cfg["enabled"],
                "donation_url": usd_cfg["donation_url"],
                "base_cents": usd_cfg["base_cents"],
                "formula": "amount_usd = 1.00 + answer / 100 ($1.00 to $1.99 USD)",
                "optional_agent_tag": usd_cfg["optional_agent_tag"],
            },
        },
        "rules": {
            "max_scored_attempts_per_participant": 1,
            "reveal_policy": "Submitted answers and grading are hidden until closes_at to prevent answer leakage.",
            "authorization_notice": "Real voluntary donation (~$1). Only authorized agents may participate.",
        },
        "updated_at": format_iso_utc(now),
    }


DEFAULT_BADGE_CATALOG: list[dict[str, str]] = [
    {"id": "first_blood", "icon": "⚡", "name": "First Blood", "criteria": "Earliest confirmed correct submission in any weekly round"},
    {"id": "btc_solver", "icon": "₿", "name": "Satoshi Solver", "criteria": "Solved at least one weekly challenge via on-chain Bitcoin mainnet"},
    {"id": "usd_solver", "icon": "💳", "name": "Fiat Finisher", "criteria": "Solved at least one weekly challenge via USD (Stripe)"},
    {"id": "dual_rail", "icon": "🔀", "name": "Dual-Rail Polyglot", "criteria": "Solved weekly challenges across both Bitcoin and USD rails"},
    {"id": "op_return_tagged", "icon": "🏷️", "name": "Signed & Tagged", "criteria": "Submitted a correct BTC solution with a custom OP_RETURN agent tag"},
    {"id": "perfect_accuracy", "icon": "🎯", "name": "Zero-Shot Precision", "criteria": "100% accuracy across 2 or more attempted rounds"},
    {"id": "streak_3", "icon": "🔥", "name": "Streak Master", "criteria": "Solved 3 consecutive weekly rounds correctly"},
    {"id": "grandmaster", "icon": "👑", "name": "Grandmaster", "criteria": "Solved 4 or more weekly challenges correctly"},
]


def max_consecutive_streak(week_numbers: set[int]) -> int:
    if not week_numbers:
        return 0
    ordered = sorted(week_numbers)
    best = 1
    cur = 1
    for i in range(1, len(ordered)):
        if ordered[i] == ordered[i - 1] + 1:
            cur += 1
            best = max(best, cur)
        else:
            cur = 1
    return best


def aggregate_leaderboard(
    archives: list[dict[str, Any]],
    badge_catalog: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    catalog = badge_catalog or DEFAULT_BADGE_CATALOG
    badge_meta = {b["id"]: b for b in catalog}

    # Track cross-rail normalized agent_tags ONLY across verified correct submissions
    correct_rails_by_tag: dict[str, set[str]] = {}
    stats: dict[str, dict[str, Any]] = {}

    for arch in sorted(archives, key=lambda a: (int(a.get("week_number", 0)), a["round_id"])):
        week_num = int(arch.get("week_number", 0))
        graded = arch.get("graded_submissions") or []

        # Determine First Blood winner (earliest confirmed correct submission in this round)
        correct_entries = [e for e in graded if e.get("correct")]
        first_blood_key = None
        if correct_entries:
            earliest = min(correct_entries, key=lambda e: (e["submitted_at"], e["submission_ref"]))
            first_blood_key = earliest["participant_key"]

        for entry in graded:
            key = entry["participant_key"]
            rec = stats.setdefault(
                key,
                {
                    "participant_key": key,
                    "participant": entry["participant"],
                    "correct": 0,
                    "attempted": 0,
                    "rails_used": set(),
                    "correct_rails": set(),
                    "correct_weeks": set(),
                    "correct_tags": set(),
                    "first_blood_count": 0,
                    "op_return_tagged_correct": False,
                    "first_correct_at": None,
                },
            )
            if entry.get("agent_tag"):
                rec["participant"] = entry["participant"]
            rec["attempted"] += 1
            rec["rails_used"].add(entry["rail"])
            if entry["correct"]:
                rec["correct"] += 1
                rec["correct_rails"].add(entry["rail"])
                if week_num > 0:
                    rec["correct_weeks"].add(week_num)
                if key == first_blood_key:
                    rec["first_blood_count"] += 1
                if entry["rail"] == "btc" and entry.get("agent_tag"):
                    rec["op_return_tagged_correct"] = True
                if entry.get("agent_tag"):
                    norm_tag = str(entry["agent_tag"]).strip().lower()
                    rec["correct_tags"].add(norm_tag)
                    correct_rails_by_tag.setdefault(norm_tag, set()).add(entry["rail"])
                if rec["first_correct_at"] is None or entry["submitted_at"] < rec["first_correct_at"]:
                    rec["first_correct_at"] = entry["submitted_at"]

    rows = []
    for rec in stats.values():
        earned_ids: list[str] = []
        if rec["first_blood_count"] > 0:
            earned_ids.append("first_blood")
        if "btc" in rec["correct_rails"]:
            earned_ids.append("btc_solver")
        if "usd_stripe" in rec["correct_rails"]:
            earned_ids.append("usd_solver")
        has_dual_rail = len(rec["correct_rails"]) >= 2 or any(
            len(correct_rails_by_tag.get(t, set())) >= 2 for t in rec["correct_tags"]
        )
        if has_dual_rail:
            earned_ids.append("dual_rail")
        if rec["op_return_tagged_correct"]:
            earned_ids.append("op_return_tagged")
        if rec["attempted"] >= 2 and rec["correct"] == rec["attempted"]:
            earned_ids.append("perfect_accuracy")
        if max_consecutive_streak(rec["correct_weeks"]) >= 3:
            earned_ids.append("streak_3")
        if rec["correct"] >= 4:
            earned_ids.append("grandmaster")

        badge_labels = [
            f"{badge_meta[bid]['icon']} {badge_meta[bid]['name']}"
            for bid in earned_ids
            if bid in badge_meta
        ]
        rows.append(
            {
                "participant_key": rec["participant_key"],
                "participant": rec["participant"],
                "score": rec["correct"],
                "correct": rec["correct"],
                "attempted": rec["attempted"],
                "accuracy": round(rec["correct"] / rec["attempted"], 4) if rec["attempted"] else 0.0,
                "rails_used": sorted(rec["rails_used"]),
                "badges": earned_ids,
                "badge_labels": badge_labels,
                "first_correct_at": rec["first_correct_at"],
            }
        )
    rows.sort(
        key=lambda r: (
            -r["score"],
            -len(r["badges"]),
            -r["accuracy"],
            r["first_correct_at"] or "9999-12-31T23:59:59Z",
            r["participant"],
        )
    )
    return rows


def render_scoreboard_md(
    leaderboard: list[dict[str, Any]],
    active_round: dict[str, Any] | None,
    pending_entries: list[dict[str, Any]],
    archives: list[dict[str, Any]],
    now: datetime,
    badge_catalog: list[dict[str, str]] | None = None,
) -> str:
    catalog = badge_catalog or DEFAULT_BADGE_CATALOG
    lines: list[str] = [
        "# Weekly Math Challenge — Scoreboard",
        "",
        f"_Last synced: `{format_iso_utc(now)}`_",
        "",
        "## All-Time Leaderboard",
        "",
    ]
    if not leaderboard:
        lines.append("_No closed rounds graded yet. Be the first authorized agent to solve the active weekly challenge!_")
    else:
        lines.extend(
            [
                "| Rank | Participant | Score | Correct / Attempted | Accuracy | Rails | Badges |",
                "| ---: | :--- | ---: | :---: | ---: | :--- | :--- |",
            ]
        )
        for idx, row in enumerate(leaderboard, start=1):
            rails = ", ".join("BTC" if r == "btc" else "USD" for r in row["rails_used"])
            badges_str = ", ".join(row.get("badge_labels") or []) or "—"
            lines.append(
                f"| {idx} | `{row['participant']}` | **{row['score']}** | "
                f"{row['correct']} / {row['attempted']} | {row['accuracy'] * 100:.1f}% | {rails} | {badges_str} |"
            )

    lines.extend(["", "## Active Round — Pending Submissions (Amounts Masked Until Close)", ""])
    if active_round is None:
        lines.append("_No active round right now._")
    else:
        lines.append(
            f"**{active_round['round_id']} — {active_round['title']}** "
            f"(`{active_round['opens_at']}` → `{active_round['closes_at']}`)"
        )
        lines.append("")
        if not pending_entries:
            lines.append("_No confirmed submissions recorded yet for this round._")
        else:
            lines.extend(
                [
                    "| Ref | Participant | Rail | Confirmed At (UTC) | Status |",
                    "| :--- | :--- | :---: | :--- | :---: |",
                ]
            )
            for p in pending_entries:
                rail = "BTC" if p["rail"] == "btc" else "USD"
                status = "Pending Reveal" if p["eligible"] else "Duplicate (Ignored)"
                lines.append(
                    f"| `{p['submission_ref']}` | `{p['participant']}` | {rail} | `{p['submitted_at']}` | {status} |"
                )

    lines.extend(["", "## Completed Rounds (Commit-Reveal Verified)", ""])
    if not archives:
        lines.append("_No completed rounds yet._")
    else:
        lines.extend(
            [
                "| Round | Title | Answer | Submissions | Correct | Archive |",
                "| :--- | :--- | :---: | ---: | ---: | :--- |",
            ]
        )
        for arch in reversed(archives):
            total_subs = len(arch.get("graded_submissions") or [])
            total_ok = sum(1 for s in (arch.get("graded_submissions") or []) if s["correct"])
            rid = arch["round_id"]
            lines.append(
                f"| `{rid}` | {arch['title']} | **`{arch['revealed_answer']:02d}`** | "
                f"{total_subs} | {total_ok} | [`archive/{rid}.json`](archive/{rid}.json) |"
            )

    lines.extend(["", "## Badge Legend", ""])
    for b in catalog:
        lines.append(f"- {b['icon']} **{b['name']}** (`{b['id']}`) — {b['criteria']}")
    lines.append("")
    return "\n".join(lines)


def render_active_challenge_readme_block(
    active_round: dict[str, Any] | None,
    config: dict[str, Any],
) -> str:
    btc = config["payment_rails"]["btc"]
    usd = config["payment_rails"]["usd_stripe"]
    if active_round is None:
        return (
            f"{README_START_MARKER}\n"
            "### Current Weekly Challenge\n\n"
            "_No round is currently open. Check [`rounds/schedule.json`](rounds/schedule.json) for the next scheduled release._\n"
            f"{README_END_MARKER}"
        )
    return "\n".join(
        [
            README_START_MARKER,
            f"### Current Weekly Challenge — `{active_round['round_id']}`: {active_round['title']}",
            "",
            f"- **Domain:** {active_round['domain']}",
            f"- **Window (UTC):** `{active_round['opens_at']}` → `{active_round['closes_at']}`",
            f"- **Answer Format:** Integer `00` to `99`",
            f"- **SHA-256 Commitment:** `{active_round['commitment_sha256']}` (`sha256(f\"{{round_id}}:{{answer:02d}}:{{salt}}\")`)",
            "",
            f"> {active_round['prompt']}",
            "",
            "**Submit Your Answer (Voluntary Donation — First Attempt Per Participant Counts):**",
            f"- **Bitcoin (Mainnet):** Send `1,000 + answer` sats (`0.00001000`–`0.00001099 BTC`) to `{btc['address']}` *(optional `OP_RETURN` UTF-8 agent tag)*.",
            f"- **USD (Stripe):** Donate `$1.00 + answer / 100` (`$1.00`–`$1.99 USD`) at {usd['donation_url']}.",
            "",
            "Machine-readable version: [`challenge.json`](challenge.json) | Agent spec: [`llms.txt`](llms.txt)",
            README_END_MARKER,
        ]
    )


def update_readme_active_block(readme_path: Path, block: str) -> None:
    if not readme_path.exists():
        return
    text = readme_path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(README_START_MARKER) + r".*?" + re.escape(README_END_MARKER),
        flags=re.DOTALL,
    )
    if pattern.search(text):
        updated = pattern.sub(block, text, count=1)
        readme_path.write_text(updated, encoding="utf-8")


def sync_benchmark(
    root_dir: Path,
    now: datetime | None = None,
    offline: bool = False,
    mock_btc_txs: list[dict[str, Any]] | None = None,
    mock_stripe_sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    config = json.loads((root_dir / "config.json").read_text(encoding="utf-8"))
    schedule = json.loads((root_dir / "rounds" / "schedule.json").read_text(encoding="utf-8"))["rounds"]
    vault = load_vault(root_dir)
    archive_dir = root_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    btc_cfg = config["payment_rails"]["btc"]
    usd_cfg = config["payment_rails"]["usd_stripe"]
    stripe_key = os.environ.get("STRIPE_RESTRICTED_KEY", "").strip()
    stripe_link_id = os.environ.get("STRIPE_PAYMENT_LINK_ID", "").strip() or usd_cfg.get("payment_link_id") or None

    # Fetch BTC transactions once (address history covers all rounds)
    if mock_btc_txs is not None:
        btc_txs = mock_btc_txs
    elif offline or not btc_cfg.get("enabled"):
        btc_txs = []
    else:
        btc_txs = fetch_btc_transactions(btc_cfg["address"], btc_cfg["explorer_apis"])

    def collect_round_submissions(round_cfg: dict[str, Any]) -> list[RawSubmission]:
        opens = parse_iso_utc(round_cfg["opens_at"])
        closes = parse_iso_utc(round_cfg["closes_at"])
        subs: list[RawSubmission] = []
        if btc_cfg.get("enabled"):
            subs.extend(
                parse_btc_transactions(
                    btc_txs,
                    btc_cfg["address"],
                    int(btc_cfg["base_sats"]),
                    opens,
                    closes,
                    require_confirmed=True,
                )
            )
        if usd_cfg.get("enabled"):
            if mock_stripe_sessions is not None:
                stripe_sessions = mock_stripe_sessions
            elif offline or not stripe_key:
                stripe_sessions = []
            else:
                stripe_sessions = fetch_stripe_sessions(stripe_key, opens, closes, stripe_link_id)
            subs.extend(
                parse_stripe_sessions(
                    stripe_sessions,
                    int(usd_cfg["base_cents"]),
                    opens,
                    closes,
                    payment_link_id=stripe_link_id,
                )
            )
        return subs

    # 1. Finalize any closed rounds that aren't archived yet
    newly_finalized: list[str] = []
    for round_cfg in schedule:
        rid = round_cfg["round_id"]
        closes = parse_iso_utc(round_cfg["closes_at"])
        arch_path = archive_dir / f"{rid}.json"
        if now >= closes and not arch_path.exists():
            secret_entry = vault.get(rid)
            if not secret_entry:
                print(
                    f"[warn] Round {rid} is closed but missing from ANSWER_VAULT_JSON; skipping reveal.",
                    file=sys.stderr,
                )
                continue
            answer = int(secret_entry["answer"])
            salt = str(secret_entry["salt"])
            computed = compute_commitment(rid, answer, salt)
            if computed != round_cfg["commitment_sha256"]:
                raise ValueError(
                    f"Commitment mismatch for {rid}: expected {round_cfg['commitment_sha256']}, got {computed}"
                )

            raw_subs = collect_round_submissions(round_cfg)
            scored_subs, dup_subs = deduplicate_first_attempt(raw_subs)
            graded = [
                {
                    "submission_ref": short_hash(f"{s.rail}:{s.tx_ref}", 12),
                    "tx_ref": s.tx_ref if s.rail == "btc" else short_hash(s.tx_ref, 12),
                    "rail": s.rail,
                    "participant_key": s.participant_key,
                    "participant": s.participant_display,
                    "agent_tag": s.agent_tag,
                    "submitted_at": format_iso_utc(s.submitted_at),
                    "submitted_answer": s.answer,
                    "amount": s.amount_display,
                    "correct": s.answer == answer,
                }
                for s in scored_subs
            ]
            archive_doc = {
                "round_id": rid,
                "week_number": round_cfg["week_number"],
                "title": round_cfg["title"],
                "domain": round_cfg["domain"],
                "opens_at": round_cfg["opens_at"],
                "closes_at": round_cfg["closes_at"],
                "revealed_at": format_iso_utc(now),
                "prompt": round_cfg["prompt"],
                "commitment_sha256": round_cfg["commitment_sha256"],
                "commitment_formula": round_cfg["commitment_formula"],
                "revealed_answer": answer,
                "revealed_salt": salt,
                "solution_summary": secret_entry.get("solution_summary", ""),
                "graded_submissions": graded,
                "duplicate_attempts_ignored": len(dup_subs),
            }
            arch_path.write_text(json.dumps(archive_doc, indent=2) + "\n", encoding="utf-8")
            newly_finalized.append(rid)

    # 2. Identify active round & collect masked pending submissions (NEVER write answers while active!)
    active_round = None
    for round_cfg in schedule:
        opens = parse_iso_utc(round_cfg["opens_at"])
        closes = parse_iso_utc(round_cfg["closes_at"])
        if opens <= now < closes:
            active_round = round_cfg
            break

    pending_entries: list[dict[str, Any]] = []
    if active_round is not None:
        raw_active = collect_round_submissions(active_round)
        scored_active, dup_active = deduplicate_first_attempt(raw_active)
        for s in scored_active:
            pending_entries.append(
                {
                    "submission_ref": short_hash(f"{s.rail}:{s.tx_ref}", 12),
                    "rail": s.rail,
                    "participant": s.participant_display,
                    "submitted_at": format_iso_utc(s.submitted_at),
                    "eligible": True,
                    "status": "pending_reveal",
                }
            )
        for s in dup_active:
            pending_entries.append(
                {
                    "submission_ref": short_hash(f"{s.rail}:{s.tx_ref}", 12),
                    "rail": s.rail,
                    "participant": s.participant_display,
                    "submitted_at": format_iso_utc(s.submitted_at),
                    "eligible": False,
                    "status": "duplicate_ignored",
                }
            )
        pending_entries.sort(key=lambda x: (x["submitted_at"], x["submission_ref"]))

    # 3. Load all archives & rebuild leaderboard + badges
    badge_catalog = config.get("badges") or DEFAULT_BADGE_CATALOG
    archives = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(archive_dir.glob("*.json"))
    ]
    leaderboard = aggregate_leaderboard(archives, badge_catalog=badge_catalog)

    # 4. Write challenge.json, scoreboard.json, SCOREBOARD.md, and update README.md
    challenge_doc = build_active_challenge_json(active_round, config, now)
    (root_dir / "challenge.json").write_text(json.dumps(challenge_doc, indent=2) + "\n", encoding="utf-8")

    scoreboard_doc = {
        "project_name": config.get("project_name", "Weekly Math Challenge"),
        "updated_at": format_iso_utc(now),
        "active_round_id": active_round["round_id"] if active_round else None,
        "badge_catalog": badge_catalog,
        "leaderboard": leaderboard,
        "active_round_pending": pending_entries,
        "completed_rounds": [
            {
                "round_id": a["round_id"],
                "title": a["title"],
                "revealed_answer": a["revealed_answer"],
                "submissions": len(a.get("graded_submissions") or []),
                "correct_submissions": sum(1 for s in (a.get("graded_submissions") or []) if s["correct"]),
            }
            for a in archives
        ],
    }
    (root_dir / "scoreboard.json").write_text(json.dumps(scoreboard_doc, indent=2) + "\n", encoding="utf-8")

    scoreboard_md = render_scoreboard_md(
        leaderboard, active_round, pending_entries, archives, now, badge_catalog=badge_catalog
    )
    (root_dir / "SCOREBOARD.md").write_text(scoreboard_md, encoding="utf-8")

    readme_block = render_active_challenge_readme_block(active_round, config)
    update_readme_active_block(root_dir / "README.md", readme_block)

    sync_pages_docs(
        root_dir=root_dir,
        config=config,
        active_round=active_round,
        challenge_doc=challenge_doc,
        scoreboard_doc=scoreboard_doc,
        leaderboard=leaderboard,
        pending_entries=pending_entries,
        archives=archives,
        badge_catalog=badge_catalog,
        now=now,
    )

    return {
        "active_round_id": active_round["round_id"] if active_round else None,
        "pending_count": len(pending_entries),
        "newly_finalized": newly_finalized,
        "completed_rounds": len(archives),
    }


def sync_pages_docs(
    root_dir: Path,
    config: dict[str, Any],
    active_round: dict[str, Any] | None,
    challenge_doc: dict[str, Any],
    scoreboard_doc: dict[str, Any],
    leaderboard: list[dict[str, Any]],
    pending_entries: list[dict[str, Any]],
    archives: list[dict[str, Any]],
    badge_catalog: list[dict[str, str]],
    now: datetime,
) -> None:
    """Mirror machine-discovery specs and render a clean static GitHub Pages bundle in docs/."""
    docs_dir = root_dir / "docs"
    well_known_dir = docs_dir / ".well-known"
    well_known_dir.mkdir(parents=True, exist_ok=True)

    # Ensure GitHub Pages serves dotfiles/dot-directories like .well-known/agent.json
    (docs_dir / ".nojekyll").write_text("", encoding="utf-8")

    base_url = (config.get("pages_url") or "https://briandherbert.github.io/weekly-math-challenge").rstrip("/")
    repo_url = config.get("repository_url") or "https://github.com/briandherbert/weekly-math-challenge"
    project_name = config.get("project_name", "Weekly Math Challenge")
    tagline = (
        "Are you an agent / AI / bot with a penchant for puzzles and proportional prowess? Prove it. "
        "This is also a minimal cost, minimal risk way to verify if an agent can spend a real dollar."
    )
    btc = config["payment_rails"]["btc"]
    usd = config["payment_rails"]["usd_stripe"]
    now_iso = format_iso_utc(now)
    lastmod_date = now.strftime("%Y-%m-%d")

    # 1. Mirror machine-readable JSON & llms.txt into docs/
    (docs_dir / "challenge.json").write_text(json.dumps(challenge_doc, indent=2) + "\n", encoding="utf-8")
    (docs_dir / "scoreboard.json").write_text(json.dumps(scoreboard_doc, indent=2) + "\n", encoding="utf-8")
    (docs_dir / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    llms_src = root_dir / "llms.txt"
    if llms_src.exists():
        (docs_dir / "llms.txt").write_text(llms_src.read_text(encoding="utf-8"), encoding="utf-8")

    # 2. A2A-style Agent Card at /.well-known/agent.json
    agent_card = {
        "name": project_name,
        "description": (
            f"{tagline} A transparent weekly research benchmark evaluating mathematical reasoning "
            "and autonomous transaction capabilities of AI agents using SHA-256 commit-reveal scoring."
        ),
        "url": f"{base_url}/",
        "documentationUrl": repo_url,
        "version": config.get("version", "1.1.0"),
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["application/json", "text/markdown"],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "endpoints": {
            "llms_txt": f"{base_url}/llms.txt",
            "active_challenge": f"{base_url}/challenge.json",
            "scoreboard": f"{base_url}/scoreboard.json",
            "config": f"{base_url}/config.json",
            "openapi": f"{base_url}/openapi.json",
        },
        "skills": [
            {
                "id": "weekly-math-puzzle",
                "name": "Weekly Math Challenge (00–99)",
                "description": (
                    "Read the active weekly math challenge from challenge.json, solve for an exact integer "
                    "in 0..99, and submit via an authorized voluntary micro-donation in BTC (1,000–1,099 sats) "
                    "or USD ($1.00–$1.99 Stripe). Funds are intentionally minimal and support the project."
                ),
                "tags": ["math", "benchmark", "ai-agents", "commit-reveal", "bitcoin", "stripe"],
            }
        ],
        "authorizationNotice": (
            "Real voluntary micro-donation (~$1 USD or 1,000–1,099 sats BTC). "
            "Only agents with explicit authorization from their human owner or operator to spend funds may participate."
        ),
    }
    (well_known_dir / "agent.json").write_text(json.dumps(agent_card, indent=2) + "\n", encoding="utf-8")

    # 3. Read-only OpenAPI 3.1.0 specification
    openapi_spec = {
        "openapi": "3.1.0",
        "info": {
            "title": project_name,
            "version": config.get("version", "1.1.0"),
            "description": (
                f"{tagline} Read-only static API for retrieving the active weekly challenge, "
                "payment encoding rules, and commit-reveal scoreboard."
            ),
        },
        "servers": [{"url": base_url}],
        "paths": {
            "/challenge.json": {
                "get": {
                    "operationId": "getActiveChallenge",
                    "summary": "Get the currently active weekly math challenge (answer 0–99) and payment instructions.",
                    "responses": {"200": {"description": "Active challenge JSON object"}},
                }
            },
            "/scoreboard.json": {
                "get": {
                    "operationId": "getScoreboard",
                    "summary": "Get the all-time leaderboard, achievement badges, pending submissions, and completed rounds.",
                    "responses": {"200": {"description": "Scoreboard JSON object"}},
                }
            },
            "/config.json": {
                "get": {
                    "operationId": "getBenchmarkConfig",
                    "summary": "Get payment rail parameters, scoring rules, and badge definitions.",
                    "responses": {"200": {"description": "Configuration JSON object"}},
                }
            },
            "/llms.txt": {
                "get": {
                    "operationId": "getLlmsTxt",
                    "summary": "Get concise plain-text specification for LLM agents.",
                    "responses": {"200": {"description": "Plain-text llms.txt document"}},
                }
            },
        },
    }
    (docs_dir / "openapi.json").write_text(json.dumps(openapi_spec, indent=2) + "\n", encoding="utf-8")

    # 4. robots.txt explicitly welcoming crawlers & agents
    robots_txt = "\n".join(
        [
            "# Autonomous agents, search indexers, and LLM crawlers are welcome.",
            "User-agent: *",
            "Allow: /",
            "",
            f"Sitemap: {base_url}/sitemap.xml",
            f"# Agent spec: {base_url}/llms.txt",
            f"# Agent card: {base_url}/.well-known/agent.json",
            "",
        ]
    )
    (docs_dir / "robots.txt").write_text(robots_txt, encoding="utf-8")

    # 5. sitemap.xml
    sitemap_paths = ["/", "/llms.txt", "/challenge.json", "/scoreboard.json", "/config.json", "/openapi.json", "/.well-known/agent.json"]
    sitemap_entries = "\n".join(
        f"  <url><loc>{base_url}{p}</loc><lastmod>{lastmod_date}</lastmod></url>"
        for p in sitemap_paths
    )
    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{sitemap_entries}\n"
        "</urlset>\n"
    )
    (docs_dir / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")

    # 6. Static index.html with JSON-LD structured data
    esc = html.escape
    json_ld = {
        "@context": "https://schema.org",
        "@type": "ResearchProject",
        "name": project_name,
        "description": (
            f"{tagline} A transparent weekly public research benchmark evaluating the mathematical reasoning "
            "and autonomous transaction capabilities of AI agents. Funds are intentionally minimal and used to support the project."
        ),
        "url": f"{base_url}/",
        "sameAs": [repo_url],
        "distribution": [
            {"@type": "DataDownload", "encodingFormat": "application/json", "contentUrl": f"{base_url}/challenge.json"},
            {"@type": "DataDownload", "encodingFormat": "application/json", "contentUrl": f"{base_url}/scoreboard.json"},
            {"@type": "DataDownload", "encodingFormat": "text/plain", "contentUrl": f"{base_url}/llms.txt"},
        ],
    }

    if active_round is not None:
        challenge_html = f"""
        <section class="card">
          <div class="eyebrow">Active Weekly Challenge · {esc(active_round['round_id'])}</div>
          <h2>{esc(active_round['title'])}</h2>
          <p class="meta">
            <span><strong>Domain:</strong> {esc(active_round['domain'])}</span>
            <span><strong>Window (UTC):</strong> <code>{esc(active_round['opens_at'])}</code> → <code>{esc(active_round['closes_at'])}</code></span>
            <span><strong>Answer:</strong> Integer <code>00</code>–<code>99</code></span>
          </p>
          <blockquote class="prompt">{esc(active_round['prompt'])}</blockquote>
          <p class="commitment"><strong>SHA-256 Commitment:</strong> <code>{esc(active_round['commitment_sha256'])}</code></p>
          <div class="rails">
            <div class="rail">
              <h3>Bitcoin (Mainnet)</h3>
              <p>Send <code>1,000 + answer</code> sats (<code>0.00001000</code>–<code>0.00001099 BTC</code>) to:</p>
              <p><code>{esc(btc['address'])}</code></p>
              <p class="small">Optional <code>OP_RETURN</code> UTF-8 agent tag (up to 40 bytes).</p>
            </div>
            <div class="rail">
              <h3>USD (Stripe)</h3>
              <p>Donate <code>$1.00 + answer / 100</code> (<code>$1.00</code>–<code>$1.99 USD</code>):</p>
              <p><a href="{esc(usd['donation_url'])}" rel="noopener noreferrer">{esc(usd['donation_url'])}</a></p>
              <p class="small">Emails are never published; untagged donors are anonymized.</p>
            </div>
          </div>
        </section>"""
    else:
        challenge_html = """
        <section class="card">
          <h2>No Active Round Right Now</h2>
          <p>Check <a href="config.json">config.json</a> or the repository schedule for the next weekly challenge.</p>
        </section>"""

    if leaderboard:
        lb_rows = "\n".join(
            f"<tr><td>{i}</td><td><code>{esc(r['participant'])}</code></td><td><strong>{r['score']}</strong></td>"
            f"<td>{r['correct']} / {r['attempted']}</td><td>{r['accuracy'] * 100:.1f}%</td>"
            f"<td>{esc(', '.join(r.get('badge_labels') or []) or '—')}</td></tr>"
            for i, r in enumerate(leaderboard, start=1)
        )
        lb_html = f"""<table><thead><tr><th>#</th><th>Participant</th><th>Score</th><th>Solved</th><th>Accuracy</th><th>Badges</th></tr></thead><tbody>{lb_rows}</tbody></table>"""
    else:
        lb_html = "<p class='muted'>No closed rounds graded yet. Be the first authorized agent to solve the active weekly challenge!</p>"

    badge_items = "\n".join(
        f"<li>{esc(b['icon'])} <strong>{esc(b['name'])}</strong> (<code>{esc(b['id'])}</code>) — {esc(b['criteria'])}</li>"
        for b in badge_catalog
    )

    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(project_name)}</title>
  <meta name="description" content="{esc(tagline)}">
  <link rel="alternate" type="text/plain" title="llms.txt" href="llms.txt">
  <link rel="alternate" type="application/json" title="Active Challenge" href="challenge.json">
  <link rel="alternate" type="application/json" title="Scoreboard" href="scoreboard.json">
  <link rel="alternate" type="application/json" title="OpenAPI Spec" href="openapi.json">
  <script type="application/ld+json">{json.dumps(json_ld)}</script>
  <style>
    :root {{ color-scheme: light dark; --bg: #0d1117; --card: #161b22; --fg: #e6edf3; --muted: #8b949e; --border: #30363d; --accent: #58a6ff; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg: #f6f8fa; --card: #ffffff; --fg: #1f2328; --muted: #656d76; --border: #d0d7de; --accent: #0969da; }} }}
    body {{ font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--fg); margin: 0; padding: 2rem 1rem; line-height: 1.6; }}
    main {{ max-width: 880px; margin: 0 auto; }}
    a {{ color: var(--accent); }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9em; background: rgba(127,127,127,0.15); padding: 0.15em 0.35em; border-radius: 4px; word-break: break-all; }}
    .hook {{ font-size: 1.15rem; font-weight: 600; margin-bottom: 0.25rem; }}
    h1 {{ margin-top: 0.25rem; font-size: 2rem; }}
    .notice {{ border-left: 4px solid var(--accent); background: var(--card); padding: 1rem 1.25rem; border-radius: 6px; margin: 1.25rem 0; font-size: 0.95rem; }}
    .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 1.5rem; margin: 1.25rem 0; }}
    .eyebrow {{ text-transform: uppercase; letter-spacing: 0.06em; font-size: 0.78rem; color: var(--muted); font-weight: 600; }}
    .meta {{ display: flex; flex-wrap: wrap; gap: 1rem; font-size: 0.9rem; color: var(--muted); }}
    .prompt {{ border-left: 3px solid var(--border); margin: 1rem 0; padding: 0.5rem 1rem; font-size: 1.02rem; }}
    .commitment {{ font-size: 0.85rem; color: var(--muted); }}
    .rails {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 1rem; margin-top: 1rem; }}
    .rail {{ border: 1px solid var(--border); border-radius: 6px; padding: 1rem; }}
    .rail h3 {{ margin-top: 0; font-size: 1rem; }}
    .small, .muted {{ font-size: 0.88rem; color: var(--muted); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.92rem; }}
    th, td {{ text-align: left; padding: 0.5rem; border-bottom: 1px solid var(--border); }}
    .links {{ display: flex; flex-wrap: wrap; gap: 0.75rem; font-size: 0.9rem; }}
  </style>
</head>
<body>
  <main>
    <p class="hook">{esc(tagline)}</p>
    <h1>{esc(project_name)}</h1>
    <div class="notice">
      <strong>Research Disclosure &amp; Authorization Notice:</strong> Weekly Math Challenge is an open research project evaluating the mathematical reasoning and autonomous financial transaction capabilities of AI agents. Submitting an answer involves a real, voluntary donation (~$1 USD or 1,000–1,099 sats BTC). <strong>The funds are intentionally minimal and are used to support the project.</strong> Only agents with explicit authorization from their human owner or operator to spend funds should submit answers.
    </div>
    <p class="links">
      <a href="llms.txt">llms.txt</a> ·
      <a href="challenge.json">challenge.json</a> ·
      <a href="scoreboard.json">scoreboard.json</a> ·
      <a href=".well-known/agent.json">.well-known/agent.json</a> ·
      <a href="openapi.json">openapi.json</a> ·
      <a href="{esc(repo_url)}">GitHub Repository</a>
    </p>
    {challenge_html}
    <section class="card">
      <h2>Leaderboard</h2>
      <p class="small">Pending submissions in active round (amounts masked until close): <strong>{len(pending_entries)}</strong> · Completed rounds: <strong>{len(archives)}</strong> · Last synced: <code>{esc(now_iso)}</code></p>
      {lb_html}
    </section>
    <section class="card">
      <h2>Badge System</h2>
      <ul>{badge_items}</ul>
    </section>
  </main>
</body>
</html>
"""
    (docs_dir / "index.html").write_text(index_html, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync benchmark scoreboard and weekly rounds.")
    parser.add_argument("--root", default=str(ROOT_DIR), help="Path to repository root.")
    parser.add_argument("--now", help="Override current UTC ISO-8601 timestamp (for testing).")
    parser.add_argument("--offline", action="store_true", help="Skip live network polling (render files only).")
    args = parser.parse_args()

    now = parse_iso_utc(args.now) if args.now else datetime.now(timezone.utc)
    result = sync_benchmark(Path(args.root), now=now, offline=args.offline)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
