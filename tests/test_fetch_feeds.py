import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from fetch_feeds import (  # noqa: E402
    MAX_BYTES,
    SafeRedirectHandler,
    fetch_one,
    save_feed,
    validate_sources,
)


class FeedSafetyTest(unittest.TestCase):
    def test_transient_network_failure_retries_before_reporting_failure(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"<rss><channel><item><title>News</title></item></channel></rss>"
        with tempfile.TemporaryDirectory() as directory, patch(
            "fetch_feeds.urlopen", side_effect=[URLError("temporary"), response]
        ) as request, patch("fetch_feeds.time.sleep"):
            self.assertEqual(fetch_one("feed.xml", "https://example.com/feed", Path(directory)), {"ok": True, "entries": 1})
            self.assertEqual(request.call_count, 2)

    def test_http_404_does_not_retry_while_429_retries(self):
        not_found = HTTPError("https://example.com/feed", 404, "Not Found", {}, None)
        with tempfile.TemporaryDirectory() as directory, patch(
            "fetch_feeds.urlopen", side_effect=[not_found]
        ) as request, patch("fetch_feeds.time.sleep"):
            res = fetch_one("feed.xml", "https://example.com/feed", Path(directory))
            self.assertFalse(res["ok"])
            self.assertEqual(request.call_count, 1)

        rate_limited = HTTPError("https://example.com/feed", 429, "Too Many Requests", {}, None)
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value.read.return_value = b"<rss><channel><item><title>Recovered</title></item></channel></rss>"
        with tempfile.TemporaryDirectory() as directory, patch(
            "fetch_feeds.urlopen", side_effect=[rate_limited, ok_resp]
        ) as request, patch("fetch_feeds.time.sleep"):
            res = fetch_one("feed.xml", "https://example.com/feed", Path(directory))
            self.assertEqual(res, {"ok": True, "entries": 1})
            self.assertEqual(request.call_count, 2)

    def test_atom_is_normalized_without_losing_title_link_date_or_content(self):
        body = (
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<title>Products</title>"
            b"<subtitle>Daily launches</subtitle>"
            b'<link rel="alternate" href="https://example.com/"/>'
            b"<entry>"
            b"<id>urn:item:1</id>"
            b"<title>New product</title>"
            b'<link href="https://example.com/item"/>'
            b"<published>2026-10-26T08:00:00+08:00</published>"
            b'<content type="html">&lt;p&gt;Details&lt;/p&gt;</content>'
            b"</entry></feed>"
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "atom.xml"
            self.assertEqual(save_feed(body, destination), 1)
            root = ET.parse(destination).getroot()
            self.assertEqual(root.tag, "rss")
            self.assertEqual(root.findtext("./channel/title"), "Products")
            self.assertEqual(root.findtext("./channel/link"), "https://example.com/")
            self.assertEqual(root.findtext("./channel/description"), "Daily launches")
            self.assertEqual(root.findtext("./channel/item/link"), "https://example.com/item")
            self.assertEqual(root.findtext("./channel/item/guid"), "urn:item:1")
            self.assertEqual(root.findtext("./channel/item/description"), "<p>Details</p>")
            self.assertEqual(root.findtext("./channel/item/pubDate"), "Mon, 26 Oct 2026 08:00:00 +0800")

    def test_atom_lowercase_z_and_mixed_content_supported(self):
        body = (
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<title>Mixed</title>"
            b"<entry>"
            b"<id>urn:item:2</id>"
            b"<title>Entry</title>"
            b'<link href="https://example.com/2"/>'
            b"<updated>2026-10-26T08:00:00z</updated>"
            b'<content type="xhtml">Intro<b>Bold</b></content>'
            b"</entry></feed>"
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "mixed.xml"
            self.assertEqual(save_feed(body, destination), 1)
            root = ET.parse(destination).getroot()
            self.assertIn("Intro", root.findtext("./channel/item/description") or "")
            self.assertIn("Bold", root.findtext("./channel/item/description") or "")
            self.assertEqual(root.findtext("./channel/item/pubDate"), "Mon, 26 Oct 2026 08:00:00 +0000")

    def test_atom_without_real_date_or_http_link_cannot_replace_previous_feed(self):
        cases = [
            b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Missing date</title><link href="https://example.com/item"/></entry></feed>',
            b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Bad link</title><link href="javascript:alert(1)"/><published>2026-10-26T08:00:00Z</published></entry></feed>',
        ]
        for body in cases:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "feed.xml"
                destination.write_text("previous", encoding="utf-8")
                with self.assertRaises(ValueError):
                    save_feed(body, destination)
                self.assertEqual(destination.read_text(encoding="utf-8"), "previous")

    def test_invalid_response_preserves_previous_feed(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "example.xml"
            original = b"<rss><channel><item><title>Earlier</title></item></channel></rss>"
            destination.write_bytes(original)
            with self.assertRaises(ValueError):
                save_feed(b"<html><body>upstream error</body></html>", destination)
            self.assertEqual(destination.read_bytes(), original)

    def test_valid_feed_is_written_without_leftover_temp_files(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "example.xml"
            body = b"<rss><channel><item><title>Today</title></item></channel></rss>"
            self.assertEqual(save_feed(body, destination), 1)
            self.assertEqual(destination.read_bytes(), body)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

    def test_empty_oversized_and_dtd_feeds_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "example.xml"
            with self.assertRaises(ValueError):
                save_feed(b"<rss><channel/></rss>", destination)
            with self.assertRaises(ValueError):
                save_feed(b"a" * (MAX_BYTES + 1), destination)
            with self.assertRaises(ValueError):
                save_feed(
                    b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel><item><title>&xxe;</title></item></channel></rss>',
                    destination,
                )

    def test_rejects_credentials_path_traversal_duplicates_and_private_targets(self):
        invalid_cases = [
            {"../outside.xml": "https://example.com/feed"},
            {"..\\outside.xml": "https://example.com/feed"},
            {".xml": "https://example.com/feed"},
            {"feed.xml": "https://user:password@example.com/feed"},
            {"feed.xml": "http://example.com/feed"},
            {"feed.xml": "https://localhost/feed"},
            {"feed.xml": "https://127.0.0.1/feed"},
            {"feed.xml": "https://10.0.0.1/feed"},
            {"feed.xml": "https://100.64.0.1/feed"},
            {"feed.xml": "https://169.254.169.254/latest/meta-data/"},
            {"a.xml": "https://example.com/feed", "b.xml": "https://EXAMPLE.COM/feed"},
            {"Feed.xml": "https://example.com/1", "feed.xml": "https://example.com/2"},
            {},
        ]
        for sources in invalid_cases:
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                validate_sources(sources)

    def test_safe_redirect_handler_blocks_downgrade_and_ssrf_redirects(self):
        handler = SafeRedirectHandler()
        req = Request("https://example.com/feed")
        for bad_target in [
            "http://example.com/feed",
            "https://127.0.0.1/internal",
            "https://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ]:
            with self.subTest(target=bad_target), self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_target)


class RepositoryOfflineValidationTest(unittest.TestCase):
    def test_sources_json_is_valid_unique_and_sorted(self):
        sources_path = REPO_ROOT / "sources.json"
        sources = json.loads(sources_path.read_text(encoding="utf-8"))
        validate_sources(sources)
        keys = list(sources.keys())
        self.assertEqual(keys, sorted(keys), "sources.json keys should remain alphabetically sorted")

    def test_feeds_directory_and_status_json_match_sources_offline(self):
        sources = json.loads((REPO_ROOT / "sources.json").read_text(encoding="utf-8"))
        feeds_dir = REPO_ROOT / "feeds"

        xml_files = sorted(p.name for p in feeds_dir.glob("*.xml"))
        self.assertEqual(xml_files, sorted(sources.keys()), "feeds/*.xml must match sources.json 1:1")

        status = json.loads((feeds_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["total"], len(sources))
        self.assertIsInstance(status["successful"], int)
        self.assertGreaterEqual(status["successful"], 0)
        self.assertLessEqual(status["successful"], status["total"])
        self.assertEqual(sorted(status["sources"].keys()), sorted(sources.keys()))

        for name, meta in status["sources"].items():
            self.assertIsInstance(meta["ok"], bool, f"{name} status.ok must be bool")
            if meta["ok"]:
                self.assertIsInstance(meta.get("entries"), int)
                self.assertGreater(meta["entries"], 0)

    def test_all_mirrored_xml_feeds_are_well_formed_rss2_with_required_metadata(self):
        sources = json.loads((REPO_ROOT / "sources.json").read_text(encoding="utf-8"))
        feeds_dir = REPO_ROOT / "feeds"

        for filename in sorted(sources.keys()):
            feed_path = feeds_dir / filename
            raw = feed_path.read_bytes()
            self.assertLessEqual(len(raw), MAX_BYTES, f"{filename} exceeds MAX_BYTES")
            self.assertNotIn(b"<!DOCTYPE", raw.upper(), f"{filename} must not contain DOCTYPE")
            self.assertNotIn(b"<!ENTITY", raw.upper(), f"{filename} must not contain ENTITY")

            root = ET.fromstring(raw)
            self.assertEqual(root.tag, "rss", f"{filename} root tag must be rss")
            channel = root.find("channel")
            self.assertIsNotNone(channel, f"{filename} missing channel element")
            self.assertTrue((channel.findtext("title") or "").strip(), f"{filename} missing channel title")

            items = channel.findall("item")
            self.assertGreater(len(items), 0, f"{filename} must contain at least one item")
            for idx, item in enumerate(items):
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_date = (item.findtext("pubDate") or "").strip()
                self.assertTrue(title, f"{filename} item[{idx}] missing title")
                self.assertTrue(link, f"{filename} item[{idx}] missing link")
                parsed_link = urlsplit(link)
                self.assertIn(parsed_link.scheme, {"http", "https"}, f"{filename} item[{idx}] non-HTTP link: {link}")
                self.assertTrue(parsed_link.hostname, f"{filename} item[{idx}] link missing host: {link}")
                self.assertTrue(pub_date, f"{filename} item[{idx}] missing pubDate")


if __name__ == "__main__":
    unittest.main()
