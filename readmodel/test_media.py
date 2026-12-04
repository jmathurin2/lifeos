#!/usr/bin/env python3
"""Tests + Rule 10 failure plants for readmodel/media.py (W-103)."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import asks  # noqa: E402
import media  # noqa: E402


SYNTHETIC_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <title>Synthetic Learning Channel</title>
  <entry>
    <yt:videoId>vidLongGd01</yt:videoId>
    <yt:channelId>UCaaaaaaaaaaaaaaaaaaaaaa</yt:channelId>
    <title>Deep Dive Into Structured Practice</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=vidLongGd01"/>
    <author><name>Synthetic Learning Channel</name></author>
    <published>2026-11-27T14:00:00+00:00</published>
    <media:group><media:description>Practical walkthrough of weekly practice blocks.</media:description></media:group>
  </entry>
  <entry>
    <yt:videoId>vidShortUr1</yt:videoId>
    <yt:channelId>UCaaaaaaaaaaaaaaaaaaaaaa</yt:channelId>
    <title>Quick Tip</title>
    <link rel="alternate" href="https://www.youtube.com/shorts/vidShortUr1"/>
    <author><name>Synthetic Learning Channel</name></author>
    <published>2026-11-27T15:00:00+00:00</published>
  </entry>
  <entry>
    <yt:videoId>vidShortDr1</yt:videoId>
    <yt:channelId>UCaaaaaaaaaaaaaaaaaaaaaa</yt:channelId>
    <title>Under Two Minutes Clip</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=vidShortDr1"/>
    <author><name>Synthetic Learning Channel</name></author>
    <published>2026-11-27T16:00:00+00:00</published>
  </entry>
  <entry>
    <yt:videoId>vidClickbt1</yt:videoId>
    <yt:channelId>UCaaaaaaaaaaaaaaaaaaaaaa</yt:channelId>
    <title>YOU WON'T BELIEVE WHAT HAPPENED</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=vidClickbt1"/>
    <author><name>Synthetic Learning Channel</name></author>
    <published>2026-11-27T17:00:00+00:00</published>
  </entry>
</feed>
"""


class FakeResp:
    def __init__(self, data: bytes, status: int = 200):
        self.data = data
        self.status = status
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        if n < 0:
            out = self.data[self._pos :]
            self._pos = len(self.data)
            return out
        out = self.data[self._pos : self._pos + n]
        self._pos += len(out)
        return out

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeRssOpener:
    def __init__(self, payload: bytes = SYNTHETIC_RSS):
        self.payload = payload

    def open(self, _req, timeout: float = 15.0):
        return FakeResp(self.payload, 200)


class MediaUnitTests(unittest.TestCase):
    def test_url_parser_accepts_standard_and_rejects_shorts(self):
        self.assertEqual(media.parse_youtube_video_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(media.parse_youtube_video_url("https://youtu.be/dQw4w9WgXcQ?t=42"), "dQw4w9WgXcQ")
        self.assertEqual(media.parse_youtube_video_url("https://www.youtube.com/live/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        with self.assertRaises(media.MediaInputError) as ctx:
            media.parse_youtube_video_url("https://www.youtube.com/shorts/dQw4w9WgXcQ")
        self.assertEqual(ctx.exception.code, "shorts_blocked")
        with self.assertRaises(media.MediaInputError):
            media.parse_youtube_video_url("https://vimeo.com/12345")

    def test_zero_pii_discovery_query_sanitizer_and_plant(self):
        self.assertEqual(
            media.sanitize_discovery_query("comprehensible french short stories"),
            "comprehensible french short stories",
        )
        # Rule 10 plants: PII, handles, URLs, digits >=4, oversized dumps all refused
        self.assertIsNone(media.sanitize_discovery_query("notes for alice@example.com"))
        self.assertIsNone(media.sanitize_discovery_query("call 6515551234 tonight"))
        self.assertIsNone(media.sanitize_discovery_query("check https://youtube.com/watch"))
        self.assertIsNone(media.sanitize_discovery_query("@bibleproject scripture study"))
        self.assertIsNone(media.sanitize_discovery_query("one two three four five six seven eight nine"))
        self.assertIsNone(media.sanitize_discovery_query("french"))  # < 2 words

    def test_rss_and_duration_filter_strip_shorts_and_rule10_plant(self):
        entries = media.parse_atom_feed(SYNTHETIC_RSS, channel_id="UCaaaaaaaaaaaaaaaaaaaaaa")
        ids = {e["video_id"] for e in entries}
        self.assertNotIn("vidShortUr1", ids)
        self.assertIn("vidLongGd01", ids)
        self.assertIn("vidShortDr1", ids)

        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            seed = Path(td) / "seed.json"
            seed.write_text(json.dumps([{
                "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa",
                "handle": "@synth",
                "title": "Synthetic Learning Channel",
                "pillar": "creative_learning",
                "note": "test",
            }]), encoding="utf-8")
            caps = Path(td) / "capabilities.json"
            caps.write_text(json.dumps({"items": []}), encoding="utf-8")

            durations = {"vidLongGd01": 780, "vidShortDr1": 75, "vidClickbt1": 600}

            def fake_probe(vid: str) -> dict:
                dur = durations[vid]
                return {
                    "video_id": vid,
                    "title": "Short" if dur < 120 else f"Title {vid}",
                    "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa",
                    "channel_title": "Synthetic Learning Channel",
                    "duration_seconds": dur,
                    "is_short": dur < media.MIN_DURATION_SECONDS,
                    "is_upcoming": False,
                    "published_at_utc": "2026-11-27T14:00:00Z",
                    "description": "Synthetic description",
                }

            def fake_chat(_b, _k, _m, messages, timeout=60):
                payload = json.loads(messages[1]["content"])["candidates"]
                out = []
                for c in payload:
                    if c["video_id"] == "vidClickbt1":
                        out.append({
                            "video_id": c["video_id"], "worth_watching": False, "bedtime_fit": False,
                            "pillar": "bogus_sixth_pillar", "quality_score": 1,
                            "why_it_matters": "Low signal", "takeaway_prompt": "Skip",
                        })
                    else:
                        out.append({
                            "video_id": c["video_id"], "worth_watching": True, "bedtime_fit": True,
                            "pillar": "bogus_sixth_pillar", "quality_score": 5,
                            "why_it_matters": "Builds steady creative habit.",
                            "takeaway_prompt": "Practice 10 minutes today.",
                        })
                return json.dumps({"items": out})

            now = datetime(2026, 11, 28, 4, 0, 0, tzinfo=timezone.utc)
            with mock.patch.object(asks, "llm_healthy", return_value=True), \
                 mock.patch.object(asks, "llm_chat", side_effect=fake_chat), \
                 mock.patch.object(media, "fetch_engage_podcasts", return_value=[]), \
                 mock.patch.object(media, "fetch_engage_timeline", return_value=[]):
                st = media.curate_shelf(
                    mdir, seed_path=seed, capabilities_path=caps,
                    rss_opener=FakeRssOpener(), probe_fn=fake_probe, now=now,
                )
            self.assertEqual(st["shorts_stripped"], 1)
            snap = media.shelf_snapshot(mdir, now=now)
            result_ids = [r["video_id"] for r in snap["results"]]
            self.assertEqual(result_ids, ["vidLongGd01"])
            # Bogus 6th pillar from LLM must fall back to channel's valid default pillar
            self.assertEqual(snap["results"][0]["pillar"], "creative_learning")
            self.assertEqual(snap["results"][0]["pillar_source"], "rule")
            self.assertTrue(snap["results"][0]["bedtime_fit"])

            # Rule 10 plant: lowering MIN_DURATION_SECONDS lets the 75s short pass
            with mock.patch.object(media, "MIN_DURATION_SECONDS", 10):
                self.assertFalse(media._is_short_record({"video_id": "vidShortDr1", "duration_seconds": 75, "is_short": False}))

    def test_engage_timeline_and_podcast_discovery_with_bedtime_and_handoff(self):
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            seed = Path(td) / "seed.json"
            seed.write_text("[]", encoding="utf-8")
            caps = Path(td) / "capabilities.json"
            caps.write_text(json.dumps({"items": []}), encoding="utf-8")

            engage_shows = [
                {"id": "show1", "name": "BibleProject", "author": "BibleProject", "feedUrl": "https://feeds.example.org/bp.xml"},
                {"id": "show2", "name": "Creepy Horror Show", "author": "Anon", "feedUrl": "https://feeds.example.org/creep.xml"},
            ]
            engage_timeline = {
                "data": [
                    {
                        "id": "ep1",
                        "audioKey": "ep_good_key",
                        "title": "Psalm 23 Quiet Evening Reflection",
                        "show": "BibleProject",
                        "podcastId": "show1",
                        "durationSec": 900,
                        "description": "Gentle scripture study.",
                        "publishedAt": "2026-11-27T20:00:00Z",
                        "audioUrl": "/api/audio/ep_good_key",
                    },
                    {
                        "id": "ep2",
                        "audioKey": "ep_short_trailer",
                        "title": "45-Second Trailer",
                        "show": "BibleProject",
                        "podcastId": "show1",
                        "durationSec": 45,
                        "description": "Trailer.",
                        "publishedAt": "2026-11-27T21:00:00Z",
                        "audioUrl": "/api/audio/ep_short_trailer",
                    },
                    {
                        "id": "ep3",
                        "audioKey": "ep_horror",
                        "title": "Terrifying Creepypasta Storytime",
                        "show": "Creepy Horror Show",
                        "podcastId": "show2",
                        "durationSec": 1200,
                        "description": "Scary horror stories.",
                        "publishedAt": "2026-11-27T19:00:00Z",
                        "audioUrl": "/api/audio/ep_horror",
                    },
                ],
                "totalElements": 3,
            }
            itunes_search = {
                "results": [
                    {
                        "trackId": 7701,
                        "episodeGuid": "disc-french-01",
                        "collectionName": "InnerFrench Podcast",
                        "trackName": "Slow Evening Story About Alpine Villages",
                        "feedUrl": "https://feeds.example.org/french.xml",
                        "episodeUrl": "https://cdn.example.org/french01.mp3",
                        "trackTimeMillis": 840_000,
                        "releaseDate": "2026-11-27T18:00:00Z",
                        "description": "Calm intermediate French story.",
                    }
                ]
            }

            sub_posts: list[dict] = []

            class FakeEngageOpener:
                def open(self, req, timeout: float = 10.0):
                    url = getattr(req, "full_url", str(req))
                    if "/api/podcasts" in url:
                        return FakeResp(json.dumps(engage_shows).encode("utf-8"), 200)
                    if "/api/timeline" in url:
                        return FakeResp(json.dumps(engage_timeline).encode("utf-8"), 200)
                    if "/api/subscriptions" in url:
                        sub_posts.append(json.loads(req.data.decode("utf-8")))
                        return FakeResp(json.dumps({"subscribed": True, "alreadySubscribed": False}).encode("utf-8"), 200)
                    return FakeResp(b"{}", 404)

            class FakeItunesOpener:
                def open(self, _req, timeout: float = 12.0):
                    return FakeResp(json.dumps(itunes_search).encode("utf-8"), 200)

            def fake_chat(_b, _k, _m, messages, timeout=60):
                body = json.loads(messages[1]["content"])
                if "candidates" in body:
                    items = []
                    for c in body["candidates"]:
                        items.append({
                            "video_id": c["video_id"],
                            "worth_watching": True,
                            "bedtime_fit": True,
                            "pillar": c.get("default_pillar") or "faith_people",
                            "quality_score": 5,
                            "why_it_matters": "Calm high-signal episode for steady growth.",
                            "takeaway_prompt": "Capture one note in Engage.",
                        })
                    return json.dumps({"items": items})
                return json.dumps({
                    "queries": [
                        {"pillar": "creative_learning", "kind": "podcast", "query": "comprehensible french evening story", "rationale": "Expands French before bed"},
                    ]
                })

            now = datetime(2026, 11, 28, 4, 0, 0, tzinfo=timezone.utc)
            with mock.patch.object(asks, "llm_healthy", return_value=True), \
                 mock.patch.object(asks, "llm_chat", side_effect=fake_chat):
                st = media.curate_shelf(
                    mdir,
                    seed_path=seed,
                    capabilities_path=caps,
                    discover=True,
                    prewarm_bedtime=False,
                    rss_opener=FakeRssOpener(b"<feed/>"),
                    engage_opener=FakeEngageOpener(),
                    itunes_opener=FakeItunesOpener(),
                    yt_discover_fn=lambda _q: [],
                    now=now,
                )
            self.assertEqual(st["engage_shows_count"], 2)
            self.assertGreaterEqual(st["discovered_count"], 1)

            snap_pod = media.shelf_snapshot(mdir, now=now, kind="podcast")
            self.assertEqual(len(snap_pod["results"]), 2)  # horror + 45s trailer stripped
            titles = {r["title"] for r in snap_pod["results"]}
            self.assertEqual(titles, {"Psalm 23 Quiet Evening Reflection", "Slow Evening Story About Alpine Villages"})

            bed_snap = media.shelf_snapshot(mdir, now=now, bedtime=True)
            self.assertEqual(len(bed_snap["results"]), 2)
            self.assertEqual(bed_snap["results"][0]["duration_seconds"], 840)

            # Discover item starts with can_follow_in_engage=True; handoff subscribes via Engage and updates catalog
            disc = next(r for r in snap_pod["results"] if r["origin"] == "discovery")
            self.assertFalse(disc["in_engage"])
            self.assertTrue(disc["can_follow_in_engage"])

            handoff = media.handoff_podcast_to_engage(mdir, disc["video_id"], opener=FakeEngageOpener())
            self.assertTrue(handoff["in_engage"])
            self.assertEqual(sub_posts, [{"rssFeedUrl": "https://feeds.example.org/french.xml"}])

            snap_after = media.shelf_snapshot(mdir, now=now, kind="podcast")
            disc_after = next(r for r in snap_after["results"] if r["video_id"] == disc["video_id"])
            self.assertTrue(disc_after["in_engage"])
            self.assertFalse(disc_after["can_follow_in_engage"])

    def test_podcast_download_ssrf_refusal_and_loopback_transcode(self):
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            mdir.mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 11, 28, 4, 0, 0, tzinfo=timezone.utc)
            bad_id = media.make_podcast_id("itunes", "ssrf-test")
            good_id = media.make_podcast_id("engage", "loopback-ep")
            media._atomic_write_json(mdir / "catalog.json", {
                "updated_at_utc": media.iso_z(now),
                "items": [
                    {
                        "video_id": bad_id,
                        "media_kind": "podcast",
                        "title": "Private IP SSRF Test",
                        "channel_title": "Test Show",
                        "pillar": "life_ops",
                        "origin": "discovery",
                        "audio_source_url": "https://private.internal.test/ep.mp3",
                        "worth_watching": True,
                    },
                    {
                        "video_id": good_id,
                        "media_kind": "podcast",
                        "title": "Valid Engage Audio",
                        "channel_title": "BibleProject",
                        "pillar": "faith_people",
                        "origin": "engage",
                        "in_engage": True,
                        "audio_source_url": "http://127.0.0.1:8899/api/audio/loopback-ep",
                        "worth_watching": True,
                    },
                ],
            })

            # Podcasts refuse video downloads cleanly
            with self.assertRaises(media.MediaInputError) as vctx:
                media.download_media(mdir, good_id, kind="video")
            self.assertEqual(vctx.exception.code, "podcast_audio_only")

            # Rule 10 plant: private RFC1918 resolution on HTTPS URL must be refused before any network request
            with mock.patch.object(
                socket,
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.9", 443))],
            ):
                with self.assertRaises(media.MediaInputError) as sctx:
                    media.download_media(mdir, bad_id, kind="audio")
                self.assertEqual(sctx.exception.code, "unsafe_audio_url")

            # Valid loopback Engage audio transcodes to downloads/<pod_id>.m4a
            ffmpeg_exe = shutil.which("ffmpeg")
            self.assertIsNotNone(ffmpeg_exe, "ffmpeg required on host")
            src_wav = Path(td) / "tone.wav"
            subprocess.run(
                [ffmpeg_exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=0.4:sample_rate=24000", str(src_wav)],
                check=True,
            )
            wav_bytes = src_wav.read_bytes()

            class FakePodOpener:
                def open(self, _req, timeout: float = 60.0):
                    return FakeResp(wav_bytes, 200)

            job = media.download_media(mdir, good_id, kind="audio", ffmpeg_bin=ffmpeg_exe, podcast_opener=FakePodOpener())
            self.assertEqual(job["status"], "ready")
            self.assertIsNotNone(media.resolve_stream_file(mdir, good_id, "audio"))

    def test_non_lan_llm_refused(self):
        with self.assertRaises(asks.AsksError):
            media.curate_with_llm([{"video_id": "dQw4w9WgXcQ", "title": "Test"}], llm_url="https://api.openai.com/v1")

    def test_per_pillar_limit_and_progression_state(self):
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            mdir.mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 11, 28, 4, 0, 0, tzinfo=timezone.utc)
            items = []
            for i in range(10):
                vid = f"vidHealth{i:02d}"
                items.append({
                    "video_id": vid,
                    "media_kind": "youtube",
                    "title": f"Mobility Routine {i}",
                    "channel_id": "UCbbbbbbbbbbbbbbbbbbbbbb",
                    "channel_title": "Health Channel",
                    "pillar": "health",
                    "pillar_source": "llm",
                    "origin": "rss",
                    "url": media.watch_url_for(vid),
                    "published_at_utc": f"2026-11-2{i % 8}T12:00:00Z",
                    "duration_seconds": 720,
                    "duration_bucket": "standard",
                    "quality_score": 5 if i < 4 else 3,
                    "worth_watching": True,
                    "bedtime_fit": False,
                    "is_short": False,
                    "why_it_matters": "Improves daily joint mobility.",
                    "takeaway_prompt": "Try one stretch after watching.",
                    "curation_source": "llm",
                    "prompt_version": media.PROMPT_VERSION,
                })
            media._atomic_write_json(mdir / "catalog.json", {"updated_at_utc": media.iso_z(now), "items": items})
            media._atomic_write_json(mdir / media.STATUS_NAME, {
                "last_curated_at_utc": media.iso_z(now), "curation_mode": "llm", "channels_count": 1, "rss_errors": 0,
            })

            snap = media.shelf_snapshot(mdir, now=now)
            self.assertEqual(len(snap["results"]), media.PER_PILLAR_LIMIT)
            self.assertEqual(snap["counts"]["by_pillar"]["health"], media.PER_PILLAR_LIMIT)

            top_vid = snap["results"][0]["video_id"]
            media.record_media_state(mdir, top_vid, "watched", "Did 10 min hip flexor work.", now=now)
            snap2 = media.shelf_snapshot(mdir, now=now)
            self.assertNotIn(top_vid, [r["video_id"] for r in snap2["results"]])
            self.assertEqual(snap2["momentum"]["week_watched"], 1)
            self.assertEqual(snap2["momentum"]["by_pillar"]["health"], 1)
            self.assertEqual(snap2["momentum"]["recent"][0]["takeaway"], "Did 10 min hip flexor work.")

    def test_symlink_escape_refused_and_prune_enforces_budget(self):
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            dl = media.downloads_root(mdir)
            dl.mkdir(parents=True, exist_ok=True)
            outside = Path(td) / "secret.mp4"
            outside.write_bytes(b"outside-secret")
            escape_link = dl / "dQw4w9WgXcQ.mp4"
            os.symlink(outside, escape_link)
            self.assertIsNone(media.resolve_stream_file(mdir, "dQw4w9WgXcQ", "video"))

            good_vid = "goodVid0001"
            good_file = dl / f"{good_vid}.mp4"
            good_file.write_bytes(b"0" * 500)
            resolved = media.resolve_stream_file(mdir, good_vid, "video")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved[1], "video/mp4")

            newer_vid = "goodVid0002"
            newer_file = dl / f"{newer_vid}.mp4"
            newer_file.write_bytes(b"1" * 500)
            os.utime(good_file, (1000, 1000))
            os.utime(newer_file, (2000, 2000))
            res = media.prune_downloads(
                mdir,
                now=datetime.fromtimestamp(2500, tz=timezone.utc),
                max_bytes=600,
            )
            self.assertGreaterEqual(res["removed"], 1)
            self.assertFalse(good_file.exists())
            self.assertTrue(newer_file.exists())

    def test_llm_outage_preserves_existing_llm_verdicts(self):
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "media"
            seed = Path(td) / "seed.json"
            seed.write_text(json.dumps([{
                "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa",
                "handle": "@synth",
                "title": "Synthetic Learning Channel",
                "pillar": "creative_learning",
                "note": "test",
            }]), encoding="utf-8")
            caps = Path(td) / "capabilities.json"
            caps.write_text(json.dumps({"items": []}), encoding="utf-8")
            now = datetime(2026, 11, 28, 4, 0, 0, tzinfo=timezone.utc)
            media._atomic_write_json(mdir / "catalog.json", {
                "updated_at_utc": media.iso_z(now - timedelta(hours=2)),
                "items": [{
                    "video_id": "vidLongGd01",
                    "media_kind": "youtube",
                    "title": "Deep Dive Into Structured Practice",
                    "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa",
                    "channel_title": "Synthetic Learning Channel",
                    "pillar": "creative_learning",
                    "pillar_source": "llm",
                    "origin": "rss",
                    "url": media.watch_url_for("vidLongGd01"),
                    "published_at_utc": "2026-11-27T14:00:00Z",
                    "duration_seconds": 780,
                    "duration_bucket": "standard",
                    "quality_score": 5,
                    "worth_watching": True,
                    "bedtime_fit": True,
                    "is_short": False,
                    "why_it_matters": "Preserved LLM explanation.",
                    "takeaway_prompt": "Preserved LLM prompt.",
                    "curation_source": "llm",
                    "prompt_version": media.PROMPT_VERSION,
                    "curated_at_utc": "2026-11-28T02:00:00Z",
                }],
            })

            def fake_probe(vid: str) -> dict:
                return {
                    "video_id": vid, "title": f"Title {vid}",
                    "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa", "channel_title": "Synthetic Learning Channel",
                    "duration_seconds": 600, "is_short": False, "is_upcoming": False,
                    "published_at_utc": "2026-11-27T17:00:00Z", "description": "desc",
                }

            with mock.patch.object(asks, "llm_healthy", return_value=False):
                st = media.curate_shelf(
                    mdir, seed_path=seed, capabilities_path=caps,
                    rss_opener=FakeRssOpener(), probe_fn=fake_probe, now=now,
                )
            self.assertEqual(st["curation_mode"], "rule_fallback")
            saved = json.loads((mdir / "catalog.json").read_text(encoding="utf-8"))
            preserved = next(x for x in saved["items"] if x["video_id"] == "vidLongGd01")
            self.assertEqual(preserved["why_it_matters"], "Preserved LLM explanation.")
            self.assertEqual(preserved["curation_source"], "llm")


if __name__ == "__main__":
    unittest.main()
