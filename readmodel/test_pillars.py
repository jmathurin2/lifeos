#!/usr/bin/env python3
"""Synthetic unit tests for readmodel/pillars.py (W-92, PRJ-16). Zero PII."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pillars  # noqa: E402


class TaxonomyContract(unittest.TestCase):
    def test_five_closed_pillars_in_canonical_order(self):
        self.assertEqual(
            pillars.PILLAR_ORDER,
            ("faith_people", "health", "career", "creative_learning", "life_ops"),
        )
        self.assertEqual(len(pillars.PILLARS), 5)
        self.assertEqual(pillars.normalize_pillar("Faith & People"), None)
        self.assertEqual(pillars.normalize_pillar("faith-people"), "faith_people")
        self.assertEqual(pillars.normalize_pillar("  HEALTH "), "health")
        self.assertIsNone(pillars.normalize_pillar("unknown"))
        self.assertIsNone(pillars.normalize_pillar(None))

    def test_pair_normalization_enforces_both_null_or_both_valid(self):
        self.assertEqual(pillars.normalize_pillar_pair("health", "llm"), ("health", "llm"))
        self.assertEqual(pillars.normalize_pillar_pair("health", "bogus"), ("health", "rule"))
        self.assertEqual(pillars.normalize_pillar_pair("bogus", "llm"), (None, None))
        self.assertEqual(pillars.normalize_pillar_pair(None, "rule"), (None, None))


class EventClassification(unittest.TestCase):
    def test_notification_work_packages_map_to_career(self):
        for pkg in ("com.microsoft.teams", "com.servicenow.fulfiller", "com.microsoft.office.outlook"):
            p, src = pillars.classify_event(
                source="notification", title="ALICE", body="Ping",
                raw=json.dumps({"package": pkg, "package_class": "work_comms"}),
            )
            self.assertEqual((p, src), ("career", "rule"), pkg)

    def test_notification_health_and_school_packages(self):
        self.assertEqual(
            pillars.classify_event(
                source="notification", title="Step goal", body="5000 steps",
                raw={"package": "com.sec.android.app.shealth", "package_class": "system_noise"},
            ),
            ("health", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="notification", title="Classroom post", body="New photo",
                raw={"package": "seesaw.shadowpuppet.co.classroom", "package_class": "door_money"},
            ),
            ("faith_people", "rule"),
        )

    def test_notification_personal_comms_specific_keywords_beat_default(self):
        self.assertEqual(
            pillars.classify_event(
                source="notification", title="ALICE", body="Dentist appointment confirmed for Tuesday",
                raw={"package": "com.google.android.apps.messaging", "package_class": "personal_comms"},
            ),
            ("health", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="notification", title="BOB", body="Want to grab dinner tonight?",
                raw={"package": "com.google.android.apps.messaging", "package_class": "personal_comms"},
            ),
            ("faith_people", "rule"),
        )

    def test_email_domain_and_keyword_precedence(self):
        self.assertEqual(
            pillars.classify_event(
                source="email", title="Weekly update", body="See attached",
                raw={"from": "Teacher <teacher@school.example>"}, channel="email",
            ),
            ("faith_people", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="email", title="Alliance Française class schedule", body="Session starts Monday",
                raw={"from": "school@example.test"}, channel="email",
            ),
            ("creative_learning", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="email", title="Your invoice is ready", body="Autopay scheduled",
                raw={"from": "billing@example.test"}, channel="email",
            ),
            ("life_ops", "rule"),
        )

    def test_ambiguous_email_stays_honestly_unclassified(self):
        self.assertEqual(
            pillars.classify_event(
                source="email", title="Hello there", body="Checking in on things",
                raw={"from": "someone@example.test"}, channel="email",
            ),
            (None, None),
        )

    def test_household_and_ledger_fallbacks(self):
        self.assertEqual(
            pillars.classify_event(
                source="calendar", title="Lunch with ALICE", body="Lunch with ALICE",
                is_household=True, person_role="adult",
            ),
            ("faith_people", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="ledger", title="Confirm sleep study scheduling", body="Confirm sleep study scheduling",
            ),
            ("health", "rule"),
        )
        self.assertEqual(
            pillars.classify_event(
                source="ledger", title="Follow up on miscellaneous item", body="Follow up on miscellaneous item",
            ),
            ("life_ops", "rule"),
        )

    def test_infra_always_life_ops(self):
        self.assertEqual(pillars.classify_event(source="infra", title="Disk ok"), ("life_ops", "rule"))


class ConflictSectionProposalClassification(unittest.TestCase):
    def test_conflicts(self):
        self.assertEqual(
            pillars.classify_conflict(kind="stale_source", title="stale source", detail="sms stale"),
            ("life_ops", "rule"),
        )
        self.assertEqual(
            pillars.classify_conflict(
                kind="commitment_due_passed", title="overdue", detail="send form",
                linked_pillar="career", linked_pillar_source="rule",
            ),
            ("career", "rule"),
        )
        self.assertEqual(
            pillars.classify_conflict(kind="silent_1to1_channel", title="silent", detail="ALICE silent 10d"),
            ("faith_people", "rule"),
        )

    def test_sections_heading_precedence_and_honest_none(self):
        self.assertEqual(pillars.classify_section("Word of the Day", "Psalm 23"), ("faith_people", "rule"))
        self.assertEqual(pillars.classify_section("Job search", "Two new postings"), ("career", "rule"))
        self.assertEqual(pillars.classify_section("French practice", "Conjugation drill"), ("creative_learning", "rule"))
        self.assertEqual(pillars.classify_section("Today's Calendar", "Two items"), ("life_ops", "rule"))
        self.assertEqual(pillars.classify_section("Random note", "Nothing matched here"), (None, None))

    def test_proposals(self):
        self.assertEqual(
            pillars.classify_proposal({"capability_id": "skill:humanizer", "change": "Make writing sound natural"}),
            ("creative_learning", "rule"),
        )
        self.assertEqual(
            pillars.classify_proposal({"capability_id": "setting:compression.prepare_ahead", "change": "Speed up replies"}),
            ("life_ops", "rule"),
        )
        self.assertEqual(
            pillars.classify_proposal({"pillar": "health", "pillar_source": "llm", "capability_id": "setting:x"}),
            ("health", "llm"),
        )

    def test_rule10_planted_unknown_package_does_not_claim_career(self):
        p, src = pillars.classify_event(
            source="notification", title="Alert", body="Generic ping",
            raw={"package": "com.example.unknown_app", "package_class": "unclassified"},
        )
        self.assertEqual((p, src), (None, None))


if __name__ == "__main__":
    unittest.main()
