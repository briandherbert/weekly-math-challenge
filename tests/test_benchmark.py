#!/usr/bin/env python3
"""Unit and end-to-end tests for the Autonomous Agent Math & Transaction Benchmark."""

import hashlib
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sync_scores  # noqa: E402
import verify_commitment  # noqa: E402


def make_op_return_hex(text: str) -> str:
    raw = text.encode("utf-8")
    assert len(raw) <= 75
    return "6a" + f"{len(raw):02x}" + raw.hex()


class TestBenchmarkEngine(unittest.TestCase):
    def test_op_return_decoding(self):
        vout = {
            "scriptpubkey_type": "op_return",
            "scriptpubkey": make_op_return_hex("agent:alpha-bot-v2"),
            "value": 0,
        }
        self.assertEqual(sync_scores.decode_op_return(vout), "agent:alpha-bot-v2")

        # Markdown-breaking chars should be stripped
        vout_dirty = {
            "scriptpubkey_type": "op_return",
            "scriptpubkey": make_op_return_hex("bot|bad`name*<x>"),
            "value": 0,
        }
        self.assertEqual(sync_scores.decode_op_return(vout_dirty), "botbadnamex")

    def test_btc_parsing_and_filtering(self):
        addr = "19yVeaHmig8yyAkfjpH86xJznrFn2DiJS3"
        opens = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
        closes = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
        inside_ts = int(datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp())
        outside_ts = int(datetime(2026, 12, 29, 0, 1, tzinfo=timezone.utc).timestamp())

        txs = [
            # Valid confirmed tx with answer 42 and OP_RETURN tag
            {
                "txid": "tx_valid_42",
                "status": {"confirmed": True, "block_time": inside_ts},
                "vin": [{"prevout": {"scriptpubkey_address": "bc1qsender111111111111111111"}}],
                "vout": [
                    {"scriptpubkey_address": addr, "value": 1042},
                    {"scriptpubkey_type": "op_return", "scriptpubkey": make_op_return_hex("agent:euler-1"), "value": 0},
                ],
            },
            # Unconfirmed tx -> ignored
            {
                "txid": "tx_unconfirmed",
                "status": {"confirmed": False},
                "vin": [{"prevout": {"scriptpubkey_address": "bc1qsender222222222222222222"}}],
                "vout": [{"scriptpubkey_address": addr, "value": 1042}],
            },
            # Out of range amount (1100 sats) -> ignored
            {
                "txid": "tx_too_high",
                "status": {"confirmed": True, "block_time": inside_ts},
                "vin": [{"prevout": {"scriptpubkey_address": "bc1qsender333333333333333333"}}],
                "vout": [{"scriptpubkey_address": addr, "value": 1100}],
            },
            # Outside time window -> ignored
            {
                "txid": "tx_late",
                "status": {"confirmed": True, "block_time": outside_ts},
                "vin": [{"prevout": {"scriptpubkey_address": "bc1qsender444444444444444444"}}],
                "vout": [{"scriptpubkey_address": addr, "value": 1005}],
            },
        ]

        subs = sync_scores.parse_btc_transactions(txs, addr, 1000, opens, closes)
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0].answer, 42)
        self.assertEqual(subs[0].agent_tag, "agent:euler-1")
        self.assertIn("agent:euler-1", subs[0].participant_display)

    def test_stripe_parsing_and_pii_protection(self):
        opens = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
        closes = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
        inside_ts = int(datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc).timestamp())

        sessions = [
            # Valid USD donation of $1.73 with personal email (must NOT leak!) and no agent tag
            {
                "id": "cs_live_1",
                "status": "complete",
                "payment_status": "paid",
                "payment_link": "plink_test",
                "currency": "usd",
                "amount_total": 173,
                "created": inside_ts,
                "customer_details": {"email": "secret.person@example.com", "name": "Jane Doe"},
                "custom_fields": [],
            },
            # Valid Adaptive Pricing payment settled in EUR with USD source subtotal 109 cents -> answer 09
            {
                "id": "cs_live_2",
                "status": "complete",
                "payment_status": "paid",
                "payment_link": "plink_test",
                "currency": "eur",
                "amount_total": 99,
                "currency_conversion": {"source_currency": "usd", "amount_total": 109},
                "created": inside_ts + 60,
                "customer_details": {"email": "bot.owner@example.org"},
                "custom_fields": [{"key": "agent_id", "text": {"value": "gauss-agent"}}],
            },
            # Unpaid session -> ignored
            {
                "id": "cs_live_3",
                "status": "open",
                "payment_status": "unpaid",
                "payment_link": "plink_test",
                "currency": "usd",
                "amount_total": 142,
                "created": inside_ts + 120,
            },
        ]

        subs = sync_scores.parse_stripe_sessions(sessions, 100, opens, closes, payment_link_id="plink_test")
        self.assertEqual(len(subs), 2)
        self.assertEqual(subs[0].answer, 73)
        self.assertNotIn("secret.person", subs[0].participant_display)
        self.assertNotIn("Jane", subs[0].participant_display)
        self.assertTrue(subs[0].participant_display.startswith("usd-anon-"))
        self.assertEqual(subs[1].answer, 9)
        self.assertIn("gauss-agent", subs[1].participant_display)
        self.assertNotIn("bot.owner", subs[1].participant_display)

    def test_end_to_end_commit_reveal_anti_leak_and_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "rounds").mkdir()
            (root / "archive").mkdir()
            (root / ".secrets").mkdir()

            shutil.copy(REPO_ROOT / "config.json", root / "config.json")
            shutil.copy(REPO_ROOT / "README.md", root / "README.md")

            salt1 = "a" * 64
            salt2 = "b" * 64
            c1 = sync_scores.compute_commitment("sim-01", 37, salt1)
            c2 = sync_scores.compute_commitment("sim-02", 84, salt2)

            schedule = {
                "rounds": [
                    {
                        "round_id": "sim-01",
                        "week_number": 1,
                        "title": "Sim Round 1",
                        "domain": "Test",
                        "opens_at": "2026-12-01T00:00:00Z",
                        "closes_at": "2026-12-08T00:00:00Z",
                        "prompt": "Mock prompt 1",
                        "commitment_sha256": c1,
                        "commitment_formula": "sha256(f'{round_id}:{answer:02d}:{salt}')",
                    },
                    {
                        "round_id": "sim-02",
                        "week_number": 2,
                        "title": "Sim Round 2",
                        "domain": "Test",
                        "opens_at": "2026-12-08T00:00:00Z",
                        "closes_at": "2026-12-15T00:00:00Z",
                        "prompt": "Mock prompt 2",
                        "commitment_sha256": c2,
                        "commitment_formula": "sha256(f'{round_id}:{answer:02d}:{salt}')",
                    },
                ]
            }
            (root / "rounds" / "schedule.json").write_text(json.dumps(schedule), encoding="utf-8")
            vault = {
                "sim-01": {"answer": 37, "salt": salt1, "commitment_sha256": c1, "solution_summary": "Proof 1"},
                "sim-02": {"answer": 84, "salt": salt2, "commitment_sha256": c2, "solution_summary": "Proof 2"},
            }
            (root / ".secrets" / "answer_vault.json").write_text(json.dumps(vault), encoding="utf-8")

            addr = "19yVeaHmig8yyAkfjpH86xJznrFn2DiJS3"
            t_r1 = int(datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc).timestamp())
            mock_btc = [
                # Correct first attempt by BotA (answer 37)
                {
                    "txid": "tx_bota_1",
                    "status": {"confirmed": True, "block_time": t_r1},
                    "vin": [{"prevout": {"scriptpubkey_address": "bc1qbota"}}],
                    "vout": [
                        {"scriptpubkey_address": addr, "value": 1037},
                        {"scriptpubkey_type": "op_return", "scriptpubkey": make_op_return_hex("BotA"), "value": 0},
                    ],
                },
                # Wrong first attempt by BotB (answer 11), followed by brute-force second attempt (answer 37 -> must be ignored!)
                {
                    "txid": "tx_botb_1",
                    "status": {"confirmed": True, "block_time": t_r1 + 10},
                    "vin": [{"prevout": {"scriptpubkey_address": "bc1qbotb"}}],
                    "vout": [{"scriptpubkey_address": addr, "value": 1011}],
                },
                {
                    "txid": "tx_botb_2",
                    "status": {"confirmed": True, "block_time": t_r1 + 20},
                    "vin": [{"prevout": {"scriptpubkey_address": "bc1qbotb"}}],
                    "vout": [{"scriptpubkey_address": addr, "value": 1037}],
                },
            ]
            mock_stripe = [
                {
                    "id": "cs_botc_1",
                    "status": "complete",
                    "payment_status": "paid",
                    "currency": "usd",
                    "amount_total": 137,
                    "created": t_r1 + 30,
                    "customer_details": {"email": "private@botc.ai"},
                    "custom_fields": [{"key": "agent_id", "text": {"value": "BotC-USD"}}],
                }
            ]

            # Phase 1: During sim-01 -> submissions are pending, NO answers/amounts leaked!
            res1 = sync_scores.sync_benchmark(
                root,
                now=datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc),
                mock_btc_txs=mock_btc,
                mock_stripe_sessions=mock_stripe,
            )
            self.assertEqual(res1["active_round_id"], "sim-01")
            self.assertEqual(res1["pending_count"], 4)
            sb_json_text = (root / "scoreboard.json").read_text(encoding="utf-8")
            sb_md_text = (root / "SCOREBOARD.md").read_text(encoding="utf-8")
            self.assertNotIn("1037", sb_json_text)
            self.assertNotIn("1.37", sb_json_text)
            self.assertNotIn("submitted_answer", sb_json_text)
            self.assertNotIn("private@botc.ai", sb_json_text)
            self.assertIn("Pending Reveal", sb_md_text)
            self.assertIn("Duplicate (Ignored)", sb_md_text)

            # Phase 2: After sim-01 closes -> sim-01 reveals & grades, sim-02 becomes active!
            res2 = sync_scores.sync_benchmark(
                root,
                now=datetime(2026, 12, 8, 0, 5, tzinfo=timezone.utc),
                mock_btc_txs=mock_btc,
                mock_stripe_sessions=mock_stripe,
            )
            self.assertEqual(res2["active_round_id"], "sim-02")
            self.assertEqual(res2["newly_finalized"], ["sim-01"])

            arch_file = root / "archive" / "sim-01.json"
            self.assertTrue(arch_file.exists())
            self.assertTrue(verify_commitment.verify_archive_file(arch_file))

            arch_data = json.loads(arch_file.read_text(encoding="utf-8"))
            self.assertEqual(arch_data["revealed_answer"], 37)
            self.assertEqual(arch_data["duplicate_attempts_ignored"], 1)
            self.assertEqual(len(arch_data["graded_submissions"]), 3)

            sb2 = json.loads((root / "scoreboard.json").read_text(encoding="utf-8"))
            scores_by_key = {row["participant_key"]: row["score"] for row in sb2["leaderboard"]}
            self.assertEqual(scores_by_key["btc:bc1qbota"], 1)
            self.assertEqual(scores_by_key["btc:bc1qbotb"], 0)  # Second brute-force attempt ignored!
            # BotC on USD scored 1
            usd_scores = [row["score"] for row in sb2["leaderboard"] if row["participant_key"].startswith("usd:")]
            self.assertEqual(usd_scores, [1])

            # README, challenge.json, and docs/ Pages bundle automatically rotated to sim-02
            chal = json.loads((root / "challenge.json").read_text(encoding="utf-8"))
            self.assertEqual(chal["round_id"], "sim-02")
            self.assertIn("Sim Round 2", (root / "README.md").read_text(encoding="utf-8"))
            self.assertTrue((root / "docs" / ".nojekyll").exists())
            self.assertTrue((root / "docs" / ".well-known" / "agent.json").exists())
            self.assertTrue((root / "docs" / "openapi.json").exists())
            self.assertTrue((root / "docs" / "robots.txt").exists())
            self.assertTrue((root / "docs" / "sitemap.xml").exists())
            docs_html = (root / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Sim Round 2", docs_html)
            self.assertIn("application/ld+json", docs_html)

            # Verify badges awarded in sim-01
            badges_by_key = {row["participant_key"]: row["badges"] for row in sb2["leaderboard"]}
            self.assertIn("first_blood", badges_by_key["btc:bc1qbota"])
            self.assertIn("btc_solver", badges_by_key["btc:bc1qbota"])
            self.assertIn("op_return_tagged", badges_by_key["btc:bc1qbota"])
            self.assertEqual(badges_by_key["btc:bc1qbotb"], [])
            usd_badges = [row["badges"] for row in sb2["leaderboard"] if row["participant_key"].startswith("usd:")][0]
            self.assertIn("usd_solver", usd_badges)
            self.assertNotIn("first_blood", usd_badges)

    def test_badge_awards_streak_grandmaster_and_dual_rail(self):
        archives = []
        for week in range(1, 5):
            subs = [
                {
                    "submission_ref": f"btc_w{week}",
                    "rail": "btc",
                    "participant_key": "btc:bc1qchamp",
                    "participant": "agent:polymath (bc1qchamp)",
                    "agent_tag": "agent:polymath",
                    "submitted_at": f"2026-12-{week:02d}T01:00:00Z",
                    "correct": True,
                }
            ]
            if week == 2:
                # Same agent_tag solves week 2 via USD as well -> triggers dual_rail
                subs.append(
                    {
                        "submission_ref": "usd_w2",
                        "rail": "usd_stripe",
                        "participant_key": "usd:hash123",
                        "participant": "agent:polymath (usd:hash12)",
                        "agent_tag": "agent:polymath",
                        "submitted_at": "2026-12-02T02:00:00Z",
                        "correct": True,
                    }
                )
            archives.append({"round_id": f"round-0{week}", "week_number": week, "graded_submissions": subs})

        rows = sync_scores.aggregate_leaderboard(archives)
        by_key = {r["participant_key"]: r for r in rows}
        champ_badges = set(by_key["btc:bc1qchamp"]["badges"])
        self.assertEqual(
            champ_badges,
            {"first_blood", "btc_solver", "dual_rail", "op_return_tagged", "perfect_accuracy", "streak_3", "grandmaster"},
        )
        usd_badges = set(by_key["usd:hash123"]["badges"])
        self.assertEqual(usd_badges, {"usd_solver", "dual_rail"})

    def test_real_schedule_commitments_and_no_secret_leak(self):
        schedule = json.loads((REPO_ROOT / "rounds" / "schedule.json").read_text(encoding="utf-8"))["rounds"]
        self.assertEqual(len(schedule), 4)
        for r in schedule:
            self.assertNotIn("answer", r)
            self.assertNotIn("salt", r)
            self.assertEqual(len(r["commitment_sha256"]), 64)

        local_vault = REPO_ROOT / ".secrets" / "answer_vault.json"
        if local_vault.exists():
            vault = json.loads(local_vault.read_text(encoding="utf-8"))
            for r in schedule:
                rid = r["round_id"]
                v = vault[rid]
                expected = sync_scores.compute_commitment(rid, int(v["answer"]), v["salt"])
                self.assertEqual(expected, r["commitment_sha256"])


if __name__ == "__main__":
    unittest.main()
