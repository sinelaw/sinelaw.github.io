#!/usr/bin/env python3
"""Security configuration audit.

    audit.py --dist dist                    check a build before it is uploaded
    audit.py --url https://noamlewis.com    check the live site, TLS and DNS

Read-only. Exits 1 if any check FAILs; WARNs do not affect the exit code.
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

failures = 0
REQUIRED = {
    "content-security-policy": r"default-src 'none'",
    "strict-transport-security": r"max-age=(?!0\b)\d+",
    "x-content-type-options": r"^nosniff$",
    "x-frame-options": r"^(DENY|SAMEORIGIN)$",
    "referrer-policy": r"^(strict-origin|no-referrer|same-origin)",
    "permissions-policy": r"camera=\(\)",
}
PRIVATE_PATHS = [
    ".git/HEAD", ".git/config", ".gitignore", ".env", ".fresh/windows.json",
    "package.json", "bower.json", "blog/scripts/publish.py", "blog/md/infernu.md",
    "bower_components/jquery/dist/jquery.js", "scripts/cloudflare/deploy.sh", "_headers",
]
SECRETS = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}"
    rb"|\bgithub_pat_[A-Za-z0-9_]{50}|\bxox[abpr]-[A-Za-z0-9-]{20}|\bsk-[A-Za-z0-9_-]{32}")
# element -> (URL attribute, CSP directive)
RESOURCES = {"script": ("src", "script-src"), "img": ("src", "img-src"),
             "iframe": ("src", "frame-src"), "link": ("href", "style-src")}


def report(level: str, name: str, detail: str = "") -> None:
    global failures
    failures += level == "FAIL"
    print(f"{level:4}  {name}" + (f": {detail}" if detail else ""))


def check(ok: bool, name: str, detail: str = "", bad: str = "FAIL") -> None:
    report("PASS" if ok else bad, name, "" if ok else detail)


def parse_csp(value: str) -> dict[str, list[str]]:
    parts = [d.split() for d in value.split(";") if d.strip()]
    return {p[0]: p[1:] for p in parts}


def allowed(host: str, sources: list[str]) -> bool:
    for source in sources:
        allowed_host = urlsplit(source).hostname if "://" in source else None
        if allowed_host and (host == allowed_host or
                             allowed_host.startswith("*.") and host.endswith(allowed_host[1:])):
            return True
    return False


def audit_dist(dist: Path) -> None:
    files = {str(p.relative_to(dist)): p for p in dist.rglob("*") if p.is_file()}
    check("404.html" in files, "root 404.html exists", "unknown URLs would return the home page")
    headers = files["_headers"].read_text() if "_headers" in files else ""
    for name, pattern in REQUIRED.items():
        m = re.search(rf"^\s+{name}:\s*(.+)$", headers, re.I | re.M)
        check(bool(m and re.search(pattern, m[1], re.I)), f"_headers sets {name}", "missing or weak")

    private = [f for f in files if any(x.startswith(".") for x in Path(f).parts)
               or Path(f).suffix in {".py", ".sh", ".md", ".json", ".toml", ".map", ".log", ".less"}]
    check(not private, "no private or source files", ", ".join(private[:10]))
    index = files["blog/index.html"].read_text() if "blog/index.html" in files else ""
    listed = {u.lstrip("/") for u in re.findall(r'class="post-link" href="([^"]+)"', index)}
    pages = {f for f in files if f.startswith("blog/") and f.endswith(".html")}
    drafts = pages - listed - {"blog/index.html", "blog/404.html", "blog/about/index.html"}
    check(not drafts, "no draft posts (every post is listed in the index)", ", ".join(sorted(drafts)))
    feed = files["blog/feed.xml"].read_text() if "blog/feed.xml" in files else ""
    in_feed = {u.lstrip("/") for u in re.findall(r'<entry>.*?<link href="([^"]+)"', feed, re.S)}
    check(in_feed <= listed, "no draft posts in the feed", ", ".join(sorted(in_feed - listed)))
    leaks = [f for f, p in files.items() if SECRETS.search(p.read_bytes())]
    check(not leaks, "no credential patterns", ", ".join(leaks))

    m = re.search(r"^\s+Content-Security-Policy:\s*(.+)$", headers, re.I | re.M)
    csp = parse_csp(m[1]) if m else {}
    blocked, insecure, scripts, inline = set(), set(), set(), set()
    for name, path in files.items():
        if not name.endswith(".html"):
            continue
        text = path.read_text(errors="replace")
        for tag, attrs in re.findall(r"<(script|img|iframe|link)\b([^>]*)>", text, re.I):
            tag = tag.lower()
            attr, directive = RESOURCES[tag]
            url = re.search(rf"\b{attr}\s*=\s*[\"']([^\"']+)", attrs, re.I)
            if tag == "link" and not re.search(r"rel\s*=\s*[\"']stylesheet", attrs, re.I):
                continue
            if not url:
                if tag == "script" and "ld+json" not in attrs:
                    inline.add(name)
                continue
            parts = urlsplit(url[1])
            if not parts.hostname:
                if tag == "script" and "'self'" not in csp.get(directive, []):
                    blocked.add(f"{url[1]} ({directive}, {name})")
                continue
            if not allowed(parts.hostname, csp.get(directive, [])):
                blocked.add(f"{parts.hostname} ({directive}, {name})")
            if parts.scheme == "http":
                insecure.add(parts.hostname)
            if tag == "script" and "integrity=" not in attrs:
                scripts.add(parts.hostname)
        if re.search(r"<[^>]+\son[a-z]+\s*=\s*[\"']", text):
            inline.add(name)
    check(not blocked, "CSP allows every resource the pages load", "; ".join(sorted(blocked)))
    check(not inline, "no inline JavaScript (CSP would block it)", ", ".join(sorted(inline)))
    check(not insecure, "no http:// subresources", ", ".join(sorted(insecure))
          + " (CSP upgrades these to https)", "WARN")
    check(not scripts, "third-party scripts are pinned with SRI", ", ".join(sorted(scripts)), "WARN")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url: str) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (site-audit)"})
    try:
        response = urllib.request.build_opener(NoRedirect).open(request, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()


def dns(name: str, kind: str) -> list[str]:
    request = urllib.request.Request(
        f"https://cloudflare-dns.com/dns-query?name={name}&type={kind}",
        headers={"Accept": "application/dns-json", "User-Agent": "Mozilla/5.0 (site-audit)"})
    with urllib.request.urlopen(request, timeout=10) as response:
        answer = json.load(response)
    if answer["Status"] not in (0, 3):
        raise OSError(f"DNS status {answer['Status']} for {name} {kind}")
    return [a["data"] for a in answer.get("Answer", [])]


def legacy_tls(host: str) -> tuple[str, str]:
    """Offer only TLS 1.0/1.1. A local OpenSSL refusal proves nothing about the server."""
    warnings.simplefilter("ignore", DeprecationWarning)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.set_ciphers("DEFAULT@SECLEVEL=0")
        context.minimum_version = ssl.TLSVersion.TLSv1
        context.maximum_version = ssl.TLSVersion.TLSv1_1
        with socket.create_connection((host, 443), 10) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                return "WARN", f"server accepted {tls.version()}; set Minimum TLS Version to 1.2"
    except ssl.SSLError as error:
        if "ALERT" in str(error).upper():
            return "PASS", ""
        return "WARN", f"inconclusive, local OpenSSL cannot offer it ({error.reason})"


def audit_live(base: str) -> None:
    base = base.rstrip("/")
    host = urlsplit(base).hostname or ""
    custom_domain = not host.endswith(".pages.dev")
    with ThreadPoolExecutor(8) as pool:
        home = pool.submit(fetch, base + "/")
        blog = pool.submit(fetch, base + "/blog/")
        plain = pool.submit(fetch, f"http://{host}/")
        missing = pool.submit(fetch, base + "/audit-no-such-page")
        private = {p: pool.submit(fetch, f"{base}/{p}") for p in PRIVATE_PATHS}
        tls = pool.submit(legacy_tls, host)
        records = {(n, t): pool.submit(dns, n, t) for n, t in [
            (host, "CAA"), (host, "DS"), (host, "MX"), (host, "TXT"),
            (f"_dmarc.{host}", "TXT")]} if custom_domain else {}

    status, _, _ = blog.result()
    check(status == 200, "/blog/ is served", f"HTTP {status}")
    status, headers, _ = plain.result()
    check(status in (301, 308) and headers.get("location", "").startswith("https://"),
          "http redirects to https", f"HTTP {status}")
    _, headers, _ = home.result()
    for name, pattern in REQUIRED.items():
        value = headers.get(name, "")
        check(bool(re.search(pattern, value, re.I)), f"header {name}", value or "missing")
    status, _, fallback = missing.result()
    check(status == 404, "unknown URLs return 404", f"HTTP {status}")
    exposed = [p for p, r in private.items() if r.result()[0] == 200 and r.result()[2] != fallback]
    check(not exposed, "private and source files are not served", ", ".join(exposed))
    level, detail = tls.result()
    report(level, "TLS 1.0/1.1 refused", detail)

    if custom_domain:
        get = lambda n, t: records[(n, t)].result()
        check(bool(get(host, "DS")), "DNSSEC", "no DS record; enable it in Cloudflare DNS settings", "WARN")
        check(bool(get(host, "CAA")), "CAA", "none; any CA may issue certificates", "WARN")
        spf = any("v=spf1" in t for t in get(host, "TXT"))
        dmarc = any("v=DMARC1" in t for t in get(f"_dmarc.{host}", "TXT"))
        advice = "" if get(host, "MX") else '; no MX, so publish "v=spf1 -all" and "v=DMARC1; p=reject"'
        check(spf and dmarc, "SPF and DMARC", "missing, so mail from this domain is easy to forge"
              + advice, "WARN")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dist", type=Path)
    parser.add_argument("--url")
    args = parser.parse_args()
    if not (args.dist or args.url):
        parser.error("give --dist, --url or both")
    if args.dist:
        print(f"== Build: {args.dist}")
        audit_dist(args.dist)
    if args.url:
        print(f"== Live: {args.url}")
        audit_live(args.url)
    print(f"\n{failures} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
