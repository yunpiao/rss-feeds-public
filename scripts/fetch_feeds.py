"""Mirror public RSS sources and report individual failures without overwriting feeds."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import format_datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

MAX_BYTES = 10 * 1024 * 1024
MAX_URL_LENGTH = 2048
ATOM = "{http://www.w3.org/2005/Atom}"
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.xml$")
DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_hostname(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    if not normalized:
        return True
    if normalized in {"localhost", "metadata.google.internal"}:
        return True
    if normalized.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NETWORK:
        return True
    return False


def validate_public_https_url(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("sources must use public HTTPS URLs without credentials")
    trimmed = url.strip()
    if not trimmed or len(trimmed) > MAX_URL_LENGTH:
        raise ValueError("sources must use public HTTPS URLs without credentials")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in trimmed):
        raise ValueError("sources must use public HTTPS URLs without credentials")
    parsed = urlsplit(trimmed)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("sources must use public HTTPS URLs without credentials")
    if _is_blocked_hostname(parsed.hostname):
        raise ValueError("sources must use public HTTPS URLs without credentials")
    return trimmed


def _normalize_url_key(url: str) -> str:
    parsed = urlsplit(url.strip())
    netloc = parsed.hostname.lower() if parsed.hostname else ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{parsed.scheme.lower()}://{netloc}{parsed.path}?{parsed.query}"


def _parse_atom_timestamp(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    published = datetime.fromisoformat(cleaned)
    if published.utcoffset() is None:
        raise ValueError("Atom timestamp requires timezone")
    return published


def _is_http_url(raw: str) -> bool:
    parsed = urlsplit(raw.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def atom_to_rss(root):
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = (root.findtext(ATOM + "title", "") or "").strip()

    channel_links = [
        (link.get("href") or "").strip()
        for link in root.findall(ATOM + "link")
        if (link.get("rel") or "alternate") == "alternate" and (link.get("href") or "").strip()
    ]
    if channel_links and _is_http_url(channel_links[0]):
        ET.SubElement(channel, "link").text = channel_links[0]

    subtitle = (root.findtext(ATOM + "subtitle", "") or "").strip()
    if subtitle:
        ET.SubElement(channel, "description").text = subtitle

    for entry in root.findall(ATOM + "entry"):
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = entry.findtext(ATOM + "title", "")
        links = [
            (link.get("href") or "").strip()
            for link in entry.findall(ATOM + "link")
            if (link.get("rel") or "alternate") == "alternate" and (link.get("href") or "").strip()
        ]
        if not links or not _is_http_url(links[0]):
            raise ValueError("Atom entry has no alternate link")
        ET.SubElement(item, "link").text = links[0]
        ET.SubElement(item, "guid").text = (entry.findtext(ATOM + "id") or "").strip() or links[0]
        timestamp = entry.findtext(ATOM + "published") or entry.findtext(ATOM + "updated")
        if not timestamp or not timestamp.strip():
            raise ValueError("Atom entry has no timestamp")
        published = _parse_atom_timestamp(timestamp)
        ET.SubElement(item, "pubDate").text = format_datetime(published)
        content = entry.find(ATOM + "content")
        if content is None:
            content = entry.find(ATOM + "summary")
        if content is not None:
            if len(content):
                text = (content.text or "") + "".join(ET.tostring(child, encoding="unicode") for child in content)
            else:
                text = content.text or ""
            ET.SubElement(item, "description").text = text
    return rss


def validate_sources(sources):
    if not isinstance(sources, dict) or not sources:
        raise ValueError("sources must be a nonempty object")
    seen_filenames = set()
    seen_urls = set()
    for filename, url in sources.items():
        if not isinstance(filename, str) or Path(filename).name != filename or not FILENAME_RE.match(filename) or ".." in filename:
            raise ValueError("source filenames must be plain .xml filenames")
        lowered_name = filename.lower()
        if lowered_name in seen_filenames:
            raise ValueError(f"duplicate source filename: {filename}")
        seen_filenames.add(lowered_name)

        validated_url = validate_public_https_url(url)
        url_key = _normalize_url_key(validated_url)
        if url_key in seen_urls:
            raise ValueError(f"duplicate source URL: {validated_url}")
        seen_urls.add(url_key)


def _atomic_write_bytes(destination: Path, data: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp_path, destination)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_feed(body, destination):
    if len(body) > MAX_BYTES:
        raise ValueError("feed exceeds size limit")
    if DTD_RE.search(body):
        raise ValueError("XML DTD/ENTITY declarations are not allowed")
    root = ET.fromstring(body)
    if root.tag == ATOM + "feed":
        root = atom_to_rss(root)
        body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("response is not RSS 2.0")
    items = root.findall("./channel/item")
    if not items:
        raise ValueError("feed contains no entries")
    _atomic_write_bytes(Path(destination), body)
    return len(items)


class SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = build_opener(SafeRedirectHandler())


def urlopen(request, timeout=30):
    return _OPENER.open(request, timeout=timeout)


def fetch_one(filename, url, output):
    validate_public_https_url(url)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 RSSFeedMirror/1.0"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read(MAX_BYTES + 1)
            entries = save_feed(body, output / filename)
            return {"ok": True, "entries": entries}
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, ET.ParseError) as error:
            transient = (
                error.code >= 500 or error.code == 429
                if isinstance(error, HTTPError)
                else isinstance(error, (URLError, TimeoutError, OSError))
            )
            if transient and attempt < 2:
                time.sleep(attempt + 1)
                continue
            return {"ok": False, "error": str(error)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sources", type=Path, default=Path("sources.json"))
    parser.add_argument("--output", type=Path, default=Path("feeds"))
    args = parser.parse_args()
    sources = json.loads(args.sources.read_text(encoding="utf-8"))
    validate_sources(sources)
    args.output.mkdir(parents=True, exist_ok=True)
    results = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        tasks = {executor.submit(fetch_one, name, url, args.output): name for name, url in sources.items()}
        for task in as_completed(tasks):
            filename = tasks[task]
            result = task.result()
            results[filename] = result
            if result["ok"]:
                print(f"OK {filename}: {result['entries']} entries", flush=True)
            else:
                print(f"::warning::{filename}: {result['error']}", flush=True)
    successes = sum(result["ok"] for result in results.values())
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "successful": successes,
        "total": len(sources),
        "sources": results,
    }
    _atomic_write_bytes(args.output / "status.json", (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"RSS sources updated: {successes}/{len(sources)}\n\n")
            for filename, result in sorted(results.items()):
                if not result["ok"]:
                    stream.write(f"- {filename}: {result['error']}\n")
    print(f"Updated {successes}/{len(sources)} sources", flush=True)
    return 0 if successes else 1


if __name__ == "__main__":
    raise SystemExit(main())
